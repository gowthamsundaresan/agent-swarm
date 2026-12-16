"""Contract checks use a separate objective with lower-is-better metrics."""

import ast
import asyncio
import json
import re
import subprocess
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ConfigDict, ValidationError

from agent_swarm.config import Config, Post, Quiet, Submit, SubmitFiles
from agent_swarm.problem import (
    Baseline,
    Problem,
    ProblemTool,
    checked_score,
    registered_tools,
)
from agent_swarm.providers import invoke, output_schema
from agent_swarm.publish import publish
from agent_swarm.runtime import Runtime
from agent_swarm.store import Store
from agent_swarm.tools import Turn


class CostArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int


class Packing(Problem):
    version = "packing-1"

    def __init__(self):
        self.evaluations = 0

    def describe(self):
        return "Minimize the total cost of packing three items."

    def baseline(self):
        return Baseline({"boxes": 3}, {"cost": 7.5, "feasible": True})

    def validate(self, candidate):
        if (
            not isinstance(candidate, dict)
            or not set(candidate) <= {"boxes", "label"}
            or type(candidate.get("boxes")) is not int
            or candidate["boxes"] < 1
        ):
            raise ValueError("Invalid box count")

    async def evaluate(self, candidate):
        self.evaluations += 1
        await asyncio.sleep(0)
        return {"cost": candidate["boxes"] * 2.5, "feasible": True}

    def compare(self, challenger, incumbent):
        return challenger["feasible"] and challenger["cost"] < incumbent["cost"]

    def tools(self):
        async def estimate(args):
            return {"cost": 2.5 * args.count}

        return [ProblemTool("estimate", "Estimate packaging cost", CostArgs, estimate)]


def make(root, problem=None, domain=None):
    config = Config.load(Path("examples/subscription.yaml"))
    config.problem = "packing"
    config.limits.parallel = 3
    return Store(root / "db", config, problem or Packing(), False, domain_root=domain)


def submit(db, worker, candidate):
    return db.submit(
        worker["id"],
        worker["lease"],
        Submit(kind="submit", hypothesis="trial", candidate=candidate),
    )


def test_out_of_order_commits_and_recovery(tmp_path):
    async def race():
        started, release = asyncio.Event(), asyncio.Event()

        class Slow(Packing):
            async def evaluate(self, candidate):
                started.set()
                await release.wait()
                return await super().evaluate(candidate)

        domain = tmp_path / "shared"
        slow = make(tmp_path / "first", Slow(), domain)
        other = make(tmp_path / "second", domain=domain)
        a, b = slow.claim(), other.claim()
        task = asyncio.create_task(submit(slow, a, {"boxes": 2}))
        await asyncio.wait_for(started.wait(), 1)
        # Another controller can acquire the same ledger while grading is suspended.
        slow.act("operator", Post(text="still responsive"))
        await submit(other, b, {"boxes": 1})
        release.set()
        await task
        assert slow.snapshot()["trials"][0]["promoted"] == 0
        assert slow.snapshot()["trials"][0]["previous"]["cost"] == 2.5
        await submit(slow, a, {"boxes": 1, "label": "tie"})
        publish(slow)
        recovered = make(tmp_path / "first", domain=domain)
        history = recovered.snapshot()["progression"]
        assert [x["score"]["cost"] for x in history] == [2.5, 7.5]
        artifact = json.loads(
            subprocess.check_output(
                [
                    "git",
                    f"--git-dir={slow.domain / 'solutions.git'}",
                    "show",
                    "main:solution.json",
                ]
            )
        )
        assert artifact["candidate"] == {"boxes": 1}
        assert artifact["score"] == history[0]["score"]

    asyncio.run(race())


def test_same_candidate_single_evaluation(tmp_path):
    async def race():
        problem = Packing()
        store = make(tmp_path, problem)
        await asyncio.gather(
            submit(store, store.claim(), {"boxes": 1, "label": "a"}),
            submit(store, store.claim(), {"label": "a", "boxes": 1}),
        )
        assert problem.evaluations == 1
        assert store.snapshot()["totals"] == {"trials": 1, "promotions": 1}

    asyncio.run(race())


def test_failed_revoked_and_invalid_submissions(tmp_path):
    async def verify():
        started, release = asyncio.Event(), asyncio.Event()

        class Slow(Packing):
            async def evaluate(self, candidate):
                started.set()
                await release.wait()
                return await super().evaluate(candidate)

        store = make(tmp_path, Slow())
        a = store.claim()
        with pytest.raises(ValueError):
            await submit(store, a, {"boxes": 1, "score": 999})
        with pytest.raises(ValueError):
            await submit(store, a, {"boxes": 1, "label": "x" * 524288})
        with pytest.raises(ValueError):
            await submit(store, {"id": "operator", "lease": None}, {"boxes": 1})
        assert not started.is_set()
        task = asyncio.create_task(submit(store, a, {"boxes": 1}))
        await asyncio.wait_for(started.wait(), 1)
        store.toggle(True)
        release.set()
        with pytest.raises(ValueError, match="expired"):
            await task
        assert store.snapshot()["totals"]["trials"] == 0

    asyncio.run(verify())


def test_error_and_timeout_leave_incumbent_intact(tmp_path):
    async def run():
        class Failed(Packing):
            async def evaluate(self, candidate):
                if candidate["boxes"] == 1:
                    raise RuntimeError("no result")
                await asyncio.sleep(10)

        store = make(tmp_path, Failed())
        store.config.limits.evaluation_timeout_seconds = 1
        a = store.claim()
        with pytest.raises(RuntimeError):
            await submit(store, a, {"boxes": 1})
        with pytest.raises(TimeoutError):
            await submit(store, a, {"boxes": 2})
        assert store.snapshot()["score"] == store.baseline
        assert store.snapshot()["trials"] == []

    asyncio.run(run())


@given(st.lists(st.integers(1, 7), min_size=1, max_size=10))
@settings(max_examples=15, deadline=None)
def test_strict_minimization(counts):
    class Numeric(Packing):
        def baseline(self):
            return Baseline({"boxes": 3}, 7.5)

        def evaluate(self, candidate):
            return candidate["boxes"] * 2.5

        def compare(self, challenger, incumbent):
            return challenger < incumbent

    async def run(root):
        store = make(root, Numeric())
        a = store.claim()
        for i, count in enumerate(counts):
            await submit(store, a, {"boxes": count, "label": str(i)})
        scores = [entry["score"] for entry in store.snapshot()["progression"]]
        assert scores == sorted(set(scores))
        assert scores[0] == min([3, *counts]) * 2.5

    with TemporaryDirectory() as folder:
        asyncio.run(run(Path(folder)))


@pytest.mark.parametrize(
    "bad", [True, None, {}, float("inf"), {"cost": float("nan")}, 2**63]
)
def test_bad_scores(bad):
    with pytest.raises(ValueError):
        checked_score(bad)


def test_comparison_must_be_strict(tmp_path):
    class Impossible(Packing):
        def compare(self, left, right):
            return left != right

    store = make(tmp_path, Impossible())
    with pytest.raises(ValueError, match="strict"):
        asyncio.run(submit(store, store.claim(), {"boxes": 1}))
    assert not store.snapshot()["trials"]


def test_problem_tool_scope_and_submission(tmp_path, monkeypatch):
    store = make(tmp_path)
    a, b, s = store.claim(), store.claim(), store.claim()

    async def native(*args, turn, **kwargs):
        assert "problem_estimate" in turn.tools
        with pytest.raises(ValidationError):
            await turn.call("problem_estimate", {"count": "1"})
        with pytest.raises(ValidationError):
            await turn.call("problem_estimate", {"count": 1, "actor": s["id"]})
        assert (await turn.call("problem_estimate", {"count": 1}))["result"] == {
            "cost": 2.5
        }
        stage = {"candidate_json": '{"boxes":1}', "hypothesis": "smaller"}
        await turn.call("submit_candidate", stage)
        with pytest.raises(ValueError):
            await turn.call("submit_candidate", stage)
        assert not store.snapshot()["trials"]
        return Quiet(kind="quiet")

    monkeypatch.setattr("agent_swarm.providers.invoke", native)

    async def run():
        supervisor = Turn(store, s, True)
        assert {"submit_candidate", "problem_estimate", "workspace_run"}.isdisjoint(
            supervisor.tools
        )
        with pytest.raises(ValueError):
            await supervisor.call("problem_estimate", {"count": 1})
        await Runtime(store).work(a)
        worker = Turn(store, b, False)
        for name, args in [("get_incumbent", {}), ("get_experiment", {"trial": 1})]:
            assert (await worker.call(name, args))["candidate"] == {"boxes": 1}
        store.toggle(True)
        with pytest.raises(ValueError, match="expired"):
            await worker.call("problem_estimate", {"count": 1})

    asyncio.run(run())


def test_tool_registration_rejects_bad_names(tmp_path):
    p = Packing()
    tool = p.tools()[0]
    p.tools = lambda: [tool, tool]
    with pytest.raises(ValueError):
        registered_tools(p)
    p.tools = lambda: [ProblemTool("x.bad", "test", CostArgs, lambda x: None)]
    with pytest.raises(ValueError):
        make(tmp_path, p)


def test_workspace_snapshot_and_source_fidelity(tmp_path):
    class Files(Packing):
        def baseline(self):
            return Baseline({"parameters": {}, "files": {"a.py": "default"}}, 7)

        def validate(self, value):
            if set(value) != {"parameters", "files"}:
                raise ValueError

        def evaluate(self, value):
            return len(value["files"]["a.py"])

        def compare(self, a, b):
            return a < b

    store = make(tmp_path, Files())
    a, b = store.claim(), store.claim()
    store.workspace(a["id"], a["lease"], json.dumps({"a.py": "  x\n", "other": "omit"}))
    action = SubmitFiles(
        kind="submit_files", parameters_json="{}", files=["a.py"], hypothesis="short"
    )
    with pytest.raises(ValueError):
        Turn(store, b, True).from_files(action)
    turn = Turn(store, a, True)
    with pytest.raises(ValueError):
        turn.from_files(action.model_copy(update={"files": ["../a.py"]}))
    candidate = turn.from_files(action)
    store.workspace(a["id"], a["lease"], "{}")
    asyncio.run(store.submit(a["id"], a["lease"], candidate))
    assert store.context(a["id"])["candidate"] == {
        "parameters": {},
        "files": {"a.py": "  x\n"},
    }


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_structured_provider_round_trip(tmp_path, monkeypatch, provider):
    config = Config.load(Path("examples/subscription.yaml"))
    model = next(m for m in config.models.values() if m.harness == provider)
    value = {"files": {"x": "  a\n"}, "options": [1, True, None]}
    data = {"kind": "submit", "hypothesis": "test", "candidate": value}
    if provider == "codex":
        data["candidate"] = json.dumps(value)
        response = {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": json.dumps({"action": data})},
        }
    else:
        response = {"type": "result", "result": json.dumps(data)}
    cli = tmp_path / provider
    cli.write_text(
        "#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' '" + json.dumps(response) + "'\n"
    )
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/bin:/usr/bin")
    assert asyncio.run(invoke(model, "test", 2)).candidate == value
    assert "SubmitFiles" in output_schema(False)["$defs"]
    assert "SubmitFiles" not in output_schema(True)["$defs"]


def test_core_has_only_general_runtime_dependencies():
    # A problem package belongs to the operator's environment and enters via discovery.
    domain_modules = {
        "inference_arena",
        "harbor",
        "vllm",
        "torch",
        "triton",
        "cuda",
        "cupy",
    }
    for path in Path("src/agent_swarm").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                modules = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module]
            else:
                continue
            assert domain_modules.isdisjoint(m.split(".")[0] for m in modules), path
    deps = tomllib.loads(Path("pyproject.toml").read_text())["project"]["dependencies"]
    names = {re.split(r"[ @<>=!~\[]", dep)[0].lower().replace("-", "_") for dep in deps}
    assert domain_modules.isdisjoint(names)
