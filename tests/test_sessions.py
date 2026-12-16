import asyncio
import json
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_swarm import providers, sandbox
from agent_swarm.config import Config, Post, Quiet, Reply, Submit
from agent_swarm.problem import Scheduling
from agent_swarm.publish import publish
from agent_swarm.store import Store
from agent_swarm.tools import Turn


def make(root, domain=None):
    return Store(
        root / "db",
        Config.load(Path("deployment/mixed.yaml")),
        Scheduling(),
        False,
        domain,
    )


def test_native_session_and_delivery_survive_restart(tmp_path):
    store = make(tmp_path)
    a = store.claim()
    token = str(uuid.uuid4())
    store.bind(a["id"], a["lease"], token)
    with pytest.raises(ValueError):
        store.bind(a["id"], a["lease"], str(uuid.uuid4()))
    store.act("operator", Post(text="evidence"))
    turn = Turn(store, a, False)
    assert turn.inbox()[0]["text"] == "evidence"
    store = make(tmp_path)
    chief = store.claim()
    assert chief["id"] == "supervisor"
    store.finish("supervisor", chief["lease"])
    b = store.claim()
    assert b["native"] == token and b["identity"] == a["identity"]
    assert store.context("supervisor")["agents"][0]["native"] == token
    assert not store.context("Atlas/Optimizer")["agents"][0]["native"]
    resumed = Turn(store, b, False)
    assert resumed.inbox()[0]["text"] == "evidence"
    store.act(b["id"], Quiet(kind="quiet"), b["lease"])
    store.finish(b["id"], b["lease"], seen=resumed.seen)
    assert store.snapshot()["agents"][0]["unread"] == 0
    assert len(store.snapshot()["messages"]) == 1
    assert (
        "resume"
        in providers.native_command(
            store.config.models["sonnet"], resumed, {"command": "python", "args": []}
        )[-2]
    )


def test_cross_harness_live_notification_and_thread_scope(tmp_path):
    store = make(tmp_path)
    a, b = store.claim(), store.claim()
    planner, optimizer = Turn(store, a, False), Turn(store, b, False)

    async def conversation():
        waiting = asyncio.create_task(planner.call("board_read", {"wait_seconds": 2}))
        await asyncio.sleep(0.03)
        await optimizer.call("board_post", {"text": "question", "target": a["id"]})
        msg = (await waiting)["notifications"][0]
        await planner.call("board_reply", {"parent": msg["seq"], "text": "finding"})
        reply = (await optimizer.call("board_read", {}))["notifications"][0]
        assert reply["target"] == b["id"]
        assert reply["parent"] == reply["root"] == msg["seq"]
        assert (
            len((await planner.call("board_read", {"root": msg["seq"]}))["thread"]) == 2
        )
        store.finish(b["id"], b["lease"])
        chief = store.claim()
        assert chief["id"] == "supervisor"
        assert store.context("supervisor")["messages"] == []
        with pytest.raises(ValueError):
            store.act(
                "supervisor",
                Reply(kind="reply", parent=msg["seq"], text="no"),
                chief["lease"],
            )
        with pytest.raises(ValueError):
            await optimizer.call("board_post", {"text": "stale"})

    asyncio.run(conversation())


def test_notification_backlog_and_lease_rejection(tmp_path):
    store = make(tmp_path)
    a = store.claim()
    turn = Turn(store, a, False)
    for i in range(31):
        store.act("operator", Post(text=str(i)))
    assert [int(m["text"]) for m in turn.inbox() + turn.inbox()] == list(range(31))
    assert turn.inbox() == []
    store.toggle(True)
    store.finish(a["id"], a["lease"], seen=turn.seen)
    assert store.snapshot()["agents"][0]["unread"] == 31
    with pytest.raises(ValueError):
        store.bind(a["id"], a["lease"], str(uuid.uuid4()))


def test_stdio_mcp_uses_scoped_tools(tmp_path):
    store = make(tmp_path)
    turn = Turn(store, store.claim(), False)

    async def request():
        async with turn.endpoint() as server:
            proc = await asyncio.create_subprocess_exec(
                server["command"], *server["args"], stdin=-1, stdout=-1
            )
            packet = [
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
                {"id": 2, "method": "tools/list"},
                *[
                    {
                        "id": i,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    }
                    for i, (name, args) in enumerate(
                        [
                            (
                                "tool_call",
                                {"name": "board_post", "arguments": {"text": "hi"}},
                            ),
                            (
                                "tool_call",
                                {
                                    "name": "workspace_run",
                                    "arguments": {"command": "true"},
                                },
                            ),
                            ("tool_search", {"query": "board_post"}),
                            ("board_post", {"text": "bypass"}),
                        ],
                        3,
                    )
                ],
            ]
            data, _ = await proc.communicate(
                b"".join((json.dumps(x) + "\n").encode() for x in packet)
            )
            results = [json.loads(line)["result"] for line in data.splitlines()]
            assert {x["name"] for x in results[1]["tools"]} == {
                "tool_search",
                "tool_call",
            }
            schema = json.loads(results[4]["content"][0]["text"])["inputSchema"]
            assert schema["required"] == ["text"]
            assert results[5]["isError"] and len(store.snapshot()["messages"]) == 1
            assert (
                results[3]["isError"]
                and store.snapshot()["messages"][0]["actor"] == turn.actor
            )

    asyncio.run(request())


def test_workspace_isolation_and_sandbox_constraints(tmp_path, monkeypatch):
    store = make(tmp_path)
    a, b = store.claim(), store.claim()

    async def fake(command, files):
        assert files == "{}"
        return sandbox.Result(code=0, files={"a.py": "ok"}, output="done")

    monkeypatch.setattr(sandbox, "execute", fake)
    asyncio.run(Turn(store, a, True).call("workspace_run", {"command": "true"}))
    assert json.loads(store.workspace(a["id"], a["lease"])) == {"a.py": "ok"}
    assert store.workspace(b["id"], b["lease"]) == "{}"
    args = sandbox.command("test")
    assert set(
        [
            "--network=none",
            "--cap-drop=ALL",
            "--read-only",
            "--user=65534:65534",
            "--pids-limit=48",
        ]
    ) <= set(args)
    assert not any(a.startswith(("--volume", "--mount", "--privileged")) for a in args)
    for files in ({"../outside": "x"}, {"data": "x" * (sandbox.MAX_FILES + 1)}):
        with pytest.raises(ValueError):
            sandbox.Result(code=0, files=files, output="").packed()


def test_shared_main_cannot_regress_across_runs(tmp_path):
    domain = tmp_path / "shared"
    stores = [make(tmp_path / str(i), domain) for i in range(2)]
    holders = [db.claim() for db in stores]

    def propose(i):
        db = stores[i % 2]
        worker = holders[i % 2]
        candidate = Scheduling().simulate(3 * i, Scheduling.baseline)[1]
        db.act(
            worker["id"],
            Submit(kind="submit", hypothesis="foo", candidate=candidate),
            worker["lease"],
        )

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(propose, range(1, 16)))
    publish(stores[0])
    publish(stores[1])
    other = make(tmp_path / "third", domain)
    state = other.snapshot()
    assert state["score"] == max(
        Scheduling().score(Scheduling().simulate(i * 3, Scheduling.baseline)[1])
        for i in range(1, 16)
    )
    assert state["score"] > other.baseline
    trial = other.claim()
    other.act(
        trial["id"],
        Submit(
            kind="submit",
            hypothesis="tie",
            candidate=other.context(trial["id"])["candidate"],
        ),
        trial["lease"],
    )
    assert other.snapshot()["totals"]["promotions"] == 0
    repo = other.domain / "solutions.git"

    def git(*args):
        return subprocess.check_output(
            ["git", "--git-dir", str(repo), *args], text=True
        ).strip()

    assert git("rev-parse", "main") == state["champion"]["revision"]
    scores = [
        json.loads(git("show", f"{rev}:solution.json"))["score"]
        for rev in git("rev-list", "--reverse", "main").splitlines()
    ]
    assert scores == sorted(set(scores))
    assert scores[0] == other.baseline and scores[-1] == state["score"]


def session_tokens(store, actor):
    agent = next(a for a in store.snapshot()["agents"] if a["id"] == actor)
    return agent["input_tokens"], agent["cached_tokens"], agent["output_tokens"]


def test_codex_usage_is_a_session_total_across_restarts(tmp_path):
    store = make(tmp_path)
    store.claim()
    first = Turn(store, store.claim(), False)
    native = str(uuid.uuid4())
    providers.observe({"type": "thread.started", "thread_id": native}, first)
    event = {
        "type": "turn.completed",
        "usage": {"input_tokens": 120, "cached_input_tokens": 90, "output_tokens": 15},
    }
    providers.observe(event, first)
    providers.observe(event, first)
    assert session_tokens(store, first.actor) == (120, 90, 15)

    reopened = make(tmp_path)
    turns = [Turn(reopened, reopened.claim(), False) for _ in range(2)]
    resumed = next(t for t in turns if t.actor == first.actor)
    assert resumed.native == native
    providers.observe({"type": "thread.started", "thread_id": native}, resumed)
    providers.observe(
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 310,
                "cached_input_tokens": 250,
                "output_tokens": 37,
            },
        },
        resumed,
    )
    assert session_tokens(reopened, first.actor) == (310, 250, 37)
    with pytest.raises(ValueError):
        providers.observe(event, first)
    assert session_tokens(reopened, first.actor) == (310, 250, 37)


def test_claude_turns_include_cache_reads_and_writes_once(tmp_path):
    store = make(tmp_path)
    turn = Turn(store, store.claim(), False)
    record = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "cache_read_input_tokens": 90,
            "cache_creation_input_tokens": 25,
            "output_tokens": 15,
        },
    }
    providers.observe(record, turn)
    providers.observe(record | {"parent_tool_use_id": "child"}, turn)
    assert session_tokens(store, turn.actor) == (120, 90, 15)
    store.finish(turn.actor, turn.lease)
    with store.transaction() as db:
        db.execute("UPDATE agents SET due=0 WHERE id=?", (turn.actor,))
    resumed = Turn(store, store.claim(), False)
    assert resumed.actor == turn.actor
    providers.observe(
        {"type": "result", "usage": {"input_tokens": 30, "output_tokens": 2}},
        resumed,
    )
    assert session_tokens(store, turn.actor) == (150, 90, 17)
