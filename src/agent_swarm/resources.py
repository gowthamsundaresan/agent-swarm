"""Read host and inherited Linux service limits without shell commands."""

import asyncio
import os
import shutil
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from .config import Limits


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def capacity(
    proc: Path = Path("/proc"), root: Path = Path("/sys/fs/cgroup")
) -> dict[str, Any]:
    cpu = os.cpu_count() or 1
    effective = float(len(os.sched_getaffinity(0)) if sys.platform == "linux" else cpu)
    mem = {
        parts[0]: int(parts[1]) * 1024
        for line in read(proc / "meminfo").splitlines()
        if len(parts := line.split()) >= 2 and parts[1].isdigit()
    }
    total = mem.get("MemTotal:")
    available = mem.get("MemAvailable:")
    ram = total
    tasks = None
    for line in read(proc / "self/cgroup").splitlines():
        if not line.startswith("0::/"):
            continue
        path = (root / line[4:]).resolve()
        while path.is_relative_to(root.resolve()):
            quota = read(path / "cpu.max").split()
            if len(quota) == 2 and quota[0].isdigit() and int(quota[1]) > 0:
                effective = min(effective, int(quota[0]) / int(quota[1]))
            for name in ("memory", "pids"):
                limit, current = (
                    read(path / f"{name}.max"),
                    read(path / f"{name}.current"),
                )
                if not limit.isdigit():
                    continue
                maximum = int(limit)
                if name == "memory":
                    ram = min(maximum, ram) if ram is not None else maximum
                if current.isdigit():
                    left = max(0, maximum - int(current))
                    if name == "memory":
                        available = (
                            min(available, left) if available is not None else left
                        )
                    else:
                        tasks = min(tasks, left) if tasks is not None else left
            path = path.parent
    return dict(
        host_cpus=cpu,
        effective_cpus=effective,
        host_memory_bytes=total,
        effective_memory_bytes=ram,
        available_memory_bytes=available,
        remaining_processes=tasks,
    )


def telemetry(folder: Path) -> dict[str, Any]:
    return capacity() | dict(
        load_1m_5m_15m=list(os.getloadavg()),
        disk_free_bytes=shutil.disk_usage(folder).free,
    )


class EvaluationPool:
    """A smaller target drains naturally. Waiting jobs consume no evaluator slots."""

    def __init__(self, limits: Limits):
        self.limits = limits
        self.override: int | None = None
        self.active: set[int] = set()
        self.waiting: dict[int, None] = {}
        self.changed = asyncio.Event()

    def target(self) -> int:
        if self.override is not None:
            return self.override
        value = self.limits.evaluations
        if isinstance(value, int):
            return value
        if value is None:
            return (
                self.limits.agents
                if self.limits.parallel == "unlimited"
                else self.limits.parallel
            )
        info = capacity()
        n = int(info["effective_cpus"] / (self.limits.evaluation_cpus or 1))
        if (
            self.limits.evaluation_memory_mb
            and info["effective_memory_bytes"] is not None
        ):
            n = min(
                n,
                info["effective_memory_bytes"]
                // (self.limits.evaluation_memory_mb * 1024**2),
            )
        return max(1, min(n, self.limits.agents))

    def status(self) -> dict[str, Any]:
        return dict(
            active=len(self.active),
            queued=len(self.waiting),
            limit=self.target(),
            override=self.override,
        )

    def resize(self, value: int | None) -> None:
        self.override = value
        self.changed.set()

    @asynccontextmanager
    async def slot(self, lease: int) -> AsyncGenerator[None]:
        self.waiting[lease] = None
        try:
            while (
                next(iter(self.waiting)) != lease or len(self.active) >= self.target()
            ):
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=5)
                except TimeoutError:
                    pass
            del self.waiting[lease]
            self.active.add(lease)
            self.changed.set()
            yield
        finally:
            self.active.discard(lease)
            self.waiting.pop(lease, None)
            self.changed.set()
