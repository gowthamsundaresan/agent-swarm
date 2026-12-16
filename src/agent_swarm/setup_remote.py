"""Private SSH operations for the setup assistant. No native credentials cross SSH."""

import asyncio
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from contextlib import chdir, redirect_stdout
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from . import admin, host
from .config import Config, Model
from .problem import registered_tools, resolve
from .providers import environment
from .resources import capacity
from .suite import Suite

type Row = dict[str, Any]


async def codex_details(env: dict[str, str], folder: Path) -> Row:
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        "--listen",
        "stdio://",
        env=env,
        cwd=folder,
        stdin=-1,
        stdout=-1,
        stderr=subprocess.DEVNULL,
        limit=2**20,
    )

    async def request(number: int, method: str, params: Row) -> Row:
        assert proc.stdin and proc.stdout
        proc.stdin.write(
            json.dumps(dict(id=number, method=method, params=params)).encode() + b"\n"
        )
        while line := await proc.stdout.readline():
            reply = json.loads(line)
            if reply.get("id") == number:
                return dict(reply.get("result") or {})
        return {}

    try:
        async with asyncio.timeout(8):
            await request(
                1, "initialize", {"clientInfo": {"name": "agent_swarm", "version": "1"}}
            )
            assert proc.stdin
            proc.stdin.write(b'{"method":"initialized"}\n')
            account: Row = (
                await request(2, "account/read", {"refreshToken": False})
            ).get("account") or {}
            models = (await request(3, "model/list", {"limit": 100})).get("data", [])
            return dict(
                email=account.get("email"),
                plan=account.get("planType"),
                models=[m["id"] for m in models if not m.get("hidden")],
            )
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


def identity(account: admin.Account) -> Row:
    model = account.model
    info: Row = dict(
        harness=model.harness, profile=model.profile, model=model.id, ready=False
    )
    try:
        if not account.ready():
            return info
        info["ready"] = True
        with tempfile.TemporaryDirectory() as tmp:
            env = environment(model, Path(tmp))
            if model.harness == "codex":
                info.update(asyncio.run(codex_details(env, Path(tmp))))
            else:
                status = json.loads(
                    subprocess.check_output(
                        ["claude", "auth", "status", "--json"],
                        cwd=tmp,
                        env=env,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                )
                info.update(
                    email=status.get("email"), plan=status.get("subscriptionType")
                )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return info


def inspect_host(book: admin.Registry) -> Row:
    versions: dict[str, str] = {}
    for cmd in ("git", "uv", "claude", "codex"):
        try:
            versions[cmd] = (
                subprocess.check_output(
                    [cmd, "--version"], text=True, timeout=10, stderr=subprocess.DEVNULL
                )
                .strip()
                .splitlines()[0]
            )
        except (OSError, subprocess.SubprocessError, IndexError):
            continue
    accounts = {label: identity(a) for label, a in book.accounts.items()}
    known = {(admin.HOME / a.folder).resolve() for a in book.accounts.values()}
    for harness in ("claude", "codex"):
        home = admin.HOME / f".{harness}"
        if home.is_dir() and home.resolve() not in known and harness in versions:
            profile = "default"
            while f"{harness}_{profile}" in accounts:
                profile = "d" + profile
            account = admin.Account(
                model=Model(harness=harness, id="default", profile=profile),
                folder=home.name,
            )
            info = identity(account)
            if info["ready"]:
                accounts[admin.key(account.model)] = info | {"existing": home.name}
    active = None
    try:
        state: Row = admin.state()
        active = dict(
            name=state["config"]["name"],
            solved=state["solved"],
            paused=state["run"]["paused"],
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    saved = admin.BASE / "ready" / "plan.json"
    return dict(
        versions=versions,
        accounts=accounts,
        primary=admin.key(book.primary) if book.primary else None,
        primary_model=book.primary.id if book.primary else None,
        capacity=capacity(),
        active=active,
        saved=json.loads(saved.read_text()) if saved.is_file() else None,
    )


def install() -> Path:
    """Build in a fresh release. The active service and previous plan stay intact."""

    release = Path(tempfile.mkdtemp(prefix="build-", dir=admin.BASE / "releases"))
    try:
        with tarfile.open(fileobj=io.BytesIO(host.bundle(host.ROOT))) as source:
            source.extractall(release, filter="data")
        project = release / "problem"
        project.mkdir()
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
            for member in archive:
                if not (member.isdir() or member.isfile()):
                    raise ValueError(f"Unsupported checkout entry {member.name}")
                archive.extract(member, project, filter="data")
        with chdir(release):
            subprocess.run(
                ["uv", "sync", "--frozen", "--no-dev", "--python", "3.13", "--quiet"],
                check=True,
                stdout=sys.stderr,
            )
            subprocess.run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    ".venv/bin/python",
                    "--quiet",
                    "-e",
                    "./problem",
                ],
                check=True,
                stdout=sys.stderr,
            )
        meta = tomllib.loads((project / "pyproject.toml").read_text())
        prepare = meta.get("tool", {}).get("agent-swarm", {}).get("prepare")
        if prepare:
            prepare = TypeAdapter(list[str]).validate_python(prepare, strict=True)
            subprocess.run(
                prepare,
                cwd=project,
                stdin=subprocess.DEVNULL,
                stdout=sys.stderr,
                check=True,
                env=os.environ
                | {
                    "PATH": str(release / ".venv/bin") + os.pathsep + os.environ["PATH"]
                },
            )
        return release
    except BaseException:
        shutil.rmtree(release)
        raise


def review(book: admin.Registry, plan: Row, action: str) -> Row:
    config = book.plan(Config.model_validate(plan["config"]))
    if action == "launch" and plan.pop("approved", None) != config.model_dump():
        raise ValueError(
            "Account or model settings changed. Review the saved plan again."
        )
    project = Path.cwd() / "problem"
    if project.is_dir():
        os.environ["SWARM_PROJECT_ROOT"] = str(project)
    with chdir(project if project.is_dir() else Path.cwd()):
        problem = resolve(config.problem)
        problems = (
            problem.problems
            if isinstance(problem, Suite)
            else {config.problem: problem}
        )
        missing: list[str] = []
        for name, child in problems.items():
            registered_tools(child)
            if child.presentation() is None:
                missing.append(name)
    with redirect_stdout(sys.stderr if action == "launch" else io.StringIO()):
        admin.deploy(book, config, plan["run"], action != "launch", problem=problem)
    if action == "save":
        admin.save(Path("plan.json"), json.dumps(plan).encode())
        admin.point(admin.BASE / "ready", Path.cwd())
    return dict(missing=missing, tasks=list(problems), config=config.model_dump())


def main(action: str) -> None:
    os.umask(0o077)
    with (admin.CONFIG / "host.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        book = admin.Registry.load()
        if action == "inspect":
            result = inspect_host(book)
        elif action == "install":
            result = {"release": install().name}
        elif action in {"save", "launch"}:
            plan = json.load(sys.stdin)
            if action == "launch" and {
                k: v for k, v in plan.items() if k != "approved"
            } != json.loads(Path("plan.json").read_text()):
                raise ValueError("Saved plan changed. Review it again.")
            result = review(book, plan, action)
        else:
            raise ValueError("Unknown setup step")
        print(json.dumps(result))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
        tarfile.TarError,
        ImportError,
    ) as exc:
        sys.exit(f"Setup stopped. {exc}")
