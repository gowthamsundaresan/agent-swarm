import concurrent.futures
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from agent_swarm.config import Config, Manage, Member, Post, Submit, Team
from agent_swarm.problem import Scheduling
from agent_swarm.publish import publish
from agent_swarm.store import Store
from agent_swarm.web import create_app


def config():
    return Config.load(Path("examples/demo.yaml"))


def make(root):
    return Store(root / "db", config(), Scheduling(), True)


def submit(db, agent, candidate):
    db.act(
        agent["id"],
        Submit(kind="submit", hypothesis="test", candidate=candidate),
        agent["lease"],
    )


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["Optimizer", "Analyst", "Researcher"]),
            st.sampled_from(["opus", "sol", "alias"]),
        ),
        min_size=1,
        max_size=5,
    )
)
def test_unique_even_if_aliases_differ(pairs):
    c = config()
    c.models["alias"] = c.models["opus"]
    t = Team(
        name="X", focus="focus", members=[Member(role=r, model=m) for r, m in pairs]
    )
    if (
        len(set(r for r, m in pairs))
        == len(set(c.models[m].id for r, m in pairs))
        == len(pairs)
    ):
        c.check_team(t)
    else:
        with pytest.raises(ValueError):
            c.check_team(t)


@given(st.lists(st.integers(1, 500), min_size=1, max_size=22))
@settings(max_examples=30, deadline=None)
def test_champion_monotonicity(seeds):
    with TemporaryDirectory() as d:
        db = make(Path(d))
        a = db.claim()
        current = db.baseline
        for seed in seeds:
            _, candidate = Scheduling().simulate(seed, Scheduling.baseline)
            submit(db, a, candidate)
            current = max(current, Scheduling().score(candidate))
        state = db.snapshot()
        assert state["score"] == current
        promotions = [t for t in reversed(state["trials"]) if t["promoted"]]
        for t in promotions:
            assert t["score"] > t["previous"]
        assert len({t["candidate"] for t in state["trials"]}) == len(state["trials"])


def test_concurrent_submit_and_git_recovery(tmp_path):
    db = make(tmp_path)
    workers = [db.claim() for _ in range(3)]
    choices = [
        Scheduling().simulate(n, Scheduling.baseline)[1] for n in range(3, 60, 3)
    ]
    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        list(
            pool.map(lambda p: submit(db, workers[p[0] % 3], p[1]), enumerate(choices))
        )
    publish(db)

    def head():
        return subprocess.check_output(
            [
                "git",
                "--git-dir",
                str(tmp_path / "solutions.git"),
                "rev-parse",
                "solutions/scheduling",
            ],
            text=True,
        ).strip()

    first = head()
    assert db.snapshot()["score"] == max(map(Scheduling().score, choices))
    assert (
        next(t for t in db.snapshot()["trials"] if t["promoted"])["revision"] == first
    )
    with db.transaction() as con:
        con.execute("UPDATE trials SET revision=NULL")
    publish(db)
    assert head() == first
    assert all(t["revision"] for t in db.snapshot()["trials"] if t["promoted"])


def test_recovery_and_revocation(tmp_path):
    db = make(tmp_path)
    a = db.claim()
    db.toggle(True)
    with pytest.raises(ValueError, match="expired"):
        submit(db, a, Scheduling.baseline)
    assert db.claim() is None
    db.toggle(False)
    a = db.claim()
    recovered = make(tmp_path)
    assert recovered.snapshot()["run"]["turns"] == 2
    with pytest.raises(ValueError, match="expired"):
        submit(recovered, a, Scheduling.baseline)
    with pytest.raises(ValueError, match="another configuration"):
        Store(tmp_path / "db", config(), Scheduling(), False)


def test_races_respect_parallel_and_total_limits(tmp_path):
    c = config()
    c.limits.turns = 4
    db = Store(tmp_path / "db", c, Scheduling(), True)
    with concurrent.futures.ThreadPoolExecutor(10) as pool:
        active = [a for a in pool.map(lambda _: db.claim(), range(20)) if a]
    assert len(active) == 3
    for a in active:
        db.finish(a["id"], a["lease"])
    assert db.claim()["lease"] == 4
    assert not db.claim()


def test_capability_and_channel_scopes(tmp_path):
    db = make(tmp_path)
    a = db.claim()
    for msg in [
        Post(text="hidden", target="Nova"),
        Manage(kind="retire", team="Atlas"),
        config().teams[1],
    ]:
        with pytest.raises(ValueError):
            db.act(a["id"], msg, a["lease"])
    db.act(a["id"], Post(text="private", target="Nova/Optimizer"), a["lease"])
    assert db.context("Nova/Optimizer")["messages"][0]["text"] == "private"
    assert not db.context("Nova/Researcher")["messages"]
    with pytest.raises(ValueError):
        submit(db, a, [99])
    with pytest.raises(ValidationError):
        Submit.model_validate(
            dict(kind="submit", hypothesis="x", candidate=[1], score=10000)
        )


def test_team_slots_reused_only_on_retirement(tmp_path):
    c = config()
    c.limits.agents = 8
    db = Store(tmp_path / "db", c, Scheduling(), True)
    new = c.teams[0].model_copy(update={"name": "Test"})
    db.act("operator", Manage(kind="pause", team="Atlas"))
    with pytest.raises(ValueError, match="limit"):
        db.act("operator", new)
    db.act("operator", Manage(kind="retire", team="Atlas"))
    db.act("operator", new)
    with pytest.raises(ValueError):
        db.act("operator", Manage(kind="resume", team="Atlas"))


def test_local_dashboard_and_tamper_rejection(tmp_path):
    db = make(tmp_path)
    client = TestClient(create_app(db), base_url="http://localhost")
    assert client.get("/").status_code == 200
    assert client.post("/control", json="pause").status_code == 403
    client.headers.update({"Origin": "http://localhost", "X-Swarm": "dashboard"})
    assert client.post("/control", json="pause").status_code == 204
    assert client.get("/state").json()["run"]["paused"]
    assert (
        client.post("/control", json={"kind": "submit", "score": 1000}).status_code
        == 422
    )
    assert (
        client.post(
            "/control", json=json.loads(config().teams[0].model_dump_json())
        ).status_code
        == 409
    )


def test_dynamic_member_obeys_policy(tmp_path):
    from agent_swarm.config import Spawn

    db = make(tmp_path)
    extra = Spawn(
        kind="spawn", team="Atlas", member=Member(role="Researcher", model="sonnet")
    )
    worker = db.claim()
    with pytest.raises(ValueError):
        db.act(worker["id"], extra, worker["lease"])
    db.act("operator", extra)
    with pytest.raises(ValueError, match="unique"):
        db.act("operator", extra)
    assert len(db.snapshot()["agents"]) == 9


def test_solved_live_run_only_allows_supervisor_wrap_up(tmp_path):
    c = Config.load(Path("deployment/codex.yaml"))
    db = Store(tmp_path / "db", c, Scheduling(), False)
    worker = db.claim()
    submit(db, worker, [3, 3, 3, 0, 2, 0, 0, 3, 2, 3, 1, 1, 2, 0, 3, 1, 2, 3, 3, 2])
    db.finish(worker["id"], worker["lease"])
    assert db.snapshot()["solved"]
    supervisor = db.claim()
    assert supervisor["id"] == "supervisor"
    db.finish("supervisor", supervisor["lease"], "Rejected malformed action")
    db.act("operator", Post(target="supervisor", text="Retry"))
    retry = db.claim()
    assert retry["id"] == "supervisor"
    db.finish("supervisor", retry["lease"])
    assert db.claim() is None
