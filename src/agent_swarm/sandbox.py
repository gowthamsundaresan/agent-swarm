"""One disposable, offline Linux container per command. Only bounded JSON crosses the boundary."""

import asyncio
import json
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

IMAGE = "python@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
MAX_FILES = 256 * 1024
# No bind mounts. Persist only simple, top-level UTF-8 files. Docker resource limits
# and the controller's size checks apply even if the script changes the response.
ENTRY = r"""
import json,sys,subprocess,pathlib
job=json.load(sys.stdin)
for name,data in job["files"].items():
    pathlib.Path(name).write_text(data)
with open("/tmp/console","wb") as out:
    result=subprocess.run(["/bin/sh","-c",job["command"]],stdout=out,stderr=out,stdin=subprocess.DEVNULL,timeout=18)
files={}
for f in pathlib.Path(".").iterdir():
    if f.is_file() and not f.is_symlink() and f.stat().st_size<=262144:
        try: files[f.name]=f.read_text()
        except UnicodeError: pass
with open("/tmp/console","rb") as out:
    print(json.dumps(dict(files=files,code=result.returncode,output=out.read(8192).decode(errors="replace"))))
"""


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    files: dict[str, str] = Field(max_length=64)
    code: int
    output: str = Field(max_length=8192)

    def packed(self) -> str:
        data = json.dumps(self.files, ensure_ascii=False)
        if len(data.encode()) > MAX_FILES or any(
            not name
            or "/" in name
            or name in (".", "..")
            or "\0" in name
            or len(name.encode()) > 255
            for name in self.files
        ):
            raise ValueError("Invalid or oversized workspace")
        return data


def command(name: str) -> list[str]:
    return [
        "docker",
        "run",
        "--name",
        name,
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--cpus=1",
        "--memory=256m",
        "--memory-swap=256m",
        "--pids-limit=48",
        "--ulimit",
        "nofile=128:128",
        "--log-driver=none",
        "--tmpfs",
        "/work:rw,nosuid,nodev,size=32m,mode=1777",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777",
        "--workdir=/work",
        "-i",
        IMAGE,
        "python",
        "-I",
        "-c",
        ENTRY,
    ]


async def execute(script: str, files: str) -> Result:
    name = "agent-swarm-" + uuid.uuid4().hex
    job: dict[str, Any] = {"command": script, "files": json.loads(files)}
    proc = await asyncio.create_subprocess_exec(
        *command(name),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=2**21,
    )
    try:
        async with asyncio.timeout(25):
            assert proc.stdout and proc.stdin
            proc.stdin.write(json.dumps(job).encode())
            await proc.stdin.drain()
            proc.stdin.close()
            line = await proc.stdout.readline()
            if await proc.wait() or not line:
                raise ValueError("Container failed or exceeded its time limit")
            return Result.model_validate_json(line)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
            cleanup = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await cleanup.wait()


def available() -> bool:
    import os
    import subprocess

    if os.environ.get("SWARM_SANDBOX") != "docker":
        return False
    try:
        return (
            subprocess.run(
                ["docker", "image", "inspect", IMAGE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
