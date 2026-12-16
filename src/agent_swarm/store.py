"""One durable run per database. Every policy decision and its events commit together."""

import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import Config, Manage, Member, Post, Quiet, Reply, Spawn, Submit, Team
from .problem import Problem

Row = dict[str, Any]
SCHEMA = """
CREATE TABLE IF NOT EXISTS run(signature TEXT, started REAL, paused INTEGER, turns INTEGER);
CREATE TABLE IF NOT EXISTS teams(name TEXT PRIMARY KEY COLLATE NOCASE, focus TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS agents(
 id TEXT PRIMARY KEY, team TEXT, role TEXT, model TEXT, lease INTEGER,
 due REAL, turns INTEGER DEFAULT 0, failures INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, at REAL, actor TEXT, kind TEXT, text TEXT, target TEXT);
CREATE TABLE IF NOT EXISTS replies(seq INTEGER PRIMARY KEY,parent INTEGER,root INTEGER);
CREATE TABLE IF NOT EXISTS sessions(actor TEXT PRIMARY KEY,identity TEXT UNIQUE,native TEXT UNIQUE,
 seen INTEGER DEFAULT 0,files TEXT DEFAULT '{}', input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, seq);
CREATE INDEX IF NOT EXISTS events_time ON events(at);
CREATE TABLE IF NOT EXISTS trials(
 id INTEGER PRIMARY KEY, at REAL, actor TEXT, hypothesis TEXT, candidate TEXT UNIQUE,
 score INTEGER, previous INTEGER, promoted INTEGER, revision TEXT);
"""


def rows(db: sqlite3.Connection, query: str, *args: Any) -> list[Row]:
    return [dict(row) for row in db.execute(query, args)]


MESSAGES = """SELECT e.*,r.parent,coalesce(r.root,e.seq) AS root
 FROM events e LEFT JOIN replies r ON r.seq=e.seq WHERE e.kind='message' """
VISIBLE = " AND (e.target IN ('global',?,?) OR e.actor=?) "


def event(
    db: sqlite3.Connection, actor: str, kind: str, text: str, target: str = ""
) -> None:
    db.execute(
        "INSERT INTO events VALUES(NULL,?,?,?,?,?)",
        (time.time(), actor, kind, text, target),
    )


def signature(config: Config, problem: Problem, demo: bool) -> str:
    return hashlib.sha256(
        f"{config.model_dump_json()}:{problem.version}:{demo}".encode()
    ).hexdigest()


class Store:
    def __init__(
        self,
        path: Path,
        config: Config,
        problem: Problem,
        demo: bool,
        domain_root: Path | None = None,
    ):
        self.path, self.config, self.problem, self.demo = path, config, problem, demo
        self.run_id = str(path.resolve())
        domain = domain_root or (
            Path(os.environ["SWARM_DOMAIN_ROOT"])
            if "SWARM_DOMAIN_ROOT" in os.environ
            else None
        )
        self.domain = path.parent
        if domain and not demo:
            version = hashlib.sha256(problem.version.encode()).hexdigest()[:16]
            self.domain = domain / config.problem / version
        self.domain.mkdir(parents=True, exist_ok=True)
        self.baseline = problem.score(problem.baseline)
        if type(self.baseline) is not int:
            raise ValueError("Evaluator baseline must be integer points")
        expected = signature(config, problem, demo)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    db.execute(stmt)
            current = db.execute("SELECT signature FROM run").fetchone()
            if current:
                if current[0] != expected:
                    raise ValueError(
                        "This state directory belongs to another configuration or mode"
                    )
                db.execute("UPDATE agents SET lease=NULL WHERE lease IS NOT NULL")
                event(db, "system", "recovered", "Controller restarted")
            else:
                db.execute("INSERT INTO run VALUES(?,?,0,0)", (expected, time.time()))
                for team in config.teams:
                    self.add(team, "operator", db)
                if config.supervisor:
                    db.execute(
                        "INSERT INTO agents(id,role,model,due) VALUES('supervisor','Supervisor',?,?)",
                        (config.supervisor, time.time()),
                    )

            db.execute("""CREATE TABLE IF NOT EXISTS domain.winners(
                ordinal INTEGER PRIMARY KEY, source TEXT, trial INTEGER, at REAL, actor TEXT,
                score INTEGER, candidate TEXT, revision TEXT)""")
            if not db.execute("SELECT 1 FROM domain.winners LIMIT 1").fetchone():
                db.execute(
                    "INSERT INTO domain.winners VALUES(0,'',0,?,'baseline',?,?,NULL)",
                    (time.time(), self.baseline, json.dumps(problem.baseline)),
                )
            # Import only verified improvements from runs created before the shared main ledger.
            latest = self.best(db)[0]
            for prior in rows(
                db,
                "SELECT * FROM trials WHERE promoted=1 AND score>? ORDER BY id",
                latest,
            ):
                if (
                    prior["score"] > latest
                    and problem.score(json.loads(prior["candidate"])) == prior["score"]
                ):
                    self.enqueue(db, prior["id"])
                    latest = prior["score"]
            for agent in rows(
                db, "SELECT id FROM agents WHERE id NOT IN (SELECT actor FROM sessions)"
            ):
                self.new_session(db, agent["id"])

    @staticmethod
    def new_session(db: sqlite3.Connection, actor: str) -> None:
        db.execute(
            "INSERT INTO sessions(actor,identity) VALUES(?,?)",
            (actor, str(uuid.uuid4())),
        )

    def bind(self, actor: str, lease: int, native: str) -> None:
        native = str(uuid.UUID(native))
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            current = db.execute(
                "SELECT native FROM sessions WHERE actor=?", (actor,)
            ).fetchone()[0]
            if current and current != native:
                raise ValueError("Harness resumed a different session")
            if not current:
                db.execute(
                    "UPDATE sessions SET native=? WHERE actor=?", (native, actor)
                )
                event(db, actor, "session", "Native session connected")

    def usage(self, actor: str, lease: int, incoming: int, outgoing: int) -> None:
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            db.execute(
                "UPDATE sessions SET input_tokens=input_tokens+?,output_tokens=output_tokens+? WHERE actor=?",
                (incoming, outgoing, actor),
            )

    def workspace(self, actor: str, lease: int, files: str | None = None) -> str:
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            if files is not None:
                db.execute("UPDATE sessions SET files=? WHERE actor=?", (files, actor))
            return db.execute(
                "SELECT files FROM sessions WHERE actor=?", (actor,)
            ).fetchone()[0]

    def inbox(
        self, actor: str, lease: int, after: int, root: int | None = None
    ) -> list[Row]:
        with self.transaction(False) as db:
            self.check_lease(db, actor, lease)
            return rows(
                db,
                MESSAGES
                + VISIBLE
                + " AND e.seq>? AND (? IS NULL OR coalesce(r.root,e.seq)=?) ORDER BY e.seq LIMIT 20",
                actor,
                actor.split("/")[0],
                actor,
                after,
                root,
                root,
            )

    @contextmanager
    def transaction(self, write: bool = True) -> Generator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute(
                "ATTACH DATABASE ? AS domain", (str(self.domain / "main.sqlite"),)
            )
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    def add(self, team: Team, actor: str, db: sqlite3.Connection) -> None:
        self.config.check_team(team)
        n, size = db.execute("""SELECT count(DISTINCT name),count(id) FROM teams
            JOIN agents ON team=name WHERE state!='retired'""").fetchone()
        if (
            n >= self.config.limits.teams
            or size + len(team.members) > self.config.limits.agents
        ):
            raise ValueError("Team or worker limit reached")
        if db.execute("SELECT 1 FROM teams WHERE name=?", (team.name,)).fetchone():
            raise ValueError("Team name already used")
        db.execute("INSERT INTO teams VALUES(?,?,'active')", (team.name, team.focus))
        event(db, actor, "created", f"Created team {team.name}", team.name)
        for m in team.members:
            self.insert_member(db, team.name, m)

    @staticmethod
    def insert_member(db: sqlite3.Connection, team: str, member: Member) -> None:
        key = f"{team}/{member.role}"
        db.execute(
            "INSERT INTO agents(id,team,role,model,due) VALUES(?,?,?,?,?)",
            (key, team, member.role, member.model, time.time()),
        )
        Store.new_session(db, key)
        event(db, key, "spawned", f"Joined {team}", team)

    def extend(self, db: sqlite3.Connection, action: Spawn) -> None:
        team = db.execute(
            "SELECT * FROM teams WHERE name=? AND state='active'", (action.team,)
        ).fetchone()
        if not team:
            raise ValueError("An active team is required")
        size = db.execute(
            "SELECT count(*) FROM agents JOIN teams ON name=team WHERE state!='retired'"
        ).fetchone()[0]
        if size >= self.config.limits.agents:
            raise ValueError("Worker limit reached")
        roster = [
            Member.model_validate(row)
            for row in rows(
                db, "SELECT role,model FROM agents WHERE team=?", team["name"]
            )
        ]
        self.config.check_team(
            Team(
                name=team["name"], focus=team["focus"], members=[*roster, action.member]
            )
        )
        self.insert_member(db, team["name"], action.member)

    def toggle(self, paused: bool) -> None:
        with self.transaction() as db:
            db.execute("UPDATE run SET paused=?", (paused,))
            if paused:
                db.execute("UPDATE agents SET lease=NULL")
            event(
                db,
                "operator",
                "paused" if paused else "resumed",
                "Swarm paused" if paused else "Swarm resumed",
            )

    def record(self, actor: str, lease: int, text: str) -> None:
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            event(db, actor, "step", text)

    def check_lease(
        self, db: sqlite3.Connection, actor: str, lease: int | None
    ) -> None:
        if (
            actor != "operator"
            and not db.execute(
                "SELECT 1 FROM agents WHERE id=? AND lease=?", (actor, lease)
            ).fetchone()
        ):
            raise ValueError("Turn expired")

    def act(
        self,
        actor: str,
        action: Team | Manage | Post | Submit | Spawn | Reply | Quiet,
        lease: int | None = None,
    ) -> None:
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            parent = None
            if isinstance(action, Quiet):
                return
            if isinstance(action, Reply):
                parent = db.execute(
                    MESSAGES + " AND e.seq=?", (action.parent,)
                ).fetchone()
                if not parent or (
                    actor != "operator"
                    and actor != parent["actor"]
                    and parent["target"] not in ("global", actor, actor.split("/")[0])
                ):
                    raise ValueError("Unknown or inaccessible parent")
                target = parent["target"]
                if (
                    target not in ("global",)
                    and not db.execute(
                        "SELECT 1 FROM teams WHERE name=?", (target,)
                    ).fetchone()
                ):
                    target = parent["actor"] if actor == parent["target"] else target
                    if actor not in (parent["actor"], parent["target"]):
                        raise ValueError("Private thread")
                action = Post(text=action.text, target=target)
            if isinstance(action, Post):
                target = action.target
                if (
                    target != "global"
                    and not db.execute(
                        """SELECT 1 WHERE ?='operator' UNION SELECT 1 FROM agents WHERE id=?
                    UNION SELECT 1 FROM teams WHERE name=? COLLATE BINARY""",
                        (target, target, target),
                    ).fetchone()
                ):
                    raise ValueError("Unknown recipient")
                if (
                    actor not in ("operator", "supervisor")
                    and target != "global"
                    and "/" not in target
                    and target not in ("operator", "supervisor", actor.split("/")[0])
                ):
                    raise ValueError("Other team's channel")
                if actor != "operator":
                    count = db.execute(
                        "SELECT count(*) FROM events WHERE actor=? AND kind='message' AND seq>(SELECT max(seq) FROM events WHERE actor=? AND kind='started')",
                        (actor, actor),
                    ).fetchone()[0]
                    if count >= 5:
                        raise ValueError("Message limit for this turn reached")
                event(db, actor, "message", action.text, target)
                if parent:
                    db.execute(
                        "INSERT INTO replies VALUES(last_insert_rowid(),?,?)",
                        (parent["seq"], parent["root"]),
                    )
                if actor == "operator" and target == "supervisor":
                    db.execute(
                        "UPDATE agents SET due=0 WHERE id='supervisor' AND lease IS NULL"
                    )
            elif isinstance(action, Submit):
                if actor in ("operator", "supervisor"):
                    raise ValueError("Only workers submit")
                self.evaluate(db, actor, action)
            elif actor not in ("operator", "supervisor"):
                raise ValueError("Workers cannot manage teams")
            elif isinstance(action, Spawn):
                self.extend(db, action)
            elif isinstance(action, Team):
                self.add(action, actor, db)
            else:
                state = {"pause": "paused", "resume": "active", "retire": "retired"}[
                    action.kind
                ]
                changed = db.execute(
                    "UPDATE teams SET state=? WHERE name=? AND state!='retired' AND state!=?",
                    (state, action.team, state),
                ).rowcount
                if not changed:
                    raise ValueError("Unknown, retired or unchanged team")
                db.execute(
                    "UPDATE agents SET lease=NULL,failures=0,due=? WHERE team=? COLLATE NOCASE",
                    (time.time(), action.team),
                )
                event(db, actor, state, f"{action.team} is {state}", action.team)

    def enqueue(self, db: sqlite3.Connection, trial: int | None) -> None:
        db.execute(
            """INSERT INTO domain.winners(source,trial,at,actor,score,candidate)
           SELECT ?,id,at,actor,score,candidate FROM trials WHERE id=?""",
            (self.run_id, trial),
        )

    def best(self, db: sqlite3.Connection) -> tuple[int, list[int]]:
        row = db.execute(
            "SELECT score,candidate FROM domain.winners ORDER BY ordinal DESC LIMIT 1"
        ).fetchone()
        return (
            (row[0], json.loads(row[1]))
            if row
            else (self.baseline, self.problem.baseline)
        )

    def evaluate(self, db: sqlite3.Connection, actor: str, action: Submit) -> None:
        candidate = json.dumps(action.candidate)
        prior = db.execute(
            "SELECT id FROM trials WHERE candidate=?", (candidate,)
        ).fetchone()
        if prior:
            event(db, actor, "duplicate", f"Reused experiment #{prior[0]}")
            return
        score = self.problem.score(action.candidate)
        if type(score) is not int:
            raise ValueError("Evaluator must return integer points")
        previous, _ = self.best(db)
        promoted = score > previous
        result = db.execute(
            "INSERT INTO trials VALUES(NULL,?,?,?,?,?,?,?,NULL)",
            (
                time.time(),
                actor,
                action.hypothesis,
                candidate,
                score,
                previous,
                promoted,
            ),
        )
        if promoted:
            self.enqueue(db, result.lastrowid)
        event(
            db,
            actor,
            "promoted" if promoted else "evaluated",
            f"#{result.lastrowid} · {score} pts · {action.hypothesis}",
        )

    def solved(self, db: sqlite3.Connection) -> bool:
        bound = getattr(self.problem, "upper_bound", None)
        return not self.demo and bound is not None and self.best(db)[0] >= bound

    def claim(self) -> Row | None:
        with self.transaction() as db:
            limits = self.config.limits
            run = db.execute("SELECT * FROM run").fetchone()
            active = db.execute(
                "SELECT count(*) FROM agents WHERE lease IS NOT NULL"
            ).fetchone()[0]
            if (
                run["paused"]
                or run["turns"] >= limits.turns
                or active >= limits.parallel
            ):
                return None
            agent = db.execute(
                """SELECT a.*, t.focus,s.native,s.identity,s.seen FROM agents a JOIN sessions s ON a.id=s.actor LEFT JOIN teams t ON a.team=t.name
                WHERE (state='active' OR team IS NULL) AND lease IS NULL AND due<=? AND failures<3
                AND (?=0 OR (a.id='supervisor' AND NOT EXISTS (
                    SELECT 1 FROM events WHERE actor='supervisor' AND kind='finished'
                    AND seq>(SELECT coalesce(max(seq),0) FROM events WHERE kind='promoted')
                )))
                ORDER BY due, a.rowid LIMIT 1""",
                (time.time(), self.solved(db)),
            ).fetchone()
            if not agent:
                return None
            lease = run["turns"] + 1
            db.execute("UPDATE run SET turns=?", (lease,))
            db.execute(
                "UPDATE agents SET lease=?,turns=turns+1 WHERE id=?",
                (lease, agent["id"]),
            )
            event(db, agent["id"], "started", f"Started turn {lease}")
            return dict(agent) | {"lease": lease}

    def finish(self, actor: str, lease: int, error: str = "", seen: int = 0) -> None:
        with self.transaction() as db:
            delay = self.config.limits.interval_seconds * (
                4 if actor == "supervisor" else 1
            )
            if db.execute(
                """UPDATE agents SET lease=NULL,due=?,failures=CASE WHEN ? THEN failures+1 ELSE 0 END
                WHERE id=? AND lease=?""",
                (time.time() + delay, bool(error), actor, lease),
            ).rowcount:
                if not error:
                    db.execute(
                        "UPDATE sessions SET seen=max(seen,?) WHERE actor=?",
                        (seen, actor),
                    )
                event(
                    db,
                    actor,
                    "error" if error else "finished",
                    error or f"Completed turn {lease}",
                )

    def context(self, actor: str) -> Row:
        with self.transaction(False) as db:
            score, candidate = self.best(db)
            return dict(
                solved=self.solved(db),
                score=score,
                candidate=candidate,
                teams=rows(
                    db, "SELECT name,focus,state FROM teams WHERE state!='retired'"
                ),
                agents=rows(
                    db,
                    "SELECT id,model,CASE WHEN ?='supervisor' OR id=? THEN native END AS native FROM agents JOIN sessions ON actor=id WHERE (team IS NULL OR team IN (SELECT name FROM teams WHERE state!='retired'))",
                    actor,
                    actor,
                ),
                messages=rows(
                    db,
                    MESSAGES + VISIBLE + " ORDER BY e.seq DESC LIMIT 12",
                    actor,
                    actor.split("/")[0],
                    actor,
                ),
                experiments=rows(
                    db,
                    "SELECT id,actor,hypothesis,score FROM trials ORDER BY id DESC LIMIT 10",
                ),
                operator_messages=rows(
                    db,
                    """SELECT text,target FROM events WHERE actor='operator' AND kind='message'
                  AND target IN ('global',?,?) ORDER BY seq DESC LIMIT 5""",
                    actor,
                    actor.split("/")[0],
                ),
                remaining=self.config.limits.turns
                - db.execute("SELECT turns FROM run").fetchone()[0],
            )

    def snapshot(self) -> Row:
        with self.transaction(False) as db:
            solved = self.solved(db)
            completed_at = None
            if (
                solved
                and not db.execute(
                    "SELECT 1 FROM agents WHERE lease IS NOT NULL"
                ).fetchone()
            ):
                completed_at = db.execute(
                    "SELECT max(at) FROM events WHERE kind IN ('finished','error')"
                ).fetchone()[0]
            return dict(
                completed_at=completed_at,
                run=rows(db, "SELECT started,paused,turns FROM run")[0],
                config=self.config.model_dump(),
                demo=self.demo,
                solved=solved,
                version=self.problem.version,
                instruction=self.problem.instruction,
                baseline=self.baseline,
                champion=rows(
                    db,
                    "SELECT ordinal,trial,actor,score,revision FROM domain.winners ORDER BY ordinal DESC LIMIT 1",
                )[0],
                progression=rows(
                    db,
                    "SELECT ordinal,actor,score,revision FROM domain.winners ORDER BY ordinal DESC LIMIT 100",
                ),
                score=self.best(db)[0],
                teams=rows(db, "SELECT * FROM teams"),
                agents=rows(
                    db,
                    """SELECT a.*,s.identity,s.native,s.seen,s.input_tokens,s.output_tokens,length(s.files) AS workspace_bytes,
                (SELECT count(*) FROM events e WHERE kind='message' AND e.seq>s.seen AND e.actor!=a.id AND e.target IN ('global',a.team,a.id)) AS unread
                FROM agents a JOIN sessions s ON a.id=s.actor ORDER BY a.rowid""",
                ),
                events=rows(db, "SELECT * FROM events ORDER BY seq DESC LIMIT 150"),
                messages=rows(
                    db,
                    MESSAGES + " ORDER BY e.seq DESC LIMIT 250",
                ),
                history=rows(
                    db,
                    "SELECT at,actor,kind,target FROM events WHERE kind IN ('started','finished','error','paused','retired','recovered') AND at>? ORDER BY seq",
                    (completed_at or time.time()) - 3600,
                ),
                timeline=rows(
                    db,
                    "SELECT * FROM events WHERE kind IN ('spawned','retired') ORDER BY seq",
                ),
                trials=rows(db, "SELECT * FROM trials ORDER BY id DESC LIMIT 100"),
                totals=rows(
                    db,
                    "SELECT count(*) AS trials,coalesce(sum(promoted),0) AS promotions FROM trials",
                )[0],
            )
