import asyncio
import json
import sys
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from . import notes, sandbox, supervision
from .config import Name, Post, Reply, Strict, Submit, SubmitFiles, Text
from .context import notification
from .literature import Assignment, LiteratureReport, schedule
from .problem import encode, invoke, validate_candidate
from .store import Row, Store


class Search(Strict):
    query: str = Field(default="", max_length=100)
    offset: int = Field(default=0, ge=0)


class Call(Strict):
    name: str = Field(min_length=1, max_length=64)
    arguments: Row


PUBLIC: dict[str, tuple[type[BaseModel], str]] = {
    "tool_search": (
        Search,
        "Search available tools by keyword. An empty query lists names and summaries. An exact name returns its argument schema.",
    ),
    "tool_call": (
        Call,
        "Run a named tool with its arguments object. Use {} for no arguments. Results include new messages.",
    ),
}


def definitions(tools: dict[str, tuple[type[BaseModel], str]]) -> list[Row]:
    return [
        dict(name=n, description=description, inputSchema=spec.model_json_schema())
        for n, (spec, description) in tools.items()
    ]


class Read(Strict):
    seq: int | None = Field(default=None, gt=0)
    wait_seconds: int = Field(default=0, ge=0, le=15)
    root: int | None = Field(default=None, gt=0)
    after: int = Field(default=0, ge=0)


class Send(Strict):
    text: Text
    target: Text = "global"


class Respond(Strict):
    parent: int = Field(gt=0)
    text: Text


class Run(Strict):
    command: str = Field(min_length=1, max_length=16000)


class Incumbent(Strict):
    pass


class Experiment(Strict):
    trial: int = Field(gt=0)
    include_candidate: bool = True
    prior: bool = False


class Catalog(Strict):
    offset: int = Field(default=0, ge=0)


class Champion(Strict):
    source: Name


class Transfer(Champion):
    token: str = Field(pattern=r"^[a-f0-9]{64}$")
    hypothesis: str = Field(min_length=1, max_length=1900)


class Stage(Strict):
    hypothesis: Text
    candidate_json: str = Field(min_length=1, max_length=512 * 1024)


TOOLS: dict[str, tuple[type[BaseModel], str]] = {
    "get_incumbent": (Incumbent, "Read the best verified candidate and its result."),
    "get_experiment": (
        Experiment,
        "Read a trial by number. Set prior=true for inherited experiments. Set include_candidate to false for just the hypothesis, score and metadata.",
    ),
    "submit_candidate": (
        Stage,
        "Stage one candidate as serialized JSON. Finish this turn with quiet to run the evaluation.",
    ),
    "notes_search": (
        notes.Search,
        "Search global notes by title and summary. Omit query for recent findings.",
    ),
    "notes_read": (
        notes.Read,
        "Read a shared Markdown note by note_id, optionally at a specific revision.",
    ),
    "notes_write": (
        notes.Write,
        "Record findings. Mathematics requires a problem certificate ID. Only its exact statement is certified. Prefer revising a related note with note_id and expected_revision. Use the board for discussion.",
    ),
    "board_read": (
        Read,
        "Read a full message by seq, a thread by root and after, or new messages with an optional wait up to 15 seconds.",
    ),
    "board_post": (
        Send,
        "Share a useful discovery or question with global, your team, or one agent ID.",
    ),
    "board_reply": (
        Respond,
        "Use only parent (integer message seq) and text. Do not send target. Audience is inherited.",
    ),
    "workspace_run": (
        Run,
        "Run a shell command in offline Python 3.13 Linux. Only small top-level UTF-8 files persist between commands.",
    ),
}


class Turn:
    def __init__(self, store: Store, agent: Row, can_run: bool):
        self.store = store
        self.actor = agent["id"]
        self.lease = agent["lease"]
        self.seen = agent["seen"]
        self.native = agent["native"]
        self.cwd = store.path.resolve().parent / "sessions" / agent["identity"]
        self.cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.observations: dict[str, Row] = {}
        self.tools = {
            n: spec
            for n, spec in TOOLS.items()
            if (n != "workspace_run" or can_run)
            and (
                self.actor != "supervisor"
                or n not in ("workspace_run", "submit_candidate")
            )
        }
        if self.actor == "supervisor":
            self.tools.update(supervision.TOOLS)
            if store.config.research and not store.demo:
                self.tools["assign_research"] = (
                    Assignment,
                    "Queue independent prior-art search or challenge of a current note revision. Specify task for suites.",
                )
        if agent.get("literature"):
            self.tools["report_literature"] = (
                LiteratureReport,
                "Post this turn's literature search to the global board once. Include primary paper URLs for findings. Use empty lists for unavailable data. Keep the report under 2,000 characters.",
            )
        self.problem, extensions = store.assigned_problem(self.actor, self.lease)
        if store.suite and store.suite.regimes:
            self.tools["list_regimes"] = (
                Catalog,
                "List regimes, constraints, objectives and current scores, five at a time.",
            )
            if store.suite.regimes.share_champions and self.actor != "supervisor":
                self.tools["inspect_champion"] = (
                    Champion,
                    "Read another regime's current candidate and test compatibility with your assignment.",
                )
                self.tools["stage_champion"] = (
                    Transfer,
                    "Use the inspection token to stage a compatible candidate for fresh evaluation here. Finish quietly.",
                )
        self.staged: Submit | None = None
        self.extensions = {
            "problem_" + name: tool
            for name, tool in extensions.items()
            if self.actor != "supervisor" or tool.allow_supervisor
        }
        for name, tool in self.extensions.items():
            self.tools[name] = (tool.arguments, tool.description)
        self.lock = asyncio.Lock()
        self.pending: set[asyncio.Task[None]] = set()
        self.calls = 0

    def from_files(self, action: SubmitFiles) -> Submit:
        if self.actor == "supervisor":
            raise ValueError("Only workers submit")
        saved = json.loads(self.store.workspace(self.actor, self.lease))
        if (
            len(set(action.files)) != len(action.files)
            or not set(action.files) <= saved.keys()
        ):
            raise ValueError("Select distinct, saved workspace files")
        return Submit(
            kind="submit",
            hypothesis=action.hypothesis,
            candidate={
                "parameters": json.loads(action.parameters_json),
                "files": {name: saved[name] for name in action.files},
            },
        )

    def inbox(self, *, full: bool = False) -> list[Row]:
        messages = self.store.inbox(self.actor, self.lease, self.seen)
        if messages:
            self.seen = messages[-1]["seq"]
        return [
            m if full else notification(m) for m in messages if m["actor"] != self.actor
        ]

    def search(self, request: Search) -> Row:
        query = request.query.casefold()
        if query in self.tools:
            return definitions({query: self.tools[query]})[0]
        matches = [
            dict(name=n, description=" ".join(d.split())[:160])
            for n, (_, d) in sorted(self.tools.items())
            if all(word in (n + " " + d).casefold() for word in query.split())
        ]
        end = request.offset + 10
        return dict(
            tools=matches[request.offset : end],
            next_offset=end if len(matches) > end else None,
        )

    async def call(self, name: str, args: Row) -> Row:
        async with self.lock:
            with self.store.transaction(False) as db:
                self.store.check_lease(db, self.actor, self.lease)
            self.calls += 1
            if self.calls > 32:
                raise ValueError("Tool call budget exhausted")
            if name == "tool_search":
                return self.search(Search.model_validate(args)) | {
                    "notifications": self.inbox()
                }
            if name == "tool_call":
                request = Call.model_validate(args)
                name, args = request.name, request.arguments
            if name not in self.tools:
                raise ValueError("Tool unavailable")
            action = self.tools[name][0].model_validate(args, strict=True)
            data: Row = {}
            if isinstance(action, (notes.Search, notes.Read, notes.Write)):
                data = notes.run(self.store, self.actor, self.lease, action)
            elif isinstance(action, Assignment):
                task = action.task or self.store.config.problem
                if self.store.suite:
                    if task not in self.store.suite.problems:
                        raise ValueError("Choose a suite task")
                elif task != self.store.config.problem:
                    raise ValueError("Unknown problem")
                with self.store.transaction() as db:
                    self.store.check_lease(db, self.actor, self.lease)
                    data = dict(review=schedule(db, action, task))
            elif isinstance(action, supervision.Decision):
                data = supervision.decide(
                    self.store, self.lease, action, self.observations
                )
            elif name in supervision.TOOLS:
                result = supervision.observe(self.store, self.lease, name, action)
                ref = f"{self.lease}-{self.calls}"
                self.observations[ref] = supervision.capture(name, ref, result)
                data = dict(observation=ref, result=result)
            elif name in self.extensions:
                try:
                    async with asyncio.timeout(25):
                        output = await invoke(self.extensions[name].run, action)
                        data["result"] = json.loads(encode(output, 65536))
                except Exception:
                    raise ValueError("Problem tool failed") from None
            elif isinstance(action, (Incumbent, Experiment)):
                trial = action.trial if isinstance(action, Experiment) else None
                data = self.store.experiment(
                    self.actor,
                    self.lease,
                    trial,
                    isinstance(action, Experiment) and action.prior,
                )
                if isinstance(action, Experiment) and not action.include_candidate:
                    data.pop("candidate")
            elif isinstance(action, Catalog):
                data = self.store.regime_catalog(self.actor, self.lease, action.offset)
            elif isinstance(action, Champion):
                data = self.store.champion(self.actor, self.lease, action.source)
                if isinstance(action, Transfer):
                    if self.staged is not None:
                        raise ValueError("Only one submission per turn")
                    if not data["compatible"] or data["token"] != action.token:
                        return dict(
                            staged=False,
                            reason="Inspect the current champion and check compatibility",
                            notifications=self.inbox(),
                        )
                    self.staged = Submit(
                        kind="submit",
                        hypothesis=f"From {action.source} · {action.hypothesis}",
                        candidate=data["candidate"],
                    )
                    data = dict(
                        staged=True, assignment=data["assignment"], source=action.source
                    )
            elif isinstance(action, Stage):
                if self.staged is not None:
                    raise ValueError("Only one submission per turn")
                candidate = json.loads(action.candidate_json)
                validate_candidate(self.problem, encode(candidate))
                self.staged = Submit(
                    kind="submit", hypothesis=action.hypothesis, candidate=candidate
                )
                data["staged"] = True
            elif isinstance(action, Read):
                if action.seq is not None:
                    if action.root or action.after or action.wait_seconds:
                        raise ValueError("Read a single message by seq alone")
                    messages = self.store.inbox(
                        self.actor, self.lease, 0, seq=action.seq
                    )
                    if not messages:
                        raise ValueError("Unknown message")
                    data["message"] = messages[0]
                elif action.root:
                    data["thread"] = self.store.inbox(
                        self.actor, self.lease, action.after, action.root
                    )
                else:
                    for _ in range(action.wait_seconds * 4):
                        if self.store.inbox(self.actor, self.lease, self.seen):
                            break
                        await asyncio.sleep(0.25)
            elif isinstance(action, LiteratureReport):
                self.store.act(self.actor, action, self.lease)
            elif isinstance(action, Send):
                self.store.act(
                    self.actor, Post(text=action.text, target=action.target), self.lease
                )
            elif isinstance(action, Respond):
                self.store.act(
                    self.actor,
                    Reply(kind="reply", parent=action.parent, text=action.text),
                    self.lease,
                )
            elif isinstance(action, Run):
                files = self.store.workspace(self.actor, self.lease)
                self.store.record(
                    self.actor, self.lease, "Sandbox command · " + action.command[:500]
                )
                result = await sandbox.execute(action.command, files)
                self.store.workspace(self.actor, self.lease, result.packed())
                data.update(
                    code=result.code, output=result.output, files=list(result.files)
                )
                self.store.record(
                    self.actor,
                    self.lease,
                    f"Sandbox exit {result.code} · {len(result.files)} files\n{result.output[:1500]}",
                )
            else:
                raise ValueError("Unknown tool")
            self.store.record(self.actor, self.lease, f"Tool · {name}")
            return data | {
                "notifications": self.inbox(full=isinstance(action, Read) and not data)
            }

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task
        self.pending.add(task)
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 3))
            result: Row
            if request["method"] == "tools/list":
                result = {"tools": definitions(PUBLIC)}
            else:
                try:
                    params = request["params"]
                    if params["name"] not in PUBLIC:
                        raise ValueError("Use tool_search or tool_call")
                    data = await self.call(params["name"], params.get("arguments", {}))
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(data, separators=(",", ":")),
                            }
                        ]
                    }
                except ValidationError:
                    result = {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": "Wrong arguments. Search the exact tool name for its schema.",
                            }
                        ],
                    }
                except (KeyError, ValueError, TypeError, OSError, TimeoutError):
                    result = {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": "Tool unavailable or failed. Check tool_search, permissions and limits.",
                            }
                        ],
                    }
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            self.pending.discard(task)

    @asynccontextmanager
    async def endpoint(self) -> AsyncGenerator[Row]:
        with tempfile.TemporaryDirectory(prefix="as-", dir="/tmp") as directory:
            path = Path(directory) / "bridge.sock"
            server = await asyncio.start_unix_server(self.handle, path, limit=2**20)
            async with server:
                try:
                    yield {
                        "command": sys.executable,
                        "args": ["-I", "-m", "agent_swarm.bridge", str(path)],
                    }
                finally:
                    for task in self.pending:
                        task.cancel()
                    await asyncio.gather(*self.pending, return_exceptions=True)
