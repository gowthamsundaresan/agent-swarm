"""Remote half of 'swarm host'. Runs under the operator's unprivileged Linux user."""

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import chdir
from pathlib import Path
from typing import Literal, Self

from pydantic import Field

from .config import Config, Limits, Member, Model, Name, Strict, Team
from .host import parser
from .problem import Problem, checked_baseline, registered_tools, resolve
from .providers import check_subscription, environment
from .store import signature

HOME = Path.home()
BASE = HOME / ".local/share/agent-swarm"
CONFIG = HOME / ".config/agent-swarm"
BOOK = CONFIG / "accounts.json"
UNIT = HOME / ".config/systemd/user/agent-swarm.service"
SOCKET = Path(f"/run/user/{os.getuid()}/agent-swarm/control.sock")
INSTALLERS = {
    "codex": ("https://chatgpt.com/codex/install.sh", "sh"),
    "claude": ("https://claude.ai/install.sh", "bash"),
}


def save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    os.replace(f.name, path)


class Account(Strict):
    model: Model
    folder: str

    def export(self) -> str:
        m = self.model
        if not m.profile or m.auth != "subscription":
            raise ValueError("A named native subscription is required")
        folder = (HOME / self.folder).resolve()
        if not folder.is_relative_to(HOME) or folder == HOME or not folder.is_dir():
            raise ValueError(f"Invalid account directory for {m.profile}")
        if not re.fullmatch(r"[/a-zA-Z0-9._-]+", str(folder)):
            raise ValueError("Use simple directory names under your home directory")
        key = f"SWARM_{m.harness.upper()}_{m.profile.upper()}_DIR"
        os.environ[key] = str(folder)
        return f"{key}={folder}"

    def ready(self) -> bool:
        self.export()
        return check_subscription(self.model)


def key(model: Model) -> str:
    return f"{model.harness}_{model.profile}"


class Registry(Strict):
    accounts: dict[Name, Account] = Field(default_factory=dict)
    primary: Model | None = None

    @classmethod
    def load(cls) -> Self:
        return cls.model_validate_json(BOOK.read_bytes()) if BOOK.exists() else cls()

    def persist(self) -> None:
        save(BOOK, self.model_dump_json(indent=2).encode())

    def register(
        self,
        harness: Literal["claude", "codex"],
        profile: str,
        model_id: str | None,
        existing: str | None,
    ) -> None:
        model = Model(
            harness=harness,
            profile=profile,
            id=model_id
            or ("claude-opus-5-5" if harness == "claude" else "gpt-6.2-astra"),
        )
        label = key(model)
        old = self.accounts.get(label)
        if old and not model_id:
            model = old.model
        folder = (
            HOME / existing
            if existing
            else HOME / old.folder
            if old
            else BASE / "profiles" / harness / profile
        ).resolve()
        if not folder.is_relative_to(HOME) or folder == HOME:
            raise ValueError("Use a profile directory inside your remote home")
        if old and folder != (HOME / old.folder).resolve():
            raise ValueError("This label already points to another directory")
        if any(
            (HOME / a.folder).resolve() == folder and name != label
            for name, a in self.accounts.items()
        ):
            raise ValueError("Directory already registered")
        if not existing:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        account = Account(model=model, folder=str(folder.relative_to(HOME)))
        account.export()
        if not shutil.which(harness):
            url, shell = INSTALLERS[harness]
            with tempfile.TemporaryDirectory() as tmp:
                installer = Path(tmp) / "installer"
                subprocess.run(["curl", "-fsSL", url, "-o", str(installer)], check=True)
                subprocess.run([shell, str(installer)], check=True)
        if not existing and not account.ready():
            cmd = (
                ["claude", "auth", "login", "--claudeai"]
                if harness == "claude"
                else ["codex", "login", "--device-auth"]
            )
            subprocess.run(cmd, env=environment(model, folder), check=True, cwd=HOME)
        if not account.ready():
            raise ValueError(f"{label} is not signed in with a subscription")
        self.accounts[label] = account
        self.persist()
        print(f"Verified {label} ({model.id})")

    def designate(self, harness: str, profile: str, model_id: str | None) -> None:
        account = self.accounts.get(f"{harness}_{profile}")
        if not account or not account.ready():
            raise ValueError("Register and authenticate this profile first")
        self.primary = Model(
            harness=account.model.harness,
            profile=account.model.profile,
            id=model_id or account.model.id,
        )
        self.persist()
        print(
            f"Primary for future deployments: {key(self.primary)} ({self.primary.id})"
        )

    def plan(self, template: Config | None) -> Config:
        if not self.primary:
            raise ValueError("Set the primary orchestrator account first")
        if template is None:
            models = {name: a.model for name, a in self.accounts.items()}
            members: list[Member] = []
            ids: set[str] = set()
            roles = {
                "Planner": "Submit a longest-job-first allocation.",
                "Optimizer": "Submit a schedule that approaches the average load by swapping jobs.",
            }
            for alias, model in models.items():
                if model.id.casefold() not in ids:
                    members.append(Member(role=list(roles)[len(members)], model=alias))
                    ids.add(model.id.casefold())
                if len(members) == len(roles):
                    break
            template = Config(
                name="Scheduling pilot",
                limits=Limits(
                    teams=2, agents=4, parallel=2, turns=12, interval_seconds=30
                ),
                models=models,
                roles=roles,
                teams=[
                    Team(name="Atlas", focus="Minimize maximum load", members=members)
                ],
            )
        models = dict(template.models)
        alias = next((k for k, m in models.items() if m == self.primary), "primary")
        if alias in models and models[alias] != self.primary:
            raise ValueError("Rename the conflicting 'primary' model alias")
        models[alias] = self.primary
        for model in models.values():
            if (
                model.auth != "subscription"
                or not model.profile
                or key(model) not in self.accounts
            ):
                raise ValueError(
                    f"Register a named subscription for {key(model)} before deployment"
                )
        return Config.model_validate(
            template.model_dump() | {"models": models, "supervisor": alias}
        )


def service(*args: str) -> None:
    subprocess.run(["systemctl", "--user", *args], check=True)


def state() -> dict[str, object]:
    data = subprocess.check_output(
        [
            "curl",
            "--max-time",
            "3",
            "-fsS",
            "--unix-socket",
            str(SOCKET),
            "http://localhost/state",
        ],
        stderr=subprocess.DEVNULL,
    )
    doc = json.loads(data)
    return {k: doc[k] for k in ("run", "solved", "score", "totals", "config")}


def point(link: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory(dir=link.parent) as tmp:
        staged = Path(tmp) / "link"
        staged.symlink_to(target)
        staged.replace(link)


def deploy(
    book: Registry,
    config: Config,
    run: str,
    dry_run: bool,
    *,
    problem: Problem | None = None,
) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", run):
        raise ValueError(
            "Choose a run name with letters, digits, underscores or hyphens"
        )
    release = Path.cwd()
    project = release / "problem"
    env = [f"SWARM_RUN={run}"]
    if project.is_dir():
        os.environ["SWARM_PROJECT_ROOT"] = str(project)
        env.append(f"SWARM_PROJECT_ROOT={project}")
    with chdir(project if project.is_dir() else release):
        if problem is None:
            problem = resolve(config.problem)
        checked_baseline(problem)
        registered_tools(problem)
    for name in sorted({key(m) for m in config.models.values()}):
        a = book.accounts[name]
        if not a.ready():
            raise ValueError(f"Sign in to {name} before deployment")
        env.append(a.export())
    directory = BASE / "runs" / run
    database = directory / "state.sqlite"
    if database.exists():
        import sqlite3

        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
            prior = db.execute("SELECT signature FROM run").fetchone()
            if not prior or prior[0] != signature(config, problem, False):
                raise ValueError(
                    "Run already exists with different inputs. Choose another --run."
                )
    print(
        config.model_dump_json(indent=2)
        if dry_run
        else f"Deploying {run} with supervisor {config.supervisor}"
    )
    if dry_run:
        return
    link = BASE / "current"
    previous = link.resolve() if link.is_symlink() else None
    files = {
        CONFIG / "run.yaml": config.model_dump_json(indent=2).encode(),
        CONFIG / "run.env": ("\n".join(env) + "\n").encode(),
        UNIT: (release / "deployment/agent-swarm.service").read_bytes(),
    }
    if project.is_dir():
        files[UNIT] = files[UNIT].replace(
            b"WorkingDirectory=%h/.local/share/agent-swarm/current\n",
            b"WorkingDirectory=%h/.local/share/agent-swarm/current/problem\n",
        )
    backup = {path: path.read_bytes() if path.exists() else None for path in files}
    active = (
        subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "agent-swarm"]
        ).returncode
        == 0
    )
    if active:
        running = state()
        if (
            running["config"] == config.model_dump()
            and previous == release
            and backup[CONFIG / "run.env"] == files[CONFIG / "run.env"]
            and backup[UNIT] == files[UNIT]
        ):
            print("Already running.")
            return
    try:
        if active:
            service("stop", "agent-swarm")
        for path, data in files.items():
            save(path, data)
        point(link, release)
        service("daemon-reload")
        service("start", "agent-swarm")
        for _ in range(90):
            if SOCKET.is_socket():
                try:
                    current = state()
                    if current["config"] == config.model_dump():
                        service("enable", "agent-swarm")
                        print("Ready. Use the dashboard command for a private tunnel.")
                        return
                except subprocess.CalledProcessError:
                    pass
            time.sleep(0.5)
        raise RuntimeError("Readiness check failed")
    except (Exception, KeyboardInterrupt):
        service("stop", "agent-swarm")
        for path, prior_bytes in backup.items():
            if prior_bytes is None:
                path.unlink(missing_ok=True)
            else:
                save(path, prior_bytes)
        if previous:
            point(link, previous)
        else:
            link.unlink(missing_ok=True)
        service("daemon-reload")
        if active:
            service("start", "agent-swarm")
        raise


def admin(opt: argparse.Namespace) -> None:
    book = Registry.load()
    if opt.action == "login":
        book.register(opt.harness, opt.profile, opt.model, opt.existing)
    elif opt.action == "primary":
        book.designate(opt.harness, opt.profile, opt.model)
    elif opt.action == "accounts":
        for name, a in book.accounts.items():
            try:
                status = "ready" if a.ready() else "login required"
            except (OSError, ValueError, subprocess.SubprocessError):
                status = "unavailable"
            primary = (
                f" · primary ({book.primary.id})"
                if book.primary and key(book.primary) == name
                else ""
            )
            print(f"{name} · {a.model.id} · {status}{primary}")
        if not book.accounts:
            print("No registered accounts. Use login first.")
    elif opt.action == "deploy":
        template = (
            Config.model_validate_json(sys.stdin.buffer.read()) if opt.config else None
        )
        deploy(book, book.plan(template), opt.run, opt.dry_run)
    elif opt.action == "sandbox":
        import asyncio

        from .sandbox import IMAGE, execute

        subprocess.run(["docker", "pull", IMAGE], check=True)
        result = asyncio.run(
            execute("test ! -e /var/run/docker.sock && test $(id -u) = 65534", "{}")
        )
        if result.code:
            raise RuntimeError("Sandbox check failed")
        print("Offline container verified. Workers detect it on service start.")
    elif opt.action == "stop":
        service("disable", "--now", "agent-swarm")
    elif opt.action == "status":
        print(json.dumps(state(), indent=2))


if __name__ == "__main__":
    os.umask(0o077)
    args = parser().parse_args(["local", *sys.argv[1:]])
    try:
        with (CONFIG / "host.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            admin(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
