import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_swarm.config import Config, Post, Reply, Submit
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


def make(root, *, teams=2, rotation=None, members=1):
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


def test_rotation_requires_explicit_opt_in(tmp_path):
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


def test_long_assignment_and_joining_teams_share_only_public_discussion(tmp_path):
    store = make(tmp_path, teams=3)
    red, blue, green = store.claim(), store.claim(), store.claim()
    store.act(red["id"], Post(text="Found a useful approach"), red["lease"])
    first = store.snapshot()["messages"][0]["seq"]
    store.act(red["id"], Post(text="Internal draft", target="Red"), red["lease"])
    store.act(
        blue["id"],
        Reply(kind="reply", parent=first, text="I can try it"),
        blue["lease"],
    )
    play(store, blue, 100)
    play(store, green, 100)
    store.finish(red["id"], red["lease"])
    for i in range(25):
        if i == 14:
            store = make(tmp_path, teams=3)
        ready(store)
        agents = [store.claim() for _ in range(3)]
        assert store.snapshot()["assignments"] == {
            "Red": "one",
            "Blue": "one",
            "Green": "one",
        }
        for a in agents:
            ctx = store.context(a["id"])
            assert ctx["working_together"] == ["Blue", "Green", "Red"]
            assert [m["text"] for m in ctx["problem_discussion"]] == [
                "I can try it",
                "Found a useful approach",
            ]
            store.finish(a["id"], a["lease"])


def test_no_timeout_moves_stalled_team_while_other_work_is_open(tmp_path):
    store = make(tmp_path, teams=1)
    for _ in range(36):
        ready(store)
        a = store.claim()
        assert store.context(a["id"])["assignment"] == "one"
        store.finish(a["id"], a["lease"])


def test_published_report_tracks_per_problem_lift_and_recovery(tmp_path):
    store = make(tmp_path)
    publish(store)
    assert not store.report.merges
    red, blue = store.claim(), store.claim()
    play(store, red, 20)
    play(store, blue, 10)
    assert not store.report.merges
    publish(store)
    ready(store)
    red, blue = store.claim(), store.claim()
    play(store, red, 15)
    play(store, blue, 12)
    publish(store)
    report = store.report
    assert [(m.task, m.team, m.lift) for m in report.merges] == [
        ("one", "Red", "+20.00"),
        ("two", "Blue", "+10.00"),
        ("two", "Red", "+5.00"),
    ]
    assert report.tasks[1].lift == "+15.00"
    assert report.merges[-1].revision == report.revision
    assert store.snapshot()["report"]["merges"][-1]["team"] == "Red"
    resumed = make(tmp_path)
    publish(resumed)
    assert resumed.report == report


def test_reporting_failure_cannot_undo_publication(tmp_path, monkeypatch):
    store = make(tmp_path)

    def broken(report):
        raise OSError("private details")

    monkeypatch.setattr(store.problem, "write_report", broken)
    play(store, store.claim(), 12)
    publish(store)
    state = store.snapshot()
    assert state["champion"]["revision"] and store.retry_report_at
    assert "private details" not in str(state["events"])
    written = []
    monkeypatch.setattr(store.problem, "write_report", written.append)
    store.retry_report_at = 0.001
    publish(store)
    publish(store)
    assert written == [store.report]


def test_metric_direction_and_units():
    from agent_swarm.reporting import Presentation

    p = Presentation(
        title="Shipping",
        description="Minimize cost",
        higher_is_better=False,
        value=lambda score: score["cost"],
        unit=" USD",
    )
    assert p.lift({"cost": 10}, {"cost": 7.5}) == "+2.50 USD"
    assert p.label({"cost": 7.5}) == "7.50 USD"
    percent = Presentation(title="Coverage", description="Maximize coverage", unit="%")
    assert percent.lift(90, 91.25) == "+1.25 pp"


def test_private_standings_and_reports_survive_resume(tmp_path, monkeypatch):
    template = make(tmp_path / "template")
    config = template.config.model_copy(update={"standings": "run"})
    monkeypatch.setenv("SWARM_DOMAIN_ROOT", str(tmp_path / "shared"))
    paths = []
    monkeypatch.setattr(
        template.problem, "write_run_report", lambda report, path: paths.append(path)
    )

    def open_run(name):
        return Store(tmp_path / name / "state.sqlite", config, template.problem, False)

    first = open_run("first")
    play(first, first.claim(), 12)
    publish(first)
    second = open_run("second")
    publish(second)
    assert paths == [
        tmp_path.resolve() / name / "report" for name in ("first", "second")
    ]
    assert first.domain != second.domain
    assert not second.report.merges
    assert open_run("first").snapshot()["score"]["one"] == 12
