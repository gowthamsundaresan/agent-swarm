import asyncio
import json
from pathlib import Path

import pytest

from agent_swarm.config import Config, Model, Post
from agent_swarm.problem import Scheduling
from agent_swarm.providers import environment, extract, invoke
from agent_swarm.runtime import Runtime
from agent_swarm.store import Store


def test_subscription_does_not_inherit_keys(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv("CODEX_API_KEY", "fake")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    for harness in ("claude", "codex"):
        env = environment(Model(harness=harness, id="test"), tmp_path)
        assert not any(key.endswith("API_KEY") for key in env)
    assert (
        environment(Model(harness="claude", auth="api", id="test"), tmp_path)[
            "ANTHROPIC_API_KEY"
        ]
        == "fake"
    )


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_adapter_pipeline(tmp_path, monkeypatch, provider):
    reply = json.dumps({"kind": "post", "target": "global", "text": "ok"})
    data = (
        {"type": "result", "result": reply}
        if provider == "claude"
        else {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": json.dumps({"action": json.loads(reply)}),
            },
        }
    )
    binary = tmp_path / provider
    binary.write_text("#!/bin/sh\ncat >/dev/null\necho '" + json.dumps(data) + "'\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/bin:/usr/bin")
    assert asyncio.run(invoke(Model(harness=provider, id="test"), "prompt", 2)) == Post(
        text="ok"
    )
    assert (
        extract(
            {"type": "item.completed", "item": {"type": "reasoning", "text": "hidden"}},
            provider,
        )
        is None
    )


def test_supervisor_cannot_bypass_tool_with_final_action(monkeypatch, tmp_path):
    config = Config.load(Path("examples/subscription.yaml"))
    db = Store(tmp_path / "db", config, Scheduling(), False)
    for _ in range(2):
        a = db.claim()
        db.finish(a["id"], a["lease"])
    supervisor = db.claim()
    assert supervisor["id"] == "supervisor"
    binary = tmp_path / "codex"
    team = config.teams[0].model_copy(update={"name": "Second"})
    answer = json.dumps({"action": {"kind": "create", "team": team.model_dump()}})
    result = json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}}
    )
    binary.write_text("#!/bin/sh\ncat >/dev/null\necho '" + result + "'\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/bin:/usr/bin")
    asyncio.run(Runtime(db).work(supervisor))
    assert len(db.snapshot()["teams"]) == 1
    assert (
        next(a for a in db.snapshot()["agents"] if a["id"] == "supervisor")["failures"]
        == 1
    )


@pytest.mark.parametrize(
    "harness,setting", [("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME")]
)
def test_named_profile_must_be_explicit(monkeypatch, tmp_path, harness, setting):
    model = Model(harness=harness, id="test", profile="c")
    key = f"SWARM_{harness.upper()}_C_DIR"
    monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match=key):
        environment(model, tmp_path)
    monkeypatch.setenv(key, str(tmp_path))
    result = environment(model, tmp_path)
    assert result[setting] == str(tmp_path)
    assert key not in result
    with pytest.raises(ValueError):
        Model(harness=harness, id="test", profile="a", auth="api")


def test_codex_schemas_limit_actions_by_role():
    from agent_swarm.providers import output_schema

    for supervisor in (True, False):
        schema = output_schema(supervisor)
        allowed = set(schema["$defs"])
        assert {"Create", "Manage", "Spawn"}.isdisjoint(allowed)
        assert ("Submit" in allowed) != supervisor
        for spec in schema["$defs"].values():
            assert set(spec["properties"]) == set(spec["required"])
            assert spec["additionalProperties"] is False
