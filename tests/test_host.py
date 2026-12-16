import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from agent_swarm import admin, host
from agent_swarm.admin import Registry
from agent_swarm.config import Config


@pytest.fixture
def runner(tmp_path, monkeypatch):
    for name, value in dict(
        HOME=tmp_path,
        BASE=tmp_path / "base",
        CONFIG=tmp_path / "config",
        BOOK=tmp_path / "config/accounts.json",
        UNIT=tmp_path / "unit",
        SOCKET=tmp_path / "socket",
    ).items():
        monkeypatch.setattr(admin, name, value)
    admin.CONFIG.mkdir()
    admin.BASE.mkdir()
    monkeypatch.setattr(admin, "check_subscription", lambda model: True)
    monkeypatch.setattr(admin.shutil, "which", lambda name: name)
    for var in ("SWARM_CODEX_A_DIR", "SWARM_CLAUDE_A_DIR"):
        monkeypatch.delenv(var, raising=False)
    return Registry()


def test_arbitrary_accounts_primary_and_custom_allowlist(runner):
    runner.register("claude", "a", "claude-sonnet-5-5", None)
    runner.register("codex", "a", "gpt-6.2-astra", None)
    for i in range(10):
        runner.register("claude", f"extra{i}", "sonnet", None)
    runner.designate("codex", "a", "gpt-6.3-astra")
    stored = Registry.load()
    assert len(stored.accounts) == 12
    assert admin.BOOK.stat().st_mode & 0o077 == 0
    assert len({a.folder for a in stored.accounts.values()}) == 12
    cfg = stored.plan(None)
    assert len(cfg.models) == 13 and len(cfg.teams[0].members) == 2
    assert cfg.models[cfg.supervisor].id == "gpt-6.3-astra"
    custom = Config.load(Path("deployment/mixed.yaml"))
    assert stored.plan(custom) == custom
    stored.designate("claude", "extra3", "opus")
    assert stored.plan(custom).models["primary"].profile == "extra3"
    assert cfg.models[cfg.supervisor].harness == "codex"


def test_invalid_profile_mapping_and_dry_run(runner):
    with pytest.raises(ValueError):
        runner.register("claude", "a", None, "../other")
    with pytest.raises(ValueError):
        runner.register("claude", "bad;name", None, None)
    runner.register("codex", "a", None, None)
    with pytest.raises(ValueError):
        runner.plan(None)
    runner.designate("codex", "a", None)
    with pytest.raises(ValueError):
        runner.plan(Config.load(Path("deployment/mixed.yaml")))
    cfg = runner.plan(None)
    with pytest.raises(ValueError):
        admin.deploy(runner, cfg, "../other", True)
    admin.deploy(runner, cfg, "preview", True)
    assert not admin.UNIT.exists() and not (admin.CONFIG / "run.env").exists()


@pytest.mark.parametrize(
    "harness,setting,argv",
    [
        ("claude", "CLAUDE_CONFIG_DIR", ["claude", "auth", "login", "--claudeai"]),
        ("codex", "CODEX_HOME", ["codex", "login", "--device-auth"]),
    ],
)
def test_native_login_keeps_secrets_out_of_registry(
    runner, monkeypatch, harness, setting, argv
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    monkeypatch.setattr(
        admin,
        "check_subscription",
        lambda model: (
            Path(os.environ[f"SWARM_{harness.upper()}_A_DIR"]) / "logged-in"
        ).exists(),
    )

    def fake(cmd, env, **kwargs):
        assert cmd == argv
        assert "OPENAI_API_KEY" not in env
        assert Path(env[setting]).is_relative_to(admin.BASE / "profiles")
        (Path(env[setting]) / "logged-in").write_text("test-secret")

    monkeypatch.setattr(admin.subprocess, "run", fake)
    runner.register(harness, "a", None, None)
    assert "test-secret" not in admin.BOOK.read_text()


def test_source_archive_excludes_private_files(tmp_path):
    for f in [
        "pyproject.toml",
        "uv.lock",
        "deployment/agent-swarm.service",
        "src/agent_swarm/cli.py",
        ".env",
        ".swarm/run.sqlite",
        "src/agent_swarm/auth.json",
        "deployment/profile.env",
    ]:
        path = tmp_path / f
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    with tarfile.open(fileobj=io.BytesIO(host.bundle(tmp_path))) as tar:
        assert set(tar.getnames()) == {
            "pyproject.toml",
            "uv.lock",
            "deployment/agent-swarm.service",
            "src/agent_swarm/cli.py",
        }
    (tmp_path / "src/agent_swarm/hack.py").symlink_to(tmp_path / ".env")
    with pytest.raises(ValueError):
        host.bundle(tmp_path)


def test_failed_rollout_restores_prior_service(runner, monkeypatch):
    runner.register("codex", "a", None, None)
    runner.designate("codex", "a", None)
    old = admin.BASE / "old"
    old.mkdir()
    (admin.BASE / "current").symlink_to(old)
    admin.UNIT.write_text("original")
    (admin.CONFIG / "run.yaml").write_text("previous")
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0)
    )
    monkeypatch.setattr(admin, "state", lambda: {"config": {}})
    commands = []

    def fake(*args):
        commands.append(args)
        if args[0] == "start" and admin.UNIT.read_text() != "original":
            raise RuntimeError("Simulated failure")

    monkeypatch.setattr(admin, "service", fake)
    with pytest.raises(RuntimeError, match="Simulated failure"):
        admin.deploy(runner, runner.plan(None), "test", False)
    assert admin.UNIT.read_text() == "original"
    assert (admin.BASE / "current").resolve() == old
    assert (admin.CONFIG / "run.yaml").read_text() == "previous"
    assert commands[-1] == ("start", "agent-swarm")


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_missing_cli_installs_only_selected_provider(runner, monkeypatch, harness):
    monkeypatch.setattr(admin.shutil, "which", lambda name: None)
    commands = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: commands.append(cmd))
    runner.register(harness, "a", None, None)
    url, shell = admin.INSTALLERS[harness]
    assert len(commands) == 2
    assert commands[0][:4] == ["curl", "-fsSL", url, "-o"]
    assert commands[1] == [shell, commands[0][-1]]


def test_problem_release_starts_in_uploaded_checkout(runner, monkeypatch):
    from agent_swarm import setup_remote

    runner.register("codex", "a", None, None)
    runner.designate("codex", "a", None)
    release = admin.BASE / "release"
    (release / "problem").mkdir(parents=True)
    (release / "deployment").mkdir()
    (release / "deployment/agent-swarm.service").write_bytes(
        Path("deployment/agent-swarm.service").read_bytes()
    )
    monkeypatch.chdir(release)
    monkeypatch.delenv("SWARM_PROJECT_ROOT", raising=False)
    cfg = runner.plan(None)
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3)
    )
    monkeypatch.setattr(admin, "state", lambda: {"config": cfg.model_dump()})
    monkeypatch.setattr(Path, "is_socket", lambda path: True)
    calls = []
    monkeypatch.setattr(admin, "service", lambda *args: calls.append(args))
    plan = dict(config=cfg.model_dump(), run="example", revision="def")
    preview = setup_remote.review(runner, plan, "save")
    assert not calls and not admin.UNIT.exists()
    setup_remote.review(runner, plan | dict(approved=preview["config"]), "launch")
    assert admin.BASE.joinpath("current").resolve() == release
    assert (
        "WorkingDirectory=%h/.local/share/agent-swarm/current/problem"
        in admin.UNIT.read_text()
    )
    assert (
        f"SWARM_PROJECT_ROOT={release}/problem"
        in (admin.CONFIG / "run.env").read_text()
    )
    assert ("start", "agent-swarm") in calls
