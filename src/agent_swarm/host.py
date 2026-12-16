"""SSH transport from an Agent Swarm checkout. No credentials enter the source bundle."""

import argparse
import io
import re
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

from .config import Config

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = r"""
set -eu
umask 077
export PATH="$HOME/.npm-global/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
for tool in systemctl loginctl tar curl git; do
    command -v "$tool" >/dev/null || { echo "Install $tool on the host first" >&2; exit 1; }
done
systemctl --user show-environment >/dev/null
if [ "$(loginctl show-user "$(id -un)" -p Linger --value)" != yes ]; then
    loginctl enable-linger "$(id -un)" </dev/null || {
        echo 'Enable lingering for this user with sudo loginctl enable-linger "$USER"' >&2
        exit 1
    }
fi
base="$HOME/.local/share/agent-swarm"
mkdir -p "$base/releases" "$base/runs" "$HOME/.config/agent-swarm"
chmod 700 "$base" "$HOME/.config/agent-swarm"
dst=$(mktemp -d "$base/releases/build-XXXXXXXX")
tar -xf - -C "$dst"
cd "$dst"
if ! command -v uv >/dev/null; then
    curl -fsSL https://astral.sh/uv/install.sh -o install-uv
    UV_NO_MODIFY_PATH=1 sh install-uv
fi
uv sync --frozen --no-dev --python 3.13 --quiet
.venv/bin/python -m agent_swarm.admin --help >/dev/null
ln -s "$dst" "$dst/staged"
mv -Tf "$dst/staged" "$base/staged"
echo "Staged $dst. Existing runs are unchanged."
"""
REMOTE = r"""set -eu
export PATH="$HOME/.npm-global/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
cd "$HOME/.local/share/agent-swarm/staged" || exit 1
exec .venv/bin/python -m agent_swarm.admin """


def bundle(root: Path) -> bytes:
    files = ["uv.lock", "pyproject.toml", "deployment/agent-swarm.service"]
    for pattern in (
        "*.py",
        "static/*.css",
        "static/*.js",
        "static/*.svg",
        "static/*.html",
    ):
        files.extend(
            str(p.relative_to(root)) for p in (root / "src/agent_swarm").glob(pattern)
        )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name in sorted(files):
            path = root / name
            if (
                not path.is_file()
                or path.is_symlink()
                or not path.resolve().is_relative_to(root.resolve())
            ):
                raise ValueError(
                    f"Missing or unsafe source file {name}. Run setup from a checkout."
                )
            archive.add(path, arcname=name, recursive=False)
    return buf.getvalue()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarm host", description="Manage a private Linux runner over SSH."
    )
    p.add_argument("target", help="SSH alias or user@hostname")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("setup", help="stage the checkout and install dependencies")
    for action in ("login", "primary"):
        c = sub.add_parser(
            action,
            help="register a subscription"
            if action == "login"
            else "choose the orchestrator for future deployments",
        )
        c.add_argument("harness", choices=["claude", "codex"])
        c.add_argument("profile", help="local label on the host, e.g. a or research")
        c.add_argument("--model", help="model ID for this assignment")
        if action == "login":
            c.add_argument(
                "--existing",
                metavar="DIR",
                help="adopt a signed-in directory relative to the remote home",
            )
    sub.add_parser(
        "accounts", help="verify registered subscriptions and show the primary"
    )
    deploy = sub.add_parser("deploy", help="start or resume an explicitly named run")
    deploy.add_argument("--run", required=True)
    deploy.add_argument(
        "--config", type=Path, help="local YAML, otherwise generate a scheduling pilot"
    )
    deploy.add_argument(
        "--dry-run",
        action="store_true",
        help="check accounts and display the resolved team without starting it",
    )
    sub.add_parser(
        "sandbox",
        help="install and verify the pinned offline execution image on a Docker host",
    )
    sub.add_parser("status", help="show the deployed run and its score")
    sub.add_parser("stop", help="stop the service and disable auto-start")
    tunnel = sub.add_parser("dashboard", help="open a private SSH tunnel until Ctrl+C")
    tunnel.add_argument("--port", type=int, default=8791)
    return p


def main(args: list[str]) -> None:
    p = parser()
    opt = p.parse_args(args)
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", opt.target):
        p.error("Use an SSH host alias or user@host")
    try:
        if opt.action == "setup":
            subprocess.run(
                ["ssh", "-T", opt.target, BOOTSTRAP], input=bundle(ROOT), check=True
            )
            return
        if opt.action == "dashboard":
            if not 1 <= opt.port <= 65535:
                p.error("Invalid port")
            uid = int(
                subprocess.check_output(
                    ["ssh", "-T", opt.target, "id -u"], text=True
                ).strip()
            )
            forward = f"127.0.0.1:{opt.port}:/run/user/{uid}/agent-swarm/control.sock"
            print(
                f"Dashboard at http://127.0.0.1:{opt.port} while SSH is connected",
                flush=True,
            )
            subprocess.run(
                [
                    "ssh",
                    "-NT",
                    "-S",
                    "none",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "-L",
                    forward,
                    opt.target,
                ],
                check=True,
            )
            return
        data = None
        if opt.action == "deploy" and opt.config:
            data = Config.load(opt.config).model_dump_json().encode()
        interactive = opt.action == "login" and not opt.existing
        command = REMOTE + shlex.join(args[1:])
        subprocess.run(
            ["ssh", "-t" if interactive else "-T", opt.target, command],
            input=data,
            check=True,
        )
    except KeyboardInterrupt:
        return
    except (ValueError, OSError) as exc:
        p.error(str(exc))
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
