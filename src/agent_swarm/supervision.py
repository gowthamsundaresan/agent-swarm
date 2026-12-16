"""Supervisor-only reads and audited, transactional management commands."""

import json
import time
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .config import Create, Manage, Name, Spawn, Strict
from .problem import encode
from .resources import telemetry
from .store import Row, Store, event, rows


class Inspect(Strict):
    pass


class ProblemQuery(Strict):
    problem: Name | None = None


class TeamQuery(Strict):
    team: Name | None = None
    offset: int = Field(default=0, ge=0)


class Resize(Strict):
    kind: Literal["evaluations"]
    slots: Annotated[int, Field(ge=1)] | Literal["auto"]


class Decision(Strict):
    action: Create | Spawn | Manage | Resize
    reason: str = Field(min_length=1, max_length=400)
    evidence: list[str] = Field(min_length=1, max_length=6)


TOOLS: dict[str, tuple[type[BaseModel], str]] = {
    "resource_status": (
        Inspect,
        "Inspect host capacity, load, queue, available team slots and configured models before scaling.",
    ),
    "problem_status": (
        ProblemQuery,
        "Read objectives, winners, assigned teams and solved status.",
    ),
    "team_progress": (
        TeamQuery,
        "See trials, improvements and last progress by team. Pages of 20.",
    ),
    "team_activity": (
        TeamQuery,
        "See active workers, recent failures, turns and board activity. Pages of 20.",
    ),
    "search_coverage": (
        ProblemQuery,
        "Count distinct tested candidates and list recent trial IDs by problem.",
    ),
    "merge_history": (
        ProblemQuery,
        "Read the last ten published improvements and verified gains.",
    ),
    "manage_team": (
        Decision,
        "Create a team, add a member, pause, resume, retire or adjust evaluations. Cite fresh observation IDs. Scaling requires resource_status.",
    ),
}


def observe(store: Store, lease: int, name: str, query: BaseModel) -> Row:
    with store.transaction(False) as db:
        store.check_lease(db, "supervisor", lease)
        if isinstance(query, Inspect):
            limits = store.config.limits
            teams, workers, busy = (
                db.execute("""SELECT count(DISTINCT name),count(id),count(lease) FROM teams
                JOIN agents ON team=name WHERE state!='retired'""").fetchone()
            )
            return dict(
                **telemetry(store.path.parent),
                evaluations=store.pool.status(),
                running_workers=busy,
                free_teams=limits.teams - teams,
                free_workers=limits.agents - workers,
                limits=limits.model_dump(exclude_none=True),
                roles=list(store.config.roles),
                models={
                    k: m.model_dump(exclude_none=True)
                    for k, m in store.config.models.items()
                },
            )
        if isinstance(query, TeamQuery):
            teams = rows(
                db,
                """SELECT name,state,substr(focus,1,160) AS focus FROM teams WHERE state!='retired' AND (? IS NULL OR name=?)
                             ORDER BY name LIMIT 21 OFFSET ?""",
                query.team,
                query.team,
                query.offset,
            )
            data: list[Row] = []
            for team in teams[:20]:
                key = team["name"]
                if name == "team_progress":
                    team.update(
                        rows(
                            db,
                            """SELECT count(*) AS trials,coalesce(sum(promoted),0) AS improvements,
                        max(at) AS last_trial,max(CASE WHEN promoted THEN at END) AS last_improvement
                        FROM trials WHERE actor IN (SELECT id FROM agents WHERE team=?)""",
                            key,
                        )[0]
                    )
                else:
                    team["workers"] = rows(
                        db,
                        """SELECT id,model,turns,failures,lease IS NOT NULL AS working,
                        (SELECT native FROM sessions WHERE actor=a.id) AS native,
                        (SELECT count(*) FROM events WHERE actor=a.id AND kind='message') AS posts,
                        (SELECT max(at) FROM events WHERE actor=a.id) AS last_activity
                        FROM agents a WHERE team=?""",
                        key,
                    )
                data.append(team)
            return dict(
                teams=data, next_offset=query.offset + 20 if len(teams) > 20 else None
            )
        assert isinstance(query, ProblemQuery)
        problems = (
            store.suite.problems
            if store.suite
            else {store.config.problem: store.problem}
        )
        if query.problem and query.problem not in problems:
            raise ValueError("Unknown problem")
        keys = [query.problem] if query.problem else list(problems)
        if name == "merge_history":
            entries = store.report.merges if store.report else ()
            return dict(
                merges=[m.model_dump() for m in entries if m.task in keys][-10:]
            )
        if name == "search_coverage":
            coverage: Row = {}
            for key in keys:
                where = (
                    " WHERE json_type(candidate,?) IS NOT NULL" if store.suite else ""
                )
                params = (f'$."{key}"',) if store.suite else ()
                total = db.execute(
                    "SELECT count(*) FROM trials" + where, params
                ).fetchone()[0]
                ids = [
                    r[0]
                    for r in db.execute(
                        "SELECT id FROM trials" + where + " ORDER BY id DESC LIMIT 10",
                        params,
                    )
                ]
                coverage[key] = dict(
                    distinct_trials=total,
                    search_space=problems[key].search_space_size(),
                    recent_trial_ids=ids,
                )
            return dict(coverage=coverage)
        score = store.best(db)[0]
        board: dict[str, Row]
        if store.suite:
            board = store.suite.board(db, score, store.run_id)
        else:
            winner = db.execute(
                "SELECT actor FROM domain.winners ORDER BY ordinal DESC LIMIT 1"
            ).fetchone()[0]
            board = {
                store.config.problem: dict(
                    score=score, leader=winner, solved=store.solved(db)
                )
            }
        for key in keys:
            p = problems[key]
            display = p.presentation()
            board[key]["description"] = (
                display.description if display else p.describe()
            )[:400]
            board[key]["assigned"] = [
                r[0]
                for r in db.execute(
                    "SELECT team FROM assignments JOIN teams ON name=team WHERE task=? AND state='active'"
                    if store.suite
                    else "SELECT name FROM teams WHERE state='active'",
                    (key,) if store.suite else (),
                )
            ]
        return dict(problems={k: board[k] for k in keys})


def decide(
    store: Store, lease: int, request: Decision, observations: dict[str, Row]
) -> Row:
    action = request.action
    problem = action.problem if isinstance(action, Create) else None
    team = (
        action.team.name
        if isinstance(action, Create)
        else ""
        if isinstance(action, Resize)
        else action.team
    )
    evidence = [
        observations[k] for k in dict.fromkeys(request.evidence) if k in observations
    ]
    with store.transaction() as db:
        store.check_lease(db, "supervisor", lease)
        db.execute("SAVEPOINT change")
        try:
            if len(evidence) != len(request.evidence):
                raise ValueError("Cite distinct observations from this review")
            if action.kind in {"create", "spawn", "resume", "evaluations"} and not any(
                r["tool"] == "resource_status" for r in evidence
            ):
                raise ValueError("Inspect resource_status before scaling")
            if isinstance(action, Resize):
                if store.config.limits.evaluations != "auto":
                    raise ValueError("The operator fixed evaluation capacity")
                if (
                    isinstance(action.slots, int)
                    and action.slots > store.config.limits.agents
                ):
                    raise ValueError("More slots than workers")
                target = None if action.slots == "auto" else action.slots
                db.execute(
                    "INSERT OR REPLACE INTO evaluation_target VALUES(1,?)", (target,)
                )
            elif isinstance(action, Create):
                if store.solved(db):
                    raise ValueError("Already solved")
                store.manage(db, "supervisor", action.team)
                if problem:
                    if not store.suite or problem not in store.suite.problems:
                        raise ValueError("Unknown suite problem")
                    if store.suite.board(db, store.best(db)[0], store.run_id)[problem][
                        "solved"
                    ]:
                        raise ValueError("Already solved")
                    db.execute("INSERT INTO assignments VALUES(?,?,0)", (team, problem))
            else:
                store.manage(db, "supervisor", action)
            outcome, detail = "applied", action.model_dump_json(exclude_none=True)
        except ValueError as exc:
            db.execute("ROLLBACK TO change")
            outcome, detail = "rejected", str(exc)[:240]
        db.execute("RELEASE change")
        seq = db.execute(
            """INSERT INTO decisions(at,lease,action,team,problem,reason,evidence,outcome,detail)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                time.time(),
                lease,
                action.kind,
                team,
                problem,
                request.reason,
                json.dumps(evidence),
                outcome,
                detail,
            ),
        ).lastrowid
        event(
            db,
            "supervisor",
            "decision",
            f"{action.kind} {team} · {outcome} · {request.reason}",
            team,
        )
    if outcome == "applied":
        if isinstance(action, Resize):
            store.pool.resize(None if action.slots == "auto" else action.slots)
        observations.clear()
    return dict(decision=seq, outcome=outcome, detail=detail)


def capture(name: str, ref: str, result: Row) -> Row:
    # Save the controller's observations, never a model-authored description of them.
    text = encode(result, 2**20)
    return dict(
        id=ref,
        tool=name,
        at=time.time(),
        facts=result
        if len(text) <= 3500
        else dict(preview=text[:3500], truncated=True),
    )
