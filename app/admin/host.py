import asyncio
import logging
import os
import shutil
import socket
from datetime import datetime, timedelta
from pathlib import Path

from app.admin.schemas import (
    DiskOut,
    DiskUsageOut,
    HostOut,
    MemoryOut,
    PathSizeOut,
    ServiceMemoryOut,
)
from app.config import settings
from app.documents import utcnow

logger = logging.getLogger(__name__)

SYSTEM_SLICE = Path("/sys/fs/cgroup/system.slice")
DU_MAX_AGE = timedelta(hours=1)
DU_TIMEOUT = 600

_sizes: dict[str, int | None] = {}
_measured_at: datetime | None = None
_measuring: asyncio.Task[None] | None = None


def host() -> HostOut:
    disk = shutil.disk_usage("/")
    uptime = _read("/proc/uptime").split()
    return HostOut(
        hostname=socket.gethostname(),
        cpus=os.cpu_count() or 1,
        load=list(os.getloadavg()),
        uptime_seconds=float(uptime[0]) if uptime else 0.0,
        disk=DiskOut(
            total_bytes=disk.total, used_bytes=disk.used, free_bytes=disk.free
        ),
        memory=_memory(),
        services=_services(),
    )


def _memory() -> MemoryOut:
    kb: dict[str, int] = {}
    for line in _read("/proc/meminfo").splitlines():
        key, _, value = line.partition(":")
        kb[key] = int(value.split()[0]) if value.split() else 0
    return MemoryOut(
        total_bytes=kb.get("MemTotal", 0) * 1024,
        available_bytes=kb.get("MemAvailable", 0) * 1024,
        swap_total_bytes=kb.get("SwapTotal", 0) * 1024,
        swap_free_bytes=kb.get("SwapFree", 0) * 1024,
    )


def _services() -> list[ServiceMemoryOut]:
    rows: dict[str, ServiceMemoryOut] = {}
    units = [*SYSTEM_SLICE.glob("*.service"), *SYSTEM_SLICE.glob("docker-*.scope")]
    for unit in units:
        name = unit.name.removesuffix(".service")
        if unit.suffix == ".scope":
            name = "engine containers"
        row = rows.setdefault(
            name, ServiceMemoryOut(name=name, memory_bytes=0, swap_bytes=0)
        )
        row.memory_bytes += _read_int(unit / "memory.current")
        row.swap_bytes += _read_int(unit / "memory.swap.current")
    return sorted(
        (r for r in rows.values() if r.memory_bytes + r.swap_bytes > 0),
        key=lambda r: r.memory_bytes + r.swap_bytes,
        reverse=True,
    )


def disk_usage() -> DiskUsageOut:
    """The last `du`, starting a fresh one when it is over an hour old."""
    if _measured_at is None or utcnow() - _measured_at > DU_MAX_AGE:
        measure()
    return DiskUsageOut(
        paths=[
            PathSizeOut(path=str(p), bytes=_sizes.get(str(p)))
            for p in settings.admin_disk_paths
            if os.path.exists(p)
        ],
        measured_at=_measured_at,
        measuring=_measuring is not None,
    )


def measure() -> None:
    global _measuring
    if _measuring is None:
        _measuring = asyncio.create_task(_measure())


async def _measure() -> None:
    global _measured_at, _measuring
    try:
        paths = [str(p) for p in settings.admin_disk_paths if os.path.exists(p)]
        _sizes.clear()
        _sizes.update(await _du(paths))
        _measured_at = utcnow()
    except Exception:
        logger.exception("measuring disk usage failed")
    finally:
        _measuring = None


async def _du(paths: list[str]) -> dict[str, int]:
    """One du for all paths, so a hard-linked file counts once, under the first
    path that reaches it. Niced: prod has one core and engines may be playing."""
    proc = await asyncio.create_subprocess_exec(
        "nice", "-n", "19", "du", "-xs", "--block-size=1", *paths,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), DU_TIMEOUT)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {}
    sizes: dict[str, int] = {}
    for line in out.decode().splitlines():
        size, _, path = line.partition("\t")
        if size.isdigit():
            sizes[path] = int(size)
    return sizes


def _read(path: str | Path) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def _read_int(path: Path) -> int:
    try:
        return int(_read(path).strip() or 0)
    except ValueError:
        return 0
