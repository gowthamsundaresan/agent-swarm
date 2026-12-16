import asyncio
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_swarm.config import Config, Submit
from agent_swarm.problem import Baseline, Problem
from agent_swarm.publish import publish
from agent_swarm.regimes import Constraint, Objective, Regimes
from agent_swarm.reporting import Presentation
from agent_swarm.store import Store
from agent_swarm.suite import Suite
from agent_swarm.tools import Turn

AXES = (
    Objective(field="cost", direction="min", unit="credits"),
    Objective(field="output", direction="max"),
)


class Budget(Problem):
    version = "budget-1"

    def __init__(self, limit):
        self.limit = limit
        self.calls = 0

    def describe(self):
        return "Maximize output within budget"

    def validate(self, candidate):
        if type(candidate) is not int or not 0 <= candidate <= self.limit:
            raise ValueError("Over budget")

    def baseline(self):
        return Baseline(0, dict(cost=0, output=0))

    def evaluate(self, candidate):
        self.calls += 1
        return dict(cost=candidate, output=candidate * self.limit)

    def compare(self, challenger, incumbent):
        return challenger["output"] > incumbent["output"]

    def presentation(self):
        return Presentation(
            title=f"Budget {self.limit}",
            description=self.describe(),
            value=lambda s: s["output"],
        )


def suite(share=True):
    caps = {"small": 4, "large": 10, "medium": 6}
    return Suite(
        {k: Budget(limit) for k, limit in caps.items()},
        regimes=Regimes(
            constraints={
                k: (Constraint(name="Cost", op="<=", limit=n, unit="credits"),)
                for k, n in caps.items()
            },
            objectives=AXES,
            share_champions=share,
        ),
    )


def make(tmp_path, share=True):
    config = Config.load(Path("examples/subscription.yaml"))
    config.problem = "budgets"
    config.limits.parallel = 4
    config.teams[0].members = config.teams[0].members[:1]
    config.teams.append(config.teams[0].model_copy(update={"name": "Nova"}))
    return Store(tmp_path / "state.sqlite", config, suite(share), False)


def call(turn, name, **args):
    return asyncio.run(turn.call("tool_call", dict(name=name, arguments=args)))


def play(store, agent, candidate):
    action = Submit(kind="submit", hypothesis="test", candidate=candidate)
    asyncio.run(store.submit(agent["id"], agent["lease"], action))


def test_transfer_requires_fresh_evaluation_and_preserves_source(tmp_path):
    store = make(tmp_path)
    small, large = store.claim(), store.claim()
    play(store, small, 3)
    publish(store)
    turn = Turn(store, large, False)
    limits = store.context(large["id"])["constraints"]
    assert limits[0]["limit"] == 10
    catalog = call(turn, "list_regimes")
    assert catalog["regimes"]["large"]["constraints"] == limits
    assert catalog["regimes"]["small"]["score"]["output"] == 12
    before = store.snapshot()["report"]
    assert before["tasks"][1]["constraints"] == limits
    source = call(turn, "inspect_champion", source="small")
    assert source["compatible"] and source["candidate"] == 3
    assert call(
        turn,
        "stage_champion",
        source="small",
        token=source["token"],
        hypothesis="reuse",
    )["staged"]
    with pytest.raises(ValueError):
        call(turn, "submit_candidate", candidate_json="1", hypothesis="second")
    assert store.suite.problems["large"].calls == 0
    asyncio.run(store.submit(large["id"], large["lease"], turn.staged))
    publish(store)
    assert store.suite.problems["large"].calls == 1
    snapshot = store.snapshot()
    assert snapshot["score"]["small"]["output"] == 12
    assert snapshot["score"]["large"]["output"] == 30
    assert snapshot["report"]["frontier"]["points"][0]["dominated_by"] == ["large"]
    assert before["frontier"]["points"][0]["dominated_by"] == []
    assert [m["task"] for m in snapshot["report"]["merges"]] == ["small", "large"]


def test_transfer_rejects_stale_incompatible_unknown_and_unassigned(tmp_path):
    store = make(tmp_path)
    small, large, chief = store.claim(), store.claim(), store.claim()
    assert chief["id"] == "supervisor"
    assert "stage_champion" not in Turn(store, chief, False).tools
    turn = Turn(store, small, False)
    for name in ("small", "other"):
        with pytest.raises(ValueError):
            call(turn, "inspect_champion", source=name)
    old = call(turn, "inspect_champion", source="large")
    play(store, large, 2)
    assert not call(
        turn, "stage_champion", source="large", token=old["token"], hypothesis="old"
    )["staged"]
    play(store, large, 9)
    new = call(turn, "inspect_champion", source="large")
    assert not new["compatible"]
    assert not call(
        turn, "stage_champion", source="large", token=new["token"], hypothesis="bad"
    )["staged"]
    assert turn.staged is None
    store.finish(small["id"], small["lease"])
    with pytest.raises(ValueError):
        call(turn, "inspect_champion", source="large")


def test_sharing_requires_opt_in_and_direction_is_versioned(tmp_path):
    store = make(tmp_path, False)
    turn = Turn(store, store.claim(), False)
    assert "list_regimes" in turn.tools and "inspect_champion" not in turn.tools
    with pytest.raises(ValueError):
        store.champion(turn.actor, turn.lease, "large")
    assert suite(False).version != suite().version
    other = Suite(
        suite().problems,
        regimes=Regimes(
            objectives=(AXES[0], Objective(field="output", direction="min"))
        ),
    )
    assert (
        other.version
        != Suite(suite().problems, regimes=Regimes(objectives=AXES)).version
    )
    with pytest.raises(ValueError):
        Suite(suite().problems, regimes=Regimes(constraints={"missing": ()}))
    with pytest.raises(ValueError):
        Regimes(objectives=(AXES[0], AXES[0]))
    with pytest.raises(ValueError):
        Constraint(name="cost", op="<=", limit=float("nan"))


@pytest.mark.parametrize("value", [None, True, "3", float("inf")])
def test_bad_measures_cannot_enter_standings(value):
    tasks = suite()
    tasks.problems["large"].evaluate = lambda _: dict(cost=value, output=99)
    with pytest.raises(ValueError):
        asyncio.run(tasks.evaluate({"large": 2}))
    tasks.problems["small"].baseline = lambda: Baseline(0, dict(output=0))
    with pytest.raises(ValueError):
        tasks.baseline()


@given(
    st.lists(
        st.tuples(st.integers(-5, 5), st.integers(-5, 5), st.integers(-5, 5)),
        min_size=1,
        max_size=20,
    )
)
def test_frontier_uses_all_dimensions_and_preserves_ties(rows):
    spec = Regimes(objectives=(*AXES, Objective(field="delay", direction="min")))
    points = {
        str(i): dict(cost=x, output=y, delay=z) for i, (x, y, z) in enumerate(rows)
    }
    actual = spec.frontier(points)
    for point in actual.points:
        a, b, c = point.values
        assert point.dominated_by == tuple(
            str(i)
            for i, (x, y, z) in enumerate(rows)
            if x <= a and y >= b and z <= c and (x < a or y > b or z < c)
        )
    assert any(not p.dominated_by for p in actual.points)
