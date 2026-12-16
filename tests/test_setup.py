"""Guided setup uses synthetic accounts and a local checkout. No network or logins."""

import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from agent_swarm import admin, setup_remote, wizard
from agent_swarm.config import Config, Model

PROFILE = dict(harness="claude", profile="a", model="claude-opus-5-5", ready=True)
META = b'[project]\nname="Example"\n[project.entry-points."agent_swarm.problems"]\nroute="example:Route"\n'


def archive(**files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, value in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(value)
            tar.addfile(entry, io.BytesIO(value))
    return buf.getvalue()


def answers(monkeypatch, *items):
    sequence = iter(items)
    monkeypatch.setattr("builtins.input", lambda _: next(sequence))


def test_checkout_sends_only_commit_and_ignores_local_credentials(tmp_path):
    def git(*args):
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init")
    (tmp_path / "pyproject.toml").write_bytes(META)
    git("add", "pyproject.toml")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "fixture",
    )
    (tmp_path / ".env").write_text("private")
    (tmp_path / "pyproject.toml").write_bytes(b"not valid")
    revision, data = wizard.checkout(str(tmp_path))
    assert len(revision) >= 40
    cfg = wizard.project(data, None, PROFILE)
    assert cfg.name == "Example" and cfg.problem == "route"
    assert cfg.limits.turns == 12
    assert cfg.models["worker"].harness == "claude"


@pytest.mark.parametrize(
    "filename",
    [".env", "sub/.env.local", "auth.json", "secret.pem", ".codex/notes", "../file"],
)
def test_sensitive_or_unsafe_committed_files_stop_transfer(filename):
    with pytest.raises(ValueError):
        wizard.project(
            archive(**{"pyproject.toml": META, filename: b"private"}), None, PROFILE
        )


def test_wrong_evaluator_is_never_replaced_with_demo():
    with pytest.raises(ValueError, match="scored evaluator"):
        wizard.project(archive(), None, PROFILE)
    data = archive(**{"pyproject.toml": META, "swarm.yaml": b"problem: other"})
    with pytest.raises(ValueError, match="unregistered"):
        wizard.project(data, "swarm.yaml", PROFILE)


def test_new_account_then_primary_then_continue(monkeypatch):
    empty = dict(accounts={}, primary=None, active=None)
    login = empty | dict(accounts={"claude_a": PROFILE})
    ready = login | dict(primary="claude_a", primary_model="claude-fable-5-2")
    states = iter([login, ready])
    calls = []
    monkeypatch.setattr(wizard.host, "main", calls.append)
    monkeypatch.setattr(wizard, "remote", lambda *a: next(states))
    answers(monkeypatch, "", "", "", "2", "")
    assert wizard.accounts("vm", empty) == ready
    assert calls == [
        ["vm", "login", "claude", "a"],
        ["vm", "primary", "claude", "a", "--model", "claude-fable-5-2"],
    ]


def test_standard_login_needs_explicit_adoption(monkeypatch):
    detected = dict(
        accounts={"claude_a": PROFILE | dict(existing=".claude")},
        primary=None,
        active=None,
    )
    registered = dict(
        accounts={"claude_a": PROFILE},
        primary="claude_a",
        primary_model=PROFILE["model"],
        active=None,
    )
    calls = []
    monkeypatch.setattr(wizard.host, "main", calls.append)
    monkeypatch.setattr(wizard, "remote", lambda *a: registered)
    answers(monkeypatch, "1", "")
    assert wizard.accounts("vm", detected) == registered
    assert calls == [["vm", "login", "claude", "a", "--existing", ".claude"]]


def test_returning_setup_reuses_saved_release_and_never_starts_by_default(monkeypatch):
    cfg = Config.load(Path("deployment/mixed.yaml")).model_dump()
    plan = dict(config=cfg, revision="abc", run="test")
    state = dict(
        accounts={"claude_a": PROFILE},
        primary="claude_a",
        primary_model=PROFILE["model"],
        active=None,
        saved=plan,
    )
    monkeypatch.setattr(wizard, "connect", lambda _: state)
    calls = []

    def invoke(target, action, data, release):
        calls.append((target, action, json.loads(data), release))
        return dict(tasks=["one"], missing=["one"], config=cfg)

    monkeypatch.setattr(wizard, "remote", invoke)
    answers(monkeypatch, "", "", "")
    wizard.run("vm", None, None, None)
    assert calls == [("vm", "save", plan, "ready")]


def test_multiple_profiles_bind_explicitly(monkeypatch):
    cfg = wizard.project(archive(**{"pyproject.toml": META}), None, PROFILE)
    cfg.models["worker"].profile = None
    state = dict(
        accounts={"claude_a": PROFILE, "claude_b": PROFILE | dict(profile="b")}
    )
    answers(monkeypatch, "2")
    assert wizard.bind(cfg, state).models["worker"].profile == "b"
    with pytest.raises(wizard.MissingAccount):
        wizard.bind(cfg, {"accounts": {}})


def test_model_change_requires_new_preview(tmp_path, monkeypatch):
    cfg = Config.load(Path("deployment/mixed.yaml"))
    book = admin.Registry(
        primary=cfg.models["lead"],
        accounts={
            admin.key(m): admin.Account(model=m, folder="test")
            for m in cfg.models.values()
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(admin, "BASE", tmp_path)
    monkeypatch.setattr(admin.Account, "ready", lambda a: True)
    monkeypatch.setattr(admin.Account, "export", lambda a: "test")
    plan = dict(config=cfg.model_dump(), run="test", revision="abc")
    result = setup_remote.review(book, plan, "save")
    assert result["missing"] == ["scheduling"]
    assert (tmp_path / "ready/plan.json").is_file()
    book.primary = Model(harness="codex", profile="a", id="new-model")
    with pytest.raises(ValueError, match="changed"):
        setup_remote.review(book, plan | dict(approved=result["config"]), "launch")


def test_account_details_exclude_auth_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "HOME", tmp_path)
    (tmp_path / ".claude").mkdir()
    monkeypatch.setattr(admin, "check_subscription", lambda m: True)
    monkeypatch.setattr(admin, "state", lambda: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(
        setup_remote.subprocess,
        "check_output",
        lambda cmd, **kw: (
            json.dumps(
                dict(
                    email="dev@example.com",
                    subscriptionType="max",
                    oauth_token="MUST-NOT-LEAK",
                )
            )
            if "auth" in cmd
            else "installed"
        ),
    )
    monkeypatch.delenv("SWARM_CLAUDE_DEFAULT_DIR", raising=False)
    report = setup_remote.inspect_host(admin.Registry())
    assert report["accounts"]["claude_default"]["email"] == "dev@example.com"
    assert "MUST-NOT-LEAK" not in json.dumps(report)
