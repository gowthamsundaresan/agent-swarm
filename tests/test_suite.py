"""Rotation, restart safety and independent promotion without live model calls."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_swarm.config import Config, Submit
from agent_swarm.problem import Baseline, Problem
from agent_swarm.publish import publish
from agent_swarm.store import Store
from agent_swarm.suite import Suite
from agent_swarm.tools import Turn


class Points(Problem):
    version = "points-v1"

    def describe(self):
        return "Maximize points"

    def baseline(self):
        return Baseline(0, 0)

    def validate(self, candidate):
        if type(candidate) is not int or not 0 <= candidate <= 100:
            raise ValueError("Invalid points")

    def evaluate(self, candidate):
        return candidate

    def compare(self, challenger, incumbent):
        return challenger > incumbent

    def solved(self, score):
        return score == 100


def make(root, *, teams=2, rotation=12, members=1):
    cfg = Config.load(Path("examples/subscription.yaml"))
    cfg.supervisor = None
    cfg.problem = "many"
    cfg.limits.turns = "unlimited"
    cfg.limits.parallel = cfg.limits.agents = teams * members
    cfg.limits.teams = teams
    cfg.teams = [
        cfg.teams[0].model_copy(
            update={"name": name, "members": cfg.teams[0].members[:members]}
        )
        for name in ("Red", "Blue", "Green")[:teams]
    ]
    checked = Config.model_validate(cfg.model_dump())
    return Store(
        root / "state.sqlite",
        checked,
        Suite(
            {name: Points() for name in ["one", "two", "three"]},
            rotation_turns=rotation,
        ),
        False,
    )


def play(store, a, value):
    asyncio.run(
        store.submit(
            a["id"],
            a["lease"],
            Submit(kind="submit", hypothesis="test", candidate=value),
        )
    )
    store.finish(a["id"], a["lease"])


def ready(store):
    with store.transaction() as db:
        db.execute("UPDATE agents SET due=0")


def test_parallel_results_survive_rotation_restart_and_git(tmp_path):
    store = make(tmp_path)
    red, blue = store.claim(), store.claim()
    assert store.snapshot()["assignments"] == {"Red": "one", "Blue": "two"}
    assert Turn(store, red, False).problem is store.suite.problems["one"]
    play(store, red, 5)
    ready(store)
    red = store.claim()
    assert store.context(red["id"])["assignment"] == "three"
    play(store, blue, 5)
    assert store.snapshot()["score"] == {"one": 5, "two": 5, "three": 0}
    assert store.snapshot()["totals"]["trials"] == 2
    ready(store)
    blue = store.claim()
    assert store.context(blue["id"])["assignment"] == "one"
    assert store.experiment(blue["id"], blue["lease"])["candidate"] == 5
    play(store, blue, 7)
    play(store, red, 1)
    publish(store)
    saved = json.loads(
        subprocess.check_output(
            [
                "git",
                f"--git-dir={store.domain}/solutions.git",
                "show",
                "main:solution.json",
            ]
        )
    )
    assert saved["candidate"] == saved["score"] == {"one": 7, "two": 5, "three": 1}
    store = make(tmp_path)
    assert store.snapshot()["problems"]["one"]["leader"] == "Blue/Planner"
    ready(store)
    red = store.claim()
    assert store.context(red["id"])["assignment"] in {"one", "two"}
    play(store, red, 3)
    assert store.snapshot()["score"] == saved["score"]


def test_pending_work_stays_on_original_problem(tmp_path):
    store = make(tmp_path, teams=1, members=2)
    a, b = store.claim(), store.claim()
    play(store, a, 10)
    ready(store)
    c = store.claim()
    assert store.context(c["id"])["assignment"] == "two"
    assert store.context(b["id"])["assignment"] == "one"
    play(store, b, 8)
    assert store.snapshot()["score"] == {"one": 10, "two": 0, "three": 0}
    assert store.snapshot()["assignments"] == {"Red": "two"}
    with pytest.raises(ValueError):
        play(store, c, {"one": 99})


def test_perfect_and_own_leads_are_skipped(tmp_path):
    store = make(tmp_path)
    a, b = store.claim(), store.claim()
    play(store, a, 100)
    play(store, b, 10)
    ready(store)
    red, blue = store.claim(), store.claim()
    assert store.context(red["id"])["assignment"] == "two"
    assert store.context(blue["id"])["assignment"] == "three"
    play(store, red, 100)
    play(store, blue, 100)
    ready(store)
    assert store.snapshot()["solved"] and store.claim() is None


def test_no_self_challenge_or_hard_turn_cap(tmp_path):
    store = make(tmp_path, teams=1, rotation=2)
    with store.transaction() as db:
        db.execute("UPDATE run SET turns=100000")
    for value in (1, 2, 3):
        ready(store)
        a = store.claim()
        assert a["lease"] == 100000 + value
        assert store.context(a["id"])["remaining"] == "unlimited"
        play(store, a, value)
    ready(store)
    assert not store.claim() and not store.snapshot()["solved"]


def test_unproductive_turns_rotate(tmp_path):
    store = make(tmp_path, teams=1, rotation=2)
    for problem in ("one", "one", "two", "two", "three"):
        ready(store)
        a = store.claim()
        assert store.context(a["id"])["assignment"] == problem
        store.finish(a["id"], a["lease"])


@given(st.integers(0, 100), st.integers(0, 100))
def test_suite_requires_one_strict_improvement(a, b):
    suite = Suite({"x": Points(), "y": Points()})
    assert suite.compare({"x": a}, {"x": b}) == (a > b)
    assert not suite.compare({"x": a, "y": a}, {"x": b, "y": b})
    with pytest.raises(ValueError):
        suite.compare({"x": a}, {"y": b})


def test_new_team_covers_unstarted_problem_even_after_early_wins(tmp_path):
    store = make(tmp_path, teams=3)
    for task in ("one", "two", "three"):
        a = store.claim()
        assert store.context(a["id"])["assignment"] == task
        play(store, a, 5)
    ready(store)
    challenger = store.claim()
    assert store.context(challenger["id"])["assignment"] in ("two", "three")
