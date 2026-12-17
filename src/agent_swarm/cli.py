import argparse
import fcntl
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import uvicorn

from . import host, notes
from .config import Config
from .problem import checked_baseline, registered_tools, resolve
from .providers import check_subscription, environment
from .store import Store
from .web import create_app


def main() -> None:
    if sys.argv[1:2] == ["export-notes"]:
        export = argparse.ArgumentParser(prog="swarm export-notes")
        export.add_argument("--state", required=True, type=Path)
        export.add_argument("--output", required=True, type=Path)
        args = export.parse_args(sys.argv[2:])
        try:
            count = notes.export(args.state, args.output)
        except (OSError, sqlite3.Error) as exc:
            export.error(str(exc))
        print(f"Exported {count} notes to {args.output}")
        return
    if sys.argv[1:2] == ["setup"]:
        from .wizard import main as setup

        setup(sys.argv[2:])
        return
    if sys.argv[1:2] == ["host"]:
        host.main(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(
        epilog="For guided server setup, run swarm setup. For individual steps, run swarm host --help. Export Markdown with swarm export-notes --help.",
        prog="swarm",
        description="Run one bounded swarm on this machine.",
    )
    parser.add_argument("mode", choices=("check", "demo", "run"))
    parser.add_argument("config", type=Path)
    parser.add_argument("--state", type=Path)
    address = parser.add_mutually_exclusive_group()
    address.add_argument("--port", type=int, default=8790)
    address.add_argument(
        "--socket", type=Path, help="Unix socket in an operator-only directory"
    )
    args = parser.parse_args()
    config = Config.load(args.config)
    problem = resolve(config.problem)
    if args.mode == "demo" and config.problem != "scheduling":
        parser.error("Demo mode requires the scheduling fixture")
    if args.mode == "check":
        checked_baseline(problem)
        registered_tools(problem)
        print(
            f"Valid: {len(config.teams)} teams, {sum(len(t.members) for t in config.teams)} workers"
        )
        return
    if args.mode == "run":
        checked: set[tuple[str, str | None]] = set()
        for model in config.models.values():
            profile = (model.harness, model.profile)
            if model.auth == "subscription" and profile not in checked:
                if not check_subscription(model):
                    parser.error(
                        f"Sign in to {model.harness} profile {model.profile or 'default'} with its native subscription login first"
                    )
                checked.add(profile)
            elif model.auth == "api":
                with tempfile.TemporaryDirectory() as folder:
                    environment(model, Path(folder))
    os.umask(0o077)
    root = args.state or Path(".swarm") / args.mode / args.config.stem
    root.mkdir(exist_ok=True, parents=True)
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("This run is already open")
        store = Store(root / "state.sqlite", config, problem, args.mode == "demo")
        if args.socket:
            parent = args.socket.parent.stat()
            if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
                parser.error(
                    "Use a private socket directory owned by the operator (mode 0700)"
                )
            if args.socket.exists() and not args.socket.is_socket():
                parser.error("Socket path already in use by a non-socket file")
            uvicorn.run(create_app(store), uds=str(args.socket), access_log=False)
            return
        uvicorn.run(
            create_app(store), host="127.0.0.1", port=args.port, access_log=False
        )
