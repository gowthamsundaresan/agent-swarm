import asyncio
import json
from pathlib import Path

import pytest

from agent_swarm import bridge, providers, resources
from agent_swarm.config import Config, Post
from agent_swarm.problem import Legacy, Scheduling
from agent_swarm.store import Store
from agent_swarm.suite import Suite
from agent_swarm.tools import PUBLIC, Turn, definitions


def make(root, teams=1):
    cfg = Config.load(Path("examples/subscription.yaml"))
    limits = cfg.limits
    limits.teams, limits.agents, limits.team_size = 100, 200, 2
    limits.parallel = limits.turns = "unlimited"
    limits.evaluations = "auto"
    limits.evaluation_cpus, limits.evaluation_memory_mb = 2, 8192
    limits.supervisor_interval_seconds = 300
    for i in range(1, teams):
        cfg.teams.append(cfg.teams[0].model_copy(update={"name": f"Team{i}"}))
    suite = Suite({k: Legacy(Scheduling()) for k in ("one", "two")})
    return Store(root / "db", Config.model_validate(cfg.model_dump()), suite, False)


def test_one_hundred_teams_can_work_simultaneously(tmp_path):
    store = make(tmp_path, 100)
    agents = [store.claim() for _ in range(201)]
    assert len({a["lease"] for a in agents}) == 201
    assert agents[-1]["id"] == "supervisor"
    assert store.claim() is None
    assert len(store.snapshot()["assignments"]) == 100
    with pytest.raises(ValueError):
        store.act(
            "operator", store.config.teams[0].model_copy(update={"name": "Overflow"})
        )


def test_review_and_audited_actions(tmp_path):
    store = make(tmp_path)
    a, b, chief = store.claim(), store.claim(), store.claim()
    turn = Turn(store, chief, False)
    worker = Turn(store, a, True)
    team = store.config.teams[0].model_copy(update={"name": "Nova"})
    create = {"kind": "create", "team": team.model_dump(), "problem": "one"}
    with pytest.raises(ValueError, match="supervisor tool"):
        store.act("supervisor", team, chief["lease"])

    async def review():
        assert not (await worker.call("tool_search", {"query": "manage_team"}))["tools"]
        with pytest.raises(ValueError):
            await worker.call("tool_call", {"name": "resource_status", "arguments": {}})
        assert "inputSchema" in await turn.call("tool_search", {"query": "manage_team"})
        assert (await turn.call("tool_search", {}))["next_offset"] == 10
        assert (
            len(json.dumps(definitions(PUBLIC)))
            < len(json.dumps(definitions(turn.tools))) / 3
        )
        async with turn.endpoint() as server:

            async def tool(name, **args):
                packet = {
                    "method": "tools/call",
                    "params": {
                        "name": "tool_call",
                        "arguments": {"name": name, "arguments": args},
                    },
                }
                reply = await asyncio.to_thread(
                    bridge.forward, server["args"][-1], packet
                )
                assert not reply.get("isError"), reply
                return json.loads(reply["content"][0]["text"])

            async def decide(action, ref, expect="applied"):
                result = await tool(
                    "manage_team", action=action, reason="Test staffing", evidence=[ref]
                )
                assert result["outcome"] == expect, result

            for name in (
                "team_progress",
                "team_activity",
                "search_coverage",
                "merge_history",
            ):
                assert (await tool(name))["observation"]
            problems = await tool("problem_status")
            assert problems["result"]["problems"]["one"]["assigned"] == ["Atlas"]
            await decide(create, problems["observation"], "rejected")
            evidence = await tool("resource_status")
            assert evidence["result"]["running_workers"] == 2
            ref = evidence["observation"]
            await decide(create | {"problem": "missing"}, ref, "rejected")
            assert len(store.snapshot()["teams"]) == 1
            invalid = team.model_dump()
            invalid["members"].pop()
            await decide(create | {"team": invalid}, ref, "rejected")
            await decide(create, ref)
            assert store.snapshot()["assignments"]["Nova"] == "one"
            await decide({"kind": "pause", "team": "Atlas"}, ref, "rejected")
            for kind in ("pause", "resume", "retire"):
                await decide(
                    {"kind": kind, "team": "Atlas"},
                    (await tool("resource_status"))["observation"],
                )
            await decide(
                {"kind": "evaluations", "slots": 4},
                (await tool("resource_status"))["observation"],
            )
        assert store.pool.target() == 4
        with pytest.raises(ValueError):
            await Turn(store, b, False).call("board_read", {})
        store.finish("supervisor", chief["lease"])
        with pytest.raises(ValueError):
            await turn.call("resource_status", {})

    asyncio.run(review())
    again = make(tmp_path)
    assert again.pool.target() == 4
    records = again.snapshot()["decisions"]
    assert len(records) == 9
    assert records[0]["evidence"][0]["facts"]["free_teams"] == 99


def test_supervisor_review_wakes_during_turn_and_on_failure(tmp_path):
    store = make(tmp_path)
    a, _, chief = store.claim(), store.claim(), store.claim()
    store.act("operator", Post(text="Inspect resources"))
    store.finish("supervisor", chief["lease"])
    second = store.claim()
    assert second["id"] == "supervisor"
    store.finish("supervisor", second["lease"])
    assert store.claim() is None
    for i in range(3):
        store.finish(a["id"], a["lease"], "failed")
        if i < 2:
            with store.transaction() as db:
                db.execute("UPDATE agents SET due=0 WHERE id=?", (a["id"],))
            a = store.claim()
    assert store.claim()["id"] == "supervisor"
    assert "failures" in store.context("supervisor")["review_events"][0]["text"]


def test_prompt_prefix_delegation_and_usage(tmp_path):
    store = make(tmp_path)
    a = store.claim()
    turn = Turn(store, a, False)
    for harness in ("opus", "astra"):
        cmd = providers.native_command(
            store.config.models[harness], turn, {"command": "python", "args": []}
        )
        if harness == "opus":
            assert cmd[cmd.index("--tools") + 1] == "Agent"
            assert cmd[cmd.index("--allowedTools") + 1] == "Agent"
            assert "--restricted" in cmd and "--strict-mcp-config" in cmd
        else:
            assert cmd[cmd.index("multi_agent") - 1] == "--enable"
            assert cmd[cmd.index("shell_tool") - 1] == "--disable"
            assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    ctx = store.context(a["id"])
    first = providers.prompt(store.config, a, "One", ctx)
    second = providers.prompt(
        store.config, a, "Two", ctx | {"assignment": "two", "score": 777}
    )
    assert first.split("Current task")[0] == second.split("Current task")[0]
    assert first != second and "agents" not in json.loads(
        first.split("Current observations\n")[1]
    )
    for key, kind in [
        ("cached_input_tokens", "turn.completed"),
        ("cache_read_input_tokens", "result"),
    ]:
        providers.observe({"type": kind, "usage": {key: 65}}, turn)
    child = {
        "type": "result",
        "parent_tool_use_id": "child",
        "result": "ignored",
        "usage": {"cache_read_input_tokens": 42},
    }
    assert providers.extract(child, "claude") is None
    providers.observe(child, turn)
    assert store.snapshot()["agents"][0]["cached_tokens"] == 130


def test_capacity_follows_service_and_host(tmp_path, monkeypatch):
    proc, root = tmp_path / "proc", tmp_path / "cgroup"
    (proc / "self").mkdir(parents=True)
    (root / "slice/unit").mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/slice/unit\n")
    (proc / "meminfo").write_text("MemTotal: 167772160 kB\nMemAvailable: 100000000 kB")
    monkeypatch.setattr(resources.os, "cpu_count", lambda: 80)
    monkeypatch.setattr(
        resources.os, "sched_getaffinity", lambda pid: set(range(80)), raising=False
    )
    cap = resources.capacity
    monkeypatch.setattr(resources, "capacity", lambda: cap(proc, root))
    pool = make(tmp_path).pool
    (root / "slice/cpu.max").write_text("300000 100000")
    (root / "slice/unit/memory.max").write_text(str(6 * 1024**3))
    (root / "slice/unit/memory.current").write_text(str(1024**3))
    assert resources.capacity()["available_memory_bytes"] == 5 * 1024**3
    assert pool.target() == 1
    (root / "slice/cpu.max").write_text("1600000 100000")
    (root / "slice/unit/memory.max").write_text(str(32 * 1024**3))
    assert pool.target() == 4
    (root / "slice/cpu.max").write_text("max 100000")
    (root / "slice/unit/memory.max").write_text("max")
    assert pool.target() == 20


def test_evaluations_drain_and_cancel_in_order(tmp_path):
    pool = make(tmp_path).pool
    pool.resize(1)
    entered = []

    async def job(i):
        async with pool.slot(i):
            entered.append(i)

    async def schedule():
        async with pool.slot(1):
            queue = [asyncio.create_task(job(i)) for i in range(2, 5)]
            await asyncio.sleep(0)
            assert pool.status()["queued"] == 3
            queue[0].cancel()
            await asyncio.gather(queue[0], return_exceptions=True)
            assert not entered
            pool.resize(2)
            await asyncio.wait_for(asyncio.gather(*queue[1:]), timeout=2)
            assert entered == [3, 4]
            pool.resize(1)
            assert pool.status()["active"] == 1
        assert not pool.waiting and not pool.active

    asyncio.run(schedule())


def test_verified_improvement_requests_review(tmp_path):
    store = make(tmp_path)
    a, _, chief = store.claim(), store.claim(), store.claim()
    store.finish("supervisor", chief["lease"])
    assert store.claim() is None
    problem = Scheduling()
    action = problem.demo_action(3, a["id"], 834, problem.baseline)
    store.act(a["id"], action, a["lease"])
    assert store.claim()["id"] == "supervisor"
    assert "Improvement" in store.context("supervisor")["review_events"][0]["text"]


def test_delegation_events_only_record_the_request(tmp_path):
    store = make(tmp_path)
    turn = Turn(store, store.claim(), False)
    for record in (
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "name": "Agent", "input": "private"}]
            },
        },
        {
            "type": "item.started",
            "item": {
                "type": "collab_tool_call",
                "tool": "spawn_agent",
                "prompt": "private",
            },
        },
    ):
        providers.observe(record, turn)
        providers.observe(record | {"parent_tool_use_id": "child"}, turn)
    providers.observe(
        {"type": "item.started", "item": {"type": "collab_tool_call", "tool": "wait"}},
        turn,
    )
    steps = [e["text"] for e in store.snapshot()["events"] if e["kind"] == "step"]
    assert (
        steps == ["Waiting for native subagents"] + ["Requested a native subagent"] * 2
    )


def test_dispatch_recovers_after_contention_and_cancelled_workers(
    tmp_path, monkeypatch
):
    import sqlite3

    from agent_swarm import runtime

    store = make(tmp_path)
    store.toggle(True)
    monkeypatch.setattr(runtime.sandbox, "available", lambda: False)
    controller = runtime.Runtime(store)
    calls = []

    def publish(store):
        calls.append(True)
        if len(calls) == 1:
            busy = sqlite3.OperationalError("database is locked")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise busy

    monkeypatch.setattr(runtime, "publish", publish)

    async def verify():
        cancelled = asyncio.create_task(asyncio.sleep(30))
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        controller.tasks[99] = cancelled
        async with controller.running():
            async with asyncio.timeout(4):
                while len(calls) < 2:
                    await asyncio.sleep(0.02)
            assert not controller.tasks

    asyncio.run(verify())
