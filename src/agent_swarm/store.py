import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from .config import Config, Manage, Member, Post, Quiet, Reply, Spawn, Submit, Team
from .literature import LiteratureReport, assign_search
from .problem import (
    Legacy,
    Problem,
    ProblemTool,
    Score,
    VectorProblem,
    checked_baseline,
    checked_score,
    encode,
    improves,
    invoke,
    registered_tools,
    validate_candidate,
)
from .problem import adapt as adapt_problem
from .reporting import Report
from .resources import EvaluationPool
from .suite import Suite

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
CREATE INDEX IF NOT EXISTS events_actor ON events(actor,kind,seq);
CREATE TABLE IF NOT EXISTS decisions(
 id INTEGER PRIMARY KEY, at REAL, lease INTEGER, action TEXT, team TEXT, problem TEXT,
 reason TEXT, evidence TEXT, outcome TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS evaluation_target(singleton INTEGER PRIMARY KEY, slots INTEGER);
CREATE TABLE IF NOT EXISTS cache_usage(actor TEXT PRIMARY KEY, tokens INTEGER);
CREATE TABLE IF NOT EXISTS literature(
 task TEXT, direction TEXT, actor TEXT, lease INTEGER UNIQUE, outcome TEXT, seq INTEGER,
 PRIMARY KEY(task,direction));
CREATE TABLE IF NOT EXISTS prior_trials(
 id INTEGER PRIMARY KEY, source TEXT, actor TEXT, hypothesis TEXT, candidate TEXT, score INTEGER);
CREATE TABLE IF NOT EXISTS reviews(
 id INTEGER PRIMARY KEY, task TEXT, note_id INTEGER, revision INTEGER, mode TEXT,
 question TEXT, lease INTEGER UNIQUE, report TEXT);
CREATE TABLE IF NOT EXISTS note_revisions(
 note_id INTEGER, revision INTEGER, current INTEGER NOT NULL,
 title TEXT, title_key TEXT, summary TEXT, markdown TEXT, digest TEXT,
 refs TEXT, author TEXT, updated REAL, PRIMARY KEY(note_id,revision));
CREATE UNIQUE INDEX IF NOT EXISTS note_title ON note_revisions(title_key) WHERE current=1;
CREATE UNIQUE INDEX IF NOT EXISTS note_body ON note_revisions(digest) WHERE current=1;
CREATE INDEX IF NOT EXISTS note_recent ON note_revisions(updated,note_id) WHERE current=1;
CREATE TABLE IF NOT EXISTS trials(
 id INTEGER PRIMARY KEY, at REAL, actor TEXT, hypothesis TEXT, candidate TEXT UNIQUE,
 score INTEGER, previous INTEGER, promoted INTEGER, revision TEXT);
CREATE INDEX IF NOT EXISTS trials_actor ON trials(actor);
"""


def rows(db: sqlite3.Connection, query: str, *args: Any) -> list[Row]:
    result = [dict(row) for row in db.execute(query, args)]
    for row in result:
        for field in ("score", "previous"):
            if field in row:
                row[field] = restore_score(row[field])
    return result


def pack_score(score: Score) -> int | str:
    return score if type(score) is int else "json:" + encode(score)


def restore_score(value: int | str) -> Score:
    if isinstance(value, str):
        return checked_score(json.loads(value.removeprefix("json:")))
    return value


MESSAGES = """SELECT e.*,r.parent,coalesce(r.root,e.seq) AS root
 FROM events e LEFT JOIN replies r ON r.seq=e.seq WHERE e.kind='message' """
VISIBLE = " AND (e.target IN ('global',?,?) OR e.actor=?) "


def event(
    db: sqlite3.Connection, actor: str, kind: str, text: str, target: str = ""
) -> int:
    seq = db.execute(
        "INSERT INTO events VALUES(NULL,?,?,?,?,?)",
        (time.time(), actor, kind, text, target),
    ).lastrowid
    assert seq is not None
    return seq


def signature(config: Config, problem: Problem, demo: bool) -> str:
    absent = {k for k, v in config.limits.model_dump().items() if v is None}
    data = config.model_dump_json(
        exclude={
            "limits": absent,
            "standings": config.standings == "shared",
            **({"research": True} if config.research is None else {}),
        }
    )
    return hashlib.sha256(f"{data}:{problem.version}:{demo}".encode()).hexdigest()


class Store:
    def __init__(
        self,
        path: Path,
        config: Config,
        problem: Problem | VectorProblem,
        demo: bool,
        domain_root: Path | None = None,
    ):
        problem = adapt_problem(problem)
        self.path, self.config, self.problem, self.demo = path, config, problem, demo
        self.suite = problem if isinstance(problem, Suite) else None
        self.report: Report | None = None
        self.retry_report_at = 0.0
        self.instruction = problem.describe()
        self.extensions = registered_tools(problem)
        self._active: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._transactions = threading.RLock()
        self.pool = EvaluationPool(config.limits)
        self.run_id = str(path.resolve())
        domain = domain_root or (
            Path(os.environ["SWARM_DOMAIN_ROOT"])
            if "SWARM_DOMAIN_ROOT" in os.environ
            else None
        )
        self.domain = path.parent
        if domain and not demo and config.standings == "shared":
            version = hashlib.sha256(problem.version.encode()).hexdigest()[:16]
            self.domain = domain / config.problem / version
        self.domain.mkdir(parents=True, exist_ok=True)
        initial_data, self.baseline = checked_baseline(problem)
        expected = signature(config, problem, demo)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    db.execute(stmt)
            target = db.execute(
                "SELECT slots FROM evaluation_target WHERE singleton=1"
            ).fetchone()
            if target:
                self.pool.resize(target[0])
            if self.suite:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS domain.leaders(task TEXT PRIMARY KEY, actor TEXT, source TEXT)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS assignments(team TEXT PRIMARY KEY, task TEXT, turns INTEGER)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS visits(team TEXT, task TEXT, lease INTEGER, PRIMARY KEY(team,task))"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS targets(actor TEXT PRIMARY KEY, task TEXT)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS public_topics(seq INTEGER PRIMARY KEY, task TEXT)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS public_tasks ON public_topics(task,seq)"
                )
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
                    (time.time(), pack_score(self.baseline), initial_data),
                )
            start = db.execute(
                "SELECT score,candidate FROM domain.winners WHERE ordinal=0"
            ).fetchone()
            if restore_score(start[0]) != self.baseline or start[1] != initial_data:
                raise ValueError("Baseline changed. Use a new problem version and run.")
            if isinstance(problem, Legacy):
                latest = self.best(db)[0]
                for prior in rows(
                    db,
                    "SELECT * FROM trials WHERE promoted=1 AND score>? ORDER BY id",
                    latest,
                ):
                    if (
                        improves(self.problem, prior["score"], latest)
                        and problem.evaluate(json.loads(prior["candidate"]))
                        == prior["score"]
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

    def usage(
        self,
        actor: str,
        lease: int,
        incoming: int | None,
        outgoing: int | None,
        cached: int | None = None,
        *,
        cumulative: bool = False,
    ) -> None:
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            if cumulative:
                db.execute(
                    "UPDATE sessions SET input_tokens=coalesce(?,input_tokens),output_tokens=coalesce(?,output_tokens) WHERE actor=?",
                    (incoming, outgoing, actor),
                )
                if cached is not None:
                    db.execute(
                        "INSERT OR REPLACE INTO cache_usage(actor,tokens) VALUES(?,?)",
                        (actor, cached),
                    )
                return
            if cached:
                db.execute(
                    "INSERT INTO cache_usage VALUES(?,?) ON CONFLICT(actor) DO UPDATE SET tokens=tokens+excluded.tokens",
                    (actor, cached),
                )
            db.execute(
                "UPDATE sessions SET input_tokens=input_tokens+?,output_tokens=output_tokens+? WHERE actor=?",
                (incoming or 0, outgoing or 0, actor),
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
        self,
        actor: str,
        lease: int,
        after: int,
        root: int | None = None,
        *,
        seq: int | None = None,
    ) -> list[Row]:
        with self.transaction(False) as db:
            self.check_lease(db, actor, lease)
            scope = (actor, actor.split("/")[0], actor)
            if seq is not None:
                return rows(db, MESSAGES + VISIBLE + " AND e.seq=?", *scope, seq)
            return rows(
                db,
                MESSAGES
                + VISIBLE
                + " AND e.seq>? AND (? IS NULL OR coalesce(r.root,e.seq)=?) ORDER BY e.seq LIMIT 20",
                *scope,
                after,
                root,
                root,
            )

    @contextmanager
    def transaction(self, write: bool = True) -> Generator[sqlite3.Connection]:
        with self._transactions:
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
        action: Team
        | Manage
        | Post
        | Submit
        | Spawn
        | Reply
        | Quiet
        | LiteratureReport,
        lease: int | None = None,
    ) -> None:
        if isinstance(action, Submit):
            if isinstance(self.problem, Legacy):
                data = self.prepare(actor, lease, action)
                if data is not None:
                    self._commit_trial(
                        actor,
                        lease,
                        action,
                        data,
                        self.problem.evaluate(json.loads(data)),
                    )
            else:
                asyncio.run(self.submit(actor, lease, action))
            return
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            parent = None
            outcome = None
            if isinstance(action, LiteratureReport):
                outcome = action.outcome
                search = db.execute(
                    "SELECT task,direction FROM literature WHERE actor=? AND lease=? AND seq IS NULL",
                    (actor, lease),
                ).fetchone()
                if not search:
                    raise ValueError("No outstanding literature assignment")
                if db.execute(
                    "SELECT 1 FROM reviews WHERE lease=?", (lease,)
                ).fetchone():
                    if action.outcome == "found" and not action.comparison:
                        raise ValueError(
                            "Classify the comparison to the reviewed claim"
                        )
                    db.execute(
                        "UPDATE reviews SET report=? WHERE lease=?",
                        (action.model_dump_json(), lease),
                    )
                action = Post(text=action.message(*search))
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
                seq = event(db, actor, "message", action.text, target)
                if outcome:
                    db.execute(
                        "UPDATE literature SET seq=?,outcome=? WHERE lease=?",
                        (seq, outcome, lease),
                    )
                if parent:
                    db.execute(
                        "INSERT INTO replies VALUES(?,?,?)",
                        (seq, parent["seq"], parent["root"]),
                    )
                if self.suite and target == "global":
                    topic = self.target(db, actor)
                    if parent:
                        original = db.execute(
                            "SELECT task FROM public_topics WHERE seq=?",
                            (parent["seq"],),
                        ).fetchone()
                        if original:
                            topic = original[0]
                    if topic:
                        db.execute(
                            "INSERT INTO public_topics VALUES(?,?)", (seq, topic)
                        )
                if actor == "operator" and target in ("supervisor", "global"):
                    self.wake(db, "Operator message")
            elif actor != "operator":
                raise ValueError("Management requires the supervisor tool")
            else:
                self.manage(db, actor, action)

    def wake(self, db: sqlite3.Connection, reason: str) -> None:
        if self.config.supervisor:
            db.execute("UPDATE agents SET due=0 WHERE id='supervisor'")
            event(db, "system", "review", reason, "supervisor")

    def manage(
        self, db: sqlite3.Connection, actor: str, action: Team | Spawn | Manage
    ) -> None:
        if isinstance(action, Spawn):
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

    def best(self, db: sqlite3.Connection) -> tuple[Score, Any]:
        row = db.execute(
            "SELECT score,candidate FROM domain.winners ORDER BY ordinal DESC LIMIT 1"
        ).fetchone()
        return restore_score(row[0]), json.loads(row[1])

    def target(self, db: sqlite3.Connection, actor: str) -> str | None:
        if not self.suite or actor in ("supervisor", "operator"):
            return None
        row = db.execute("SELECT task FROM targets WHERE actor=?", (actor,)).fetchone()
        if not row:
            raise ValueError("No assigned problem")
        return str(row[0])

    def assigned_problem(
        self, actor: str, lease: int
    ) -> tuple[Problem, dict[str, ProblemTool]]:
        if self.suite and actor != "supervisor":
            with self.transaction(False) as db:
                self.check_lease(db, actor, lease)
                key = self.target(db, actor)
                assert key
                return self.suite.problems[key], self.suite.extensions[key]
        return self.problem, self.extensions

    def duplicate(self, db: sqlite3.Connection, actor: str, data: str) -> bool:
        prior = db.execute(
            "SELECT id FROM trials WHERE candidate=?", (data,)
        ).fetchone()
        if prior:
            event(db, actor, "duplicate", f"Reused experiment #{prior[0]}")
        return bool(prior)

    def prepare(self, actor: str, lease: int | None, action: Submit) -> str | None:
        if actor in ("supervisor", "operator"):
            raise ValueError("Only workers submit")
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            task = self.target(db, actor)
            data = encode({task: action.candidate} if task else action.candidate)
            if self.duplicate(db, actor, data):
                return None
        validate_candidate(self.problem, data)
        return data

    async def submit(self, actor: str, lease: int | None, action: Submit) -> None:
        key = encode(action.candidate)
        if self.suite:
            with self.transaction(False) as db:
                self.check_lease(db, actor, lease)
                key = encode([self.target(db, actor), action.candidate])
        lock = self._active.setdefault(key, asyncio.Lock())
        async with lock:
            data = self.prepare(actor, lease, action)
            if data is None:
                return
            assert lease is not None
            async with self.pool.slot(lease):
                self.record(actor, lease, "Evaluating submission")
                deadline = asyncio.timeout(
                    self.config.limits.evaluation_timeout_seconds or 3600
                )
                async with deadline:
                    score = checked_score(
                        await invoke(self.problem.evaluate, json.loads(data))
                    )
                if deadline.expired():
                    raise TimeoutError("Evaluation deadline exceeded")
                self._commit_trial(actor, lease, action, data, score)

    def _commit_trial(
        self, actor: str, lease: int | None, action: Submit, data: str, score: Score
    ) -> None:
        with self.transaction() as db:
            self.check_lease(db, actor, lease)
            if self.duplicate(db, actor, data):
                return
            previous, incumbent = self.best(db)
            task = self.target(db, actor)
            if task:
                assert isinstance(previous, dict) and isinstance(score, dict)
                if set(score) != {task} or set(json.loads(data)) != {task}:
                    raise ValueError("Wrong problem for this turn")
                compared: Score = {task: previous[task]}
            else:
                compared = previous
            promoted = improves(self.problem, score, compared)
            result = db.execute(
                "INSERT INTO trials VALUES(NULL,?,?,?,?,?,?,?,NULL)",
                (
                    time.time(),
                    actor,
                    action.hypothesis,
                    data,
                    pack_score(score),
                    pack_score(compared),
                    promoted,
                ),
            )
            if promoted and task:
                assert isinstance(previous, dict) and isinstance(score, dict)
                merged = checked_score(previous | score)
                db.execute(
                    """INSERT INTO domain.winners(source,trial,at,actor,score,candidate)
                    VALUES(?,?,?,?,?,?)""",
                    (
                        self.run_id,
                        result.lastrowid,
                        time.time(),
                        actor,
                        pack_score(merged),
                        encode(incumbent | json.loads(data)),
                    ),
                )
                db.execute(
                    "INSERT OR REPLACE INTO domain.leaders VALUES(?,?,?)",
                    (task, actor, self.run_id),
                )
                assert self.suite
                finished = (
                    self.suite.problems[task].solved(checked_score(score[task])) is True
                )
                db.execute(
                    "DELETE FROM assignments WHERE task=? AND (team=? OR ?)",
                    (task, actor.split("/")[0], finished),
                )
            elif promoted:
                self.enqueue(db, result.lastrowid)
            if promoted:
                self.wake(db, f"Improvement by {actor}")
            event(
                db,
                actor,
                "promoted" if promoted else "evaluated",
                f"#{result.lastrowid} · {encode(score)[:200]} · {action.hypothesis}",
            )

    def solved(self, db: sqlite3.Connection) -> bool:
        return not self.demo and self.problem.solved(self.best(db)[0]) is True

    def regime_catalog(self, actor: str, lease: int, offset: int) -> Row:
        suite = self.suite
        if not suite or not suite.regimes:
            raise ValueError("Regimes are disabled")
        with self.transaction(False) as db:
            self.check_lease(db, actor, lease)
            scores, _ = self.best(db)
            board = suite.board(db, scores, self.run_id)
            target = self.target(db, actor)
        spec = suite.regimes
        keys = list(board)[offset : offset + 5]
        return dict(
            assignment=target,
            objectives=[o.model_dump() for o in spec.objectives],
            regimes={
                k: dict(
                    **board[k],
                    constraints=[c.model_dump() for c in spec.constraints.get(k, ())],
                )
                for k in keys
            },
            next_offset=offset + 5 if offset + 5 < len(board) else None,
        )

    def champion(self, actor: str, lease: int, source: str) -> Row:
        suite = self.suite
        if not suite or not suite.regimes or not suite.regimes.share_champions:
            raise ValueError("Champion sharing is disabled")
        with self.transaction(False) as db:
            self.check_lease(db, actor, lease)
            target = self.target(db, actor)
            if not target or source == target or source not in suite.problems:
                raise ValueError("Choose another regime")
            scores, candidates = self.best(db)
            assert isinstance(scores, dict)
            candidate = candidates[source]
            source_score = scores[source]
        token = hashlib.sha256(
            encode([suite.version, source, target, candidate]).encode()
        ).hexdigest()
        try:
            validate_candidate(suite.problems[target], encode(candidate))
        except ValueError:
            compatible = False
        else:
            compatible = True
        return dict(
            source=source,
            assignment=target,
            source_score=source_score,
            candidate=candidate,
            compatible=compatible,
            token=token,
        )

    def experiment(
        self, actor: str, lease: int, trial: int | None = None, prior: bool = False
    ) -> Row:
        with self.transaction(False) as db:
            self.check_lease(db, actor, lease)
            if trial is None:
                score, candidate = self.best(db)
                task = self.target(db, actor)
                if task:
                    assert isinstance(score, dict)
                    return dict(
                        problem=task, score=score[task], candidate=candidate[task]
                    )
                return dict(score=score, candidate=candidate)
            records = rows(
                db,
                "SELECT * FROM prior_trials WHERE id=?"
                if prior
                else "SELECT * FROM trials WHERE id=?",
                trial,
            )
            if not records:
                raise ValueError("Unknown experiment")
            return records[0] | {"candidate": json.loads(records[0]["candidate"])}

    def claim(self) -> Row | None:
        with self.transaction() as db:
            limits = self.config.limits
            run = db.execute("SELECT * FROM run").fetchone()
            active = db.execute(
                "SELECT count(*) FROM agents WHERE lease IS NOT NULL"
            ).fetchone()[0]
            if (
                run["paused"]
                or (limits.turns != "unlimited" and run["turns"] >= limits.turns)
                or (limits.parallel != "unlimited" and active >= limits.parallel)
            ):
                return None
            solved = self.solved(db)
            available = db.execute(
                """SELECT a.*, t.focus,s.native,s.identity,s.seen FROM agents a JOIN sessions s ON a.id=s.actor LEFT JOIN teams t ON a.team=t.name
                WHERE (state='active' OR team IS NULL) AND lease IS NULL AND due<=? AND failures<3
                AND (?=0 OR (a.id='supervisor' AND (due=0 OR NOT EXISTS (
                    SELECT 1 FROM events WHERE actor='supervisor' AND kind='finished'
                    AND seq>(SELECT coalesce(max(seq),0) FROM events WHERE kind='promoted')
                ))))
                ORDER BY due, a.rowid""",
                (time.time(), solved),
            ).fetchall()
            lease = run["turns"] + 1
            task = None
            board = (
                self.suite.board(db, self.best(db)[0], self.run_id)
                if self.suite and available
                else {}
            )
            for agent in available:
                if not self.suite or not agent["team"]:
                    break
                team = agent["team"]
                task = self.suite.assign(db, team, board)
                if task:
                    db.execute(
                        "INSERT OR REPLACE INTO targets VALUES(?,?)",
                        (agent["id"], task),
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO visits VALUES(?,?,?)",
                        (team, task, lease),
                    )
                    break
            else:
                return None
            if agent["id"] == "supervisor":
                db.execute(
                    "UPDATE agents SET due=? WHERE id='supervisor'", (time.time(),)
                )
            db.execute("UPDATE run SET turns=?", (lease,))
            db.execute(
                "UPDATE agents SET lease=?,turns=turns+1 WHERE id=?",
                (lease, agent["id"]),
            )
            event(
                db,
                agent["id"],
                "started",
                f"Started turn {lease}" + (f" · {task}" if task else ""),
            )
            claimed = dict(agent) | {"lease": lease}
            if (
                self.config.research
                and not self.demo
                and not solved
                and self.config.models[agent["model"]].harness == "codex"
                and (task or not self.suite)
            ):
                problem = task or self.config.problem
                direction = assign_search(
                    db, problem, agent["id"], lease, self.config.research.directions
                )
                if direction:
                    claimed["literature"] = direction
                    event(
                        db,
                        agent["id"],
                        "literature",
                        f"Literature assignment · {problem} · {direction[:120]}",
                    )
            return claimed

    def finish(self, actor: str, lease: int, error: str = "", seen: int = 0) -> None:
        with self.transaction() as db:
            delay = self.config.limits.interval_seconds
            if actor == "supervisor":
                delay = self.config.limits.supervisor_interval_seconds or 4 * delay
            if db.execute(
                """UPDATE agents SET lease=NULL,due=CASE WHEN id='supervisor' AND due=0 THEN 0 ELSE ? END,failures=CASE WHEN ? THEN failures+1 ELSE 0 END
                WHERE id=? AND lease=?""",
                (time.time() + delay, bool(error), actor, lease),
            ).rowcount:
                if (
                    error
                    and actor != "supervisor"
                    and db.execute(
                        "SELECT failures FROM agents WHERE id=?", (actor,)
                    ).fetchone()[0]
                    == 3
                ):
                    self.wake(db, f"Three consecutive failures for {actor}")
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
            task = self.target(db, actor)
            extra: Row = {}
            if self.suite:
                extra = dict(
                    assignment=task, problems=self.suite.board(db, score, self.run_id)
                )
                regimes = self.suite.regimes
                if regimes:
                    extra["regime_tools"] = ["list_regimes"]
                    if task and regimes.share_champions:
                        extra["regime_tools"].extend(
                            ["inspect_champion", "stage_champion"]
                        )
                    if task and task in regimes.constraints:
                        extra["constraints"] = [
                            c.model_dump() for c in regimes.constraints[task]
                        ]
            if actor == "supervisor":
                if self.config.research:
                    extra["research_notes"] = rows(
                        db,
                        "SELECT note_id,revision,title,summary FROM note_revisions WHERE current=1 ORDER BY updated DESC LIMIT 6",
                    )
                    extra["pending_reviews"] = rows(
                        db,
                        """SELECT r.id,r.note_id,r.revision,r.mode,r.question FROM reviews r JOIN note_revisions n USING(note_id,revision) WHERE n.current=1 AND report IS NULL ORDER BY id LIMIT 8""",
                    )
                    extra["literature"] = rows(
                        db,
                        """SELECT task,direction,actor,seq,coalesce(outcome,
                        CASE WHEN EXISTS(SELECT 1 FROM agents WHERE agents.lease=l.lease)
                        THEN 'assigned' ELSE 'unreported' END) AS status
                        FROM literature l ORDER BY lease DESC LIMIT 12""",
                    )
                extra["review_events"] = rows(
                    db,
                    "SELECT seq,text FROM events WHERE kind='review' AND seq>coalesce((SELECT seq FROM events WHERE actor='supervisor' AND kind='started' ORDER BY seq DESC LIMIT 1 OFFSET 1),0) ORDER BY seq DESC LIMIT 10",
                )
            if task:
                assert isinstance(score, dict)
                score, candidate = checked_score(score[task]), candidate[task]
                extra["problem_discussion"] = rows(
                    db,
                    MESSAGES
                    + " AND e.target='global' AND e.seq IN (SELECT seq FROM public_topics WHERE task=? ORDER BY seq DESC LIMIT 8) ORDER BY e.seq DESC",
                    task,
                )
                extra["working_together"] = [
                    row[0]
                    for row in db.execute(
                        "SELECT team FROM assignments JOIN teams ON name=team WHERE task=? AND state='active' ORDER BY team",
                        (task,),
                    )
                ]
            limit = self.config.limits.turns
            return dict(
                **extra,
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
                    "SELECT id,actor,hypothesis,score FROM trials "
                    + ("WHERE json_type(candidate, ?) IS NOT NULL " if task else "")
                    + "ORDER BY id DESC LIMIT 10",
                    *([f'$."{task}"'] if task else []),
                ),
                operator_messages=rows(
                    db,
                    """SELECT seq,text,target FROM events WHERE actor='operator' AND kind='message'
                  AND target IN ('global',?,?) ORDER BY seq DESC LIMIT 5""",
                    actor,
                    actor.split("/")[0],
                ),
                remaining=limit
                if limit == "unlimited"
                else limit - db.execute("SELECT turns FROM run").fetchone()[0],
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
            extra: Row = {}
            if self.suite:
                extra = dict(
                    problems=self.suite.board(db, self.best(db)[0], self.run_id),
                    assignments=dict(db.execute("SELECT team,task FROM assignments")),
                )
            decisions = rows(db, "SELECT * FROM decisions ORDER BY id DESC LIMIT 100")
            for decision in decisions:
                decision["evidence"] = json.loads(decision["evidence"])
            if self.config.research:
                from .notes import research_view

                extra["research"] = research_view(db)
            extra["decisions"] = decisions
            extra["evaluations"] = self.pool.status()
            report = self.report
            if report:
                extra["report"] = report.model_copy(
                    update={"merges": report.merges[-100:]}
                ).model_dump(mode="json")
            return dict(
                **extra,
                completed_at=completed_at,
                run=rows(db, "SELECT started,paused,turns FROM run")[0],
                config=self.config.model_dump(),
                demo=self.demo,
                solved=solved,
                version=self.problem.version,
                instruction=self.instruction,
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
                    """SELECT a.*,s.identity,s.native,s.seen,s.input_tokens,s.output_tokens,coalesce((SELECT tokens FROM cache_usage WHERE actor=a.id),0) AS cached_tokens,length(s.files) AS workspace_bytes,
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
