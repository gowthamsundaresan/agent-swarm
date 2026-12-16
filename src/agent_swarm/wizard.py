"""Guided setup from a checkout. Persistent state belongs to the selected host."""

import argparse
import hashlib
import io
import json
import re
import shlex
import subprocess
import tarfile
import tempfile
import tomllib
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import yaml

from . import host
from .config import Config, Model

type Row = dict[str, Any]
CLAUDE = ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"]
CODEX = ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol"]


def ask(label: str, default: str = "") -> str:
    while True:
        value = (
            input(label + (f" [{default}]" if default else "") + " › ").strip()
            or default
        )
        if value:
            return value


def choose(title: str, choices: list[str], default: int = 0) -> int:
    print(f"\n{title}")
    for i, option in enumerate(choices):
        print(f"  {i + 1}  {option}")
    while True:
        n = ask("Choice", str(default + 1))
        if n.isdecimal() and 1 <= int(n) <= len(choices):
            return int(n) - 1
        print(f"Choose 1 to {len(choices)}.")


def confirm(label: str) -> bool:
    return ask(label + " (y/N)", "n").casefold() in {"y", "yes"}


def remote(target: str, action: str, data: bytes = b"", release: str = "staged") -> Row:
    if not re.fullmatch(r"staged|ready|releases/build-[a-zA-Z0-9_-]+", release):
        raise ValueError("Invalid host release")
    command = host.REMOTE.replace("/staged", "/" + release).replace(
        "agent_swarm.admin", "agent_swarm.setup_remote"
    )
    out = subprocess.check_output(
        ["ssh", "-T", target, command + shlex.quote(action)], input=data
    )
    return dict(json.loads(out))


def connect(target: str) -> Row:
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", target):
        raise ValueError("Use an SSH host alias or user@hostname")
    print(f"\nAgent Swarm  /  {target}     Checking the server…", flush=True)
    data = host.bundle(host.ROOT)
    digest = hashlib.sha256(data).hexdigest()
    marker = subprocess.check_output(
        [
            "ssh",
            "-T",
            target,
            'cd "$HOME/.local/share/agent-swarm/staged" 2>/dev/null && test -x .venv/bin/python && cat .setup-version 2>/dev/null || true',
        ],
        text=True,
        stdin=subprocess.DEVNULL,
    ).strip()
    if marker != digest:
        print(
            "Checking systemd, Git, curl and tar. Preparing uv, Python and Agent Swarm…",
            flush=True,
        )
        subprocess.run(
            [
                "ssh",
                "-T",
                target,
                host.BOOTSTRAP + f"\necho {digest} > .setup-version\n",
            ],
            input=data,
            check=True,
        )
    state = remote(target, "inspect")
    cap = state["capacity"]
    print(f"✓ Connected    {cap['effective_cpus']:g} CPUs", end="")
    if cap["effective_memory_bytes"]:
        print(f"    {cap['effective_memory_bytes'] / 1024**3:.0f} GiB RAM", end="")
    print()
    for name in ("git", "uv", "claude", "codex"):
        print("  " + state["versions"].get(name, f"{name} · installs when selected"))
    if active := state["active"]:
        status = (
            "solved"
            if active["solved"]
            else "paused"
            if active["paused"]
            else "running"
        )
        print(f"  {active['name']} · {status} · dashboard online")
    return state


def select_model(account: Row, current: str = "") -> str:
    models = list(
        account.get("models") or (CODEX if account["harness"] == "codex" else CLAUDE)
    )
    if current and current not in models:
        models.append(current)
    i = choose(
        "Model",
        [*models, "Enter another model ID"],
        models.index(current) if current else 0,
    )
    return models[i] if i < len(models) else ask("Model ID")


def accounts(target: str, state: Row) -> Row:
    while True:
        print("\nAccounts")
        ready: list[str] = []
        options: list[tuple[str, str]] = []
        for name, a in state["accounts"].items():
            status = "Ready" if a["ready"] else "Login required"
            if "existing" in a:
                status = "Found on server"
                options.append(
                    (
                        f"Use existing {a['harness']} login · {a.get('email') or a['profile']}",
                        name,
                    )
                )
            elif a["ready"]:
                ready.append(name)
            else:
                options.append((f"Repair login · {name}", name))
            if name == state["primary"]:
                status += f" · Orchestrator ({state['primary_model']})"
            print(
                "  "
                + "   ".join(
                    str(s)
                    for s in (
                        a["harness"].title(),
                        a["profile"],
                        a.get("email"),
                        a.get("plan"),
                        status,
                    )
                    if s
                )
            )
        if not state["accounts"]:
            print("  No authenticated accounts found.")
        if ready:
            options.insert(
                0,
                (
                    "Continue with these accounts"
                    if state["primary"] in ready
                    else "Choose orchestrator",
                    "continue",
                ),
            )
            if state["primary"] in ready:
                options.append(("Change orchestrator or model", "primary"))
        options.extend(
            [("Sign in to Claude Code", "claude"), ("Sign in to Codex", "codex")]
        )
        if state["active"]:
            options.append(("Open dashboard", "dashboard"))
        options.append(("Exit", "exit"))
        choice = options[choose("Next step", [s for s, _ in options])][1]
        if choice == "exit":
            raise SystemExit(0)
        if choice == "dashboard":
            host.main([target, "dashboard"])
            raise SystemExit(0)
        if choice == "continue" and state["primary"] in ready:
            return state
        if choice in {"primary", "continue"}:
            name = (
                ready[choose("Orchestrator account", ready)]
                if len(ready) > 1
                else ready[0]
            )
            a = state["accounts"][name]
            model = select_model(
                a, state["primary_model"] if name == state["primary"] else ""
            )
            command = ["primary", a["harness"], a["profile"], "--model", model]
        elif choice in {"claude", "codex"}:
            default = "a"
            i = 2
            while f"{choice}_{default}" in state["accounts"]:
                default = f"account{i}"
                i += 1
            label = ask("New profile label", default)
            if f"{choice}_{label}" in state["accounts"] or not re.fullmatch(
                "[a-z][a-z0-9_]{0,30}", label
            ):
                print("Choose a new lowercase profile label, e.g. research.")
                continue
            print(
                "Follow the provider's sign-in instructions. Credentials stay on the server."
            )
            command = ["login", choice, label]
        else:
            a = state["accounts"][choice]
            command = ["login", a["harness"], a["profile"]]
            if "existing" in a:
                command.extend(["--existing", a["existing"]])
        try:
            host.main([target, *command])
        except SystemExit as exc:
            if not exc.code:
                raise
            print(
                "That step did not finish. You can try again or choose another account."
            )
        state = remote(target, "inspect")


def checkout(source: str) -> tuple[str, bytes]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(source).expanduser()
        if source.startswith("https://"):
            url = urlsplit(source)
            if url.username or url.password or url.query or url.fragment:
                raise ValueError(
                    "Use a repository URL without credentials or query parameters"
                )
            path = Path(tmp) / "repo"
            subprocess.run(
                ["git", "clone", "--quiet", "--depth=1", "--", source, str(path)],
                check=True,
            )
        if not path.is_dir() or not (path / ".git").exists():
            raise ValueError(
                "Choose the root of a local Git checkout or an HTTPS repository URL"
            )

        def git(*args: str) -> bytes:
            return subprocess.check_output(["git", "-C", str(path), *args])

        revision = git("rev-parse", "HEAD").decode().strip()
        if git("status", "--porcelain"):
            print("Local changes detected. Only the selected commit will be sent.")
        return revision, git("archive", "--format=tar.gz", revision)


def project(data: bytes, selection: str | None, primary: Row) -> Config:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for entry in tar:
            path = Path(entry.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not (entry.isfile() or entry.isdir())
            ):
                raise ValueError(f"Unsupported checkout entry {entry.name}")
            if (
                any(
                    k in {".git", ".ssh", ".codex", ".claude", ".swarm", ".venv"}
                    for k in path.parts
                )
                or path.name
                in {"auth.json", "credentials.json", "id_rsa", "id_ed25519"}
                or path.suffix in {".pem", ".key"}
                or (path.name.startswith(".env") and path.name != ".env.example")
            ):
                raise ValueError(
                    f"Refusing to send {entry.name}. Exclude it using export-ignore."
                )
            if entry.isfile() and (
                entry.name == "pyproject.toml" or path.suffix in {".yaml", ".yml"}
            ):
                f = tar.extractfile(entry)
                assert f is not None
                files[entry.name] = f.read()
    meta = tomllib.loads(files.get("pyproject.toml", b"").decode())
    package = meta.get("project", {})
    plugins = list(package.get("entry-points", {}).get("agent_swarm.problems", {}))
    if not plugins or "scheduling" in plugins:
        raise ValueError(
            'Register a scored evaluator in pyproject.toml under [project.entry-points."agent_swarm.problems"]. See docs/guide.md.'
        )
    hints = meta.get("tool", {}).get("agent-swarm", {})
    preferred = hints.get("config", "swarm.yaml")
    configs = sorted(
        n
        for n in files
        if n in {"swarm.yaml", "swarm.yml", preferred}
        or n.startswith("configs/")
        and n.endswith((".yaml", ".yml"))
    )
    if preferred in configs:
        configs.remove(preferred)
        configs.insert(0, preferred)
    if selection is None and configs:
        i = choose("Problem configuration", [*configs, "Generate a starter team"])
        selection = configs[i] if i < len(configs) else None
    raw: Row
    if selection:
        if selection not in files:
            raise ValueError(f"{selection} is missing from this commit")
        parsed = yaml.safe_load(files[selection])
        if not isinstance(parsed, dict):
            raise ValueError("Expected a YAML configuration object")
        raw = cast(Row, parsed)
    else:
        raw = {}
        print("No configuration selected. Using a starter team with a 12-turn budget.")
    name = raw.get("problem")
    if name is None:
        name = plugins[choose("Evaluator", plugins)] if len(plugins) > 1 else plugins[0]
    if name not in plugins:
        raise ValueError(f"Configuration refers to an unregistered evaluator: {name}")
    if not raw.get("name"):
        raw["name"] = package.get("name") or name
        print(f"Tip · add a run name to customize the dashboard. Using {raw['name']}.")
    raw["problem"] = name
    if command := hints.get("prepare"):
        print("Repository preparation command", json.dumps(command))
    if "teams" not in raw and not any(
        k in raw for k in ("models", "roles", "supervisor")
    ):
        raw.setdefault("limits", dict(teams=2, agents=4, turns=12))
        raw.update(
            models={
                "worker": {
                    "harness": primary["harness"],
                    "id": primary["model"],
                    "profile": primary["profile"],
                }
            },
            roles={"Optimizer": "Find and submit a verified improvement."},
            teams=[
                dict(
                    name="Atlas",
                    focus="Improve the current best score.",
                    members=[dict(role="Optimizer", model="worker")],
                )
            ],
        )
    return Config.model_validate(raw)


class MissingAccount(ValueError):
    pass


def bind(config: Config, state: Row) -> Config:
    accounts = {
        k: a for k, a in state["accounts"].items() if a["ready"] and "existing" not in a
    }
    models: dict[str, Model] = {}
    for alias, model in config.models.items():
        if model.auth != "subscription":
            raise ValueError(
                "Server setup uses subscription profiles. Use swarm run for API access."
            )
        matches = [
            a
            for a in accounts.values()
            if a["harness"] == model.harness
            and (not model.profile or model.profile == a["profile"])
        ]
        if not matches:
            raise MissingAccount(
                f"Sign in to {model.harness} {model.profile or ''} or choose another configuration."
            )
        a = (
            matches[
                choose(
                    f"Account for {alias} ({model.id})",
                    [
                        f"{x['profile']} · {x.get('email') or x['harness']}"
                        for x in matches
                    ],
                )
            ]
            if len(matches) > 1
            else matches[0]
        )
        models[alias] = model.model_copy(update={"profile": a["profile"]})
    return Config.model_validate(
        config.model_dump() | {"models": {k: m.model_dump() for k, m in models.items()}}
    )


def run(
    target: str, source: str | None, selection: str | None, run_name: str | None
) -> None:
    state = accounts(target, connect(target))
    saved = state.get("saved")
    if not source and selection:
        source = ask("Local Git checkout or HTTPS repository URL")
    if not source:
        choices = ["Choose a problem repository", "Exit"]
        if saved:
            choices.insert(
                0,
                f"Reuse {saved['config']['name']} · {saved['revision'][:10]} · {saved['run']}",
            )
        i = choose("Problem", choices)
        if i == len(choices) - 1:
            return
        if not saved or i != 0:
            source = ask("Local Git checkout or HTTPS repository URL")
    if source:
        revision, data = checkout(source)
        print(f"\nCommit {revision[:10]} · {len(data) / 1048576:.2f} MiB")
        template = project(data, selection, state["accounts"][state["primary"]])
        while True:
            try:
                config = bind(template, state)
                break
            except MissingAccount as error:
                print(error)
                if not confirm("Return to account setup?"):
                    return
                state = accounts(target, state)
        run_name = run_name or ask("Run name", config.problem)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", run_name):
            raise ValueError(
                "Use letters, digits, hyphens or underscores for the run name."
            )
        print(
            f"{config.name} · {len(config.teams)} teams · {config.limits.turns} turns"
        )
        print(
            "Setup uploads the committed files and runs the package installer and any preparation command as the server user."
        )
        if not confirm("Trust this repository and prepare it on the server?"):
            return
        print("Installing the evaluator and checking the baseline…", flush=True)
        release = "releases/" + remote(target, "install", data)["release"]
        plan = dict(revision=revision, config=config.model_dump(), run=run_name)
    else:
        assert saved
        plan = dict(saved)
        if run_name:
            plan["run"] = run_name
        release = "ready"
    payload = json.dumps(plan).encode()
    report = remote(target, "save", payload, release)
    resolved = Config.model_validate(report["config"])
    print(f"\n✓ Saved on {target}   /   {plan['run']}   /   {resolved.name}")
    print("  Tasks       " + ", ".join(report["tasks"]))
    print(
        f"  Teams       {len(resolved.teams)} starting · {resolved.limits.teams} maximum"
    )
    print(
        f"  Turns       {resolved.limits.turns} · {resolved.limits.parallel} concurrent"
    )
    for alias, m in resolved.models.items():
        tag = " · Orchestrator" if alias == resolved.supervisor else ""
        print(f"  {alias:<12}{m.id} · {m.harness}/{m.profile}{tag}")
    if report["missing"]:
        print(
            "Tip · add presentation() for a dashboard title, description and score label. Using defaults for "
            + ", ".join(report["missing"])
            + "."
        )
    if state["active"]:
        print(
            "Starting replaces the current service. Its saved results remain on this server."
        )
    if (
        choose(
            "Next step",
            [
                "Save without starting",
                "Start or resume this run using subscription accounts",
            ],
        )
        == 1
    ):
        remote(
            target,
            "launch",
            json.dumps(plan | {"approved": report["config"]}).encode(),
            release,
        )
        print(f"Open the dashboard with  uv run swarm host {target} dashboard")
    else:
        print(f"Service unchanged. Return with  uv run swarm setup {target}")


def main(args: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="swarm setup",
        description="Connect a Linux server, sign in and prepare a trusted problem repository.",
    )
    parser.add_argument("target", nargs="?", help="SSH alias or user@hostname")
    parser.add_argument("--repo", help="local Git checkout or HTTPS clone URL")
    parser.add_argument("--config", help="YAML path relative to the selected commit")
    parser.add_argument("--run", help="name for new or resumed state")
    opt = parser.parse_args(args)
    try:
        run(
            opt.target or ask("SSH alias or user@hostname"),
            opt.repo,
            opt.config,
            opt.run,
        )
    except (KeyboardInterrupt, EOFError):
        print("\nSetup closed.")
        raise SystemExit(130) from None
    except subprocess.CalledProcessError as e:
        parser.exit(
            e.returncode,
            "Setup could not finish that step. Check the message above and rerun setup.\n",
        )
    except (OSError, ValueError, tarfile.TarError, yaml.YAMLError) as e:
        parser.exit(1, f"Setup stopped. {e}\n")
