import hashlib
import json
import re
import sqlite3
from collections import Counter
from typing import Any, cast

from pydantic import JsonValue

from .problem import (
    Baseline,
    Problem,
    Score,
    checked_baseline,
    checked_score,
    encode,
    improves,
    invoke,
    registered_tools,
    validate_candidate,
)
from .regimes import Regimes


class Suite(Problem):
    def __init__(
        self,
        problems: dict[str, Problem],
        *,
        rotation_turns: int | None = None,
        regimes: Regimes | None = None,
    ):
        if not 2 <= len(problems) <= 50 or (
            rotation_turns is not None and rotation_turns < 1
        ):
            raise ValueError("Supply 2–50 problems and a positive rotation interval")
        self.problems = dict(problems)
        self.rotation_turns = rotation_turns
        self.regimes = regimes.model_copy(deep=True) if regimes else None
        if self.regimes and not self.regimes.constraints.keys() <= self.problems.keys():
            raise ValueError("Constraints refer to an unknown suite member")
        self.extensions = {k: registered_tools(p) for k, p in problems.items()}
        for name, child in problems.items():
            if (
                not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,39}", name)
                or not child.version.strip()
                or not child.describe().strip()
                or isinstance(child, Suite)
            ):
                raise ValueError("Invalid suite member")
        versions = [(key, p.version) for key, p in problems.items()]
        identity: list[Any] = [versions, rotation_turns]
        if self.regimes:
            identity.append(self.regimes.model_dump(mode="json"))
        self.version = (
            "suite-v1-" + hashlib.sha256(encode(identity).encode()).hexdigest()[:20]
        )

    def describe(self) -> str:
        return (
            "Teams work on independent problems. A winning team can join another problem. "
            + ", ".join(self.problems)
        )

    def baseline(self) -> Baseline:
        entries = {name: checked_baseline(p) for name, p in self.problems.items()}
        if self.regimes:
            for _, score in entries.values():
                self.regimes.values(score)
        return Baseline(
            {k: json.loads(v[0]) for k, v in entries.items()},
            {k: v[1] for k, v in entries.items()},
        )

    def validate(self, candidate: JsonValue) -> None:
        if (
            not isinstance(candidate, dict)
            or not candidate
            or not candidate.keys() <= self.problems.keys()
        ):
            raise ValueError("Unknown problem")
        for key, value in candidate.items():
            validate_candidate(self.problems[key], encode(value))

    async def evaluate(self, candidate: JsonValue) -> Score:
        if not isinstance(candidate, dict) or len(candidate) != 1:
            raise ValueError("One problem per submission")
        key, value = next(iter(candidate.items()))
        result = checked_score(await invoke(self.problems[key].evaluate, value))
        if self.regimes:
            self.regimes.values(result)
        return {key: result}

    def compare(self, challenger: Score, incumbent: Score) -> bool:
        if (
            not isinstance(challenger, dict)
            or not isinstance(incumbent, dict)
            or challenger.keys() != incumbent.keys()
        ):
            raise ValueError("Cannot compare different problems")
        changed = [key for key, value in challenger.items() if value != incumbent[key]]
        if len(changed) != 1:
            return False
        key = changed[0]
        return improves(
            self.problems[key],
            checked_score(challenger[key]),
            checked_score(incumbent[key]),
        )

    def solved(self, score: Score) -> bool:
        scores = cast(dict[str, Score], score)
        return all(
            child.solved(scores[k]) is True for k, child in self.problems.items()
        )

    def board(
        self, db: sqlite3.Connection, score: Score, run: str
    ) -> dict[str, dict[str, Any]]:
        scores = cast(dict[str, Score], score)
        leads = {
            key: (actor, source)
            for key, actor, source in db.execute(
                "SELECT task,actor,source FROM domain.leaders"
            )
        }
        board: dict[str, dict[str, Any]] = {}
        for key, child in self.problems.items():
            actor, source = leads.get(key, ("", ""))
            board[key] = dict(
                score=scores[key],
                leader=actor or None,
                local=source == run,
                solved=child.solved(scores[key]) is True,
            )
        return board

    def assign(
        self, db: sqlite3.Connection, team: str, board: dict[str, dict[str, Any]]
    ) -> str | None:
        eligible = [
            k
            for k, v in board.items()
            if not v["solved"]
            and not (v["local"] and v["leader"].split("/")[0] == team)
        ]
        if not eligible:
            db.execute("DELETE FROM assignments WHERE team=?", (team,))
            return None
        current = db.execute(
            "SELECT task,turns FROM assignments WHERE team=?", (team,)
        ).fetchone()
        if (
            current
            and current[0] in eligible
            and (self.rotation_turns is None or current[1] < self.rotation_turns)
        ):
            key = current[0]
        else:
            load = Counter(
                row[0]
                for row in db.execute(
                    """SELECT task FROM assignments JOIN teams ON name=team
                WHERE state='active' AND team!=?""",
                    (team,),
                )
            )
            last = dict(
                db.execute(
                    "SELECT task,max(lease) FROM visits WHERE team=? GROUP BY task",
                    (team,),
                )
            )
            options = [
                k for k in eligible if not current or k != current[0]
            ] or eligible

            def rank(k: str) -> tuple[int, int, int]:
                unclaimed = int(board[k]["leader"] is None)
                return (
                    (unclaimed, load[k], last.get(k, 0))
                    if last
                    else (load[k], 1 - unclaimed, 0)
                )

            key = min(options, key=rank)
            db.execute("INSERT OR REPLACE INTO assignments VALUES(?,?,0)", (team, key))
        db.execute("UPDATE assignments SET turns=turns+1 WHERE team=?", (team,))
        return key
