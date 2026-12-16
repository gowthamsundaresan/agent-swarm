import asyncio
import json
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_swarm.config import Config, Research
from agent_swarm.literature import LiteratureReport
from agent_swarm.problem import Legacy, Scheduling
from agent_swarm.providers import prompt
from agent_swarm.store import Store
from agent_swarm.suite import Suite
from agent_swarm.tools import Turn

DIRECTIONS = [
    "Find scheduling bounds",
    "Compare job orderings",
    "Test a published schedule",
]


def make(root, *, enabled=True, demo=False, suite=False):
    cfg = Config.load(Path("examples/subscription.yaml"))
    if enabled:
        cfg.research = Research(directions=DIRECTIONS)
    cfg.limits.parallel = "unlimited"
    problem = (
        Suite({k: Legacy(Scheduling()) for k in ("left", "right")})
        if suite
        else Scheduling()
    )
    return Store(root / "state.sqlite", cfg, problem, demo)


def render(store, agent):
    return prompt(store.config, agent, "Solve the task", store.context(agent["id"]))


def test_launch_for_initial_and_later_workers_and_supervisor(tmp_path):
    store = make(tmp_path)
    store.act("operator", store.config.teams[0].model_copy(update={"name": "Later"}))
    agents = [store.claim() for _ in range(5)]
    assert {a["team"] for a in agents} == {"Atlas", "Later", None}
    opening = "THINK BIG. You are geniuses. You can discover NEW SCIENCE. Use ALL the creativity you have. MEGA COOK. Break the frontier. Completely go for it."
    for a in agents:
        text = render(store, a)
        assert text.startswith(opening)
        assert json.loads(text.split("Current observations\n")[1])
        store.bind(a["id"], a["lease"], str(uuid.uuid4()))
    restarted = make(tmp_path)
    for _ in agents:
        a = restarted.claim()
        assert a["native"] and opening not in render(restarted, a)


def test_literature_routes_and_reports_survive_restart(tmp_path):
    store = make(tmp_path)
    worker, offline, chief = (store.claim() for _ in range(3))
    assert "report_literature" not in Turn(store, offline, False).tools
    assert "report_literature" not in render(store, offline)
    assert worker["literature"] == DIRECTIONS[0]
    assert chief["literature"] == DIRECTIONS[1]
    assert DIRECTIONS[0] in render(store, worker)
    assert DIRECTIONS[1] in render(store, chief)
    turn = Turn(store, worker, False)
    report = dict(
        outcome="found",
        queries=["load balancing"],
        sources=["https://example.org/paper"],
        finding="Different objective",
        test="Replay the assignments",
    )
    request = dict(name="report_literature", arguments=report)
    asyncio.run(turn.call("tool_call", request))
    with pytest.raises(ValueError, match="outstanding"):
        asyncio.run(turn.call("tool_call", request))
    with pytest.raises(ValueError, match="unavailable"):
        asyncio.run(Turn(store, offline, False).call("tool_call", request))
    (msg,) = store.snapshot()["messages"]
    assert msg["target"] == "global" and report["sources"][0] in msg["text"]
    restarted = make(tmp_path)
    pending, complete = restarted.context("supervisor")["literature"]
    assert pending["status"] == "unreported"
    assert complete["status"] == "found" and complete["seq"] == msg["seq"]
    with pytest.raises(ValueError, match="expired"):
        asyncio.run(turn.call("tool_call", request))
    agents = [restarted.claim() for _ in range(3)]
    assert [a["literature"] for a in agents if "literature" in a] == DIRECTIONS[2:]


@pytest.mark.parametrize("enabled,demo", [(False, False), (True, True)])
def test_no_automatic_search(tmp_path, enabled, demo):
    store = make(tmp_path, enabled=enabled, demo=demo)
    for _ in range(3):
        agent = store.claim()
        assert "literature" not in agent
        if not enabled:
            assert "literature" not in render(store, agent).lower()
        assert "report_literature" not in Turn(store, agent, False).tools


def test_each_suite_problem_gets_its_own_search(tmp_path):
    store = make(tmp_path, suite=True)
    store.act("operator", store.config.teams[0].model_copy(update={"name": "Later"}))
    agents = [store.claim() for _ in range(5)]
    assert "literature" not in next(a for a in agents if a["id"] == "supervisor")
    for a in agents:
        if a["model"] == "astra" and a["team"]:
            assert a["literature"] == DIRECTIONS[0]
            asyncio.run(
                Turn(store, a, False).call(
                    "report_literature",
                    dict(
                        outcome="blocked",
                        queries=[],
                        sources=[],
                        finding="No access",
                        test="Compare two schedules",
                    ),
                )
            )
    reports = store.context("supervisor")["literature"]
    assert {r["task"] for r in reports} == {"left", "right"}
    assert all(r["status"] == "blocked" for r in reports)


@given(st.sampled_from(["blocked", "no_match", "found"]), st.booleans(), st.booleans())
def test_evidence_requirements(outcome, queried, sourced):
    data = dict(
        outcome=outcome,
        queries=["term"] if queried else [],
        sources=["https://example.org"] if sourced else [],
        finding="status",
        test="prediction",
    )
    if (outcome != "blocked" and not queried) or (outcome == "found" and not sourced):
        with pytest.raises(ValueError):
            LiteratureReport(**data)
    else:
        assert LiteratureReport(**data).outcome == outcome


@pytest.mark.parametrize("directions", [[], [" "], ["X", " x "], [1]])
def test_invalid_research_directions(directions):
    with pytest.raises(ValueError):
        Research(directions=directions)


@given(
    st.lists(
        st.from_regex(r"[a-z]{1,14}", fullmatch=True),
        min_size=1,
        max_size=7,
        unique=True,
    )
)
def test_direction_order_and_exhaustion(directions):
    with TemporaryDirectory() as root:
        cfg = Config.load(Path("examples/subscription.yaml"))
        cfg.research = Research(directions=directions)
        cfg.supervisor = None
        cfg.teams[0].members = cfg.teams[0].members[:1]
        db = Store(Path(root) / "state.sqlite", cfg, Scheduling(), False)
        for expected in [*directions, None]:
            agent = db.claim()
            assert agent.get("literature") == expected
            assert ("report_literature" in Turn(db, agent, False).tools) == bool(
                expected
            )
            db.finish(agent["id"], agent["lease"])
            with db.transaction() as conn:
                conn.execute("UPDATE agents SET due=0")


def test_research_plan_is_part_of_run_identity(tmp_path):
    store = make(tmp_path)
    cfg = store.config
    cfg.research = Research(directions=["A different question"])
    with pytest.raises(ValueError, match="another configuration"):
        Store(store.path, cfg, Scheduling(), False)
