"""Read local GPU leases without acquiring, modifying or disclosing them."""

import json
import os
import stat
import time
from pathlib import Path

from .config import GpuAdmission
from .domain import Admission


def start_ticks(pid: int) -> int | None:
    try:
        # The command name in field 2 may itself contain spaces or parentheses.
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
        return int(fields[19])
    except FileNotFoundError:
        return None


def capacity_hint(config: GpuAdmission | None) -> tuple[str, int]:
    """Local advisory data only. It never grants access or overrides another lease."""
    if not config or not config.capacity_file:
        return "unknown", 0
    try:
        fd = os.open(config.capacity_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o022
                or not 0 <= time.time() - info.st_mtime <= 15
            ):
                return "unknown", 0
            raw = stream.read(1025)
            if len(raw) > 1024:
                return "unknown", 0
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("runtime_id") == config.runtime_id:
                state, delay = data.get("state"), data.get("startup_s")
                if (
                    state in ("busy", "unleased", "resident")
                    and type(delay) is int
                    and 0 <= delay <= 300
                ):
                    return state, delay
    except (OSError, ValueError, RecursionError):
        pass
    return "unknown", 0


def gpu_admission(config: GpuAdmission | None) -> Admission:
    if config is None or not Path("/proc/self/stat").is_file():
        return "unknown"
    hint, _ = capacity_hint(config)
    if hint == "busy":
        return "busy"
    folder = Path(config.directory)
    owned = 0
    try:
        if not folder.is_dir() or not os.access(folder, os.X_OK):
            return "unknown"
        for gpu in config.gpu_ids:
            path = folder / f"gpu-{gpu}.json"
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                    return "unknown"
                item = json.loads(stream.read(4097))
            if (
                not isinstance(item, dict)
                or item.get("gpu_id") != gpu
                or type(item.get("owner_pid")) is not int
                or item["owner_pid"] <= 0
                or type(item.get("owner_start_ticks")) is not int
                or not isinstance(item.get("runtime_id"), str)
            ):
                return "unknown"
            if start_ticks(item["owner_pid"]) != item["owner_start_ticks"]:
                continue
            if item["runtime_id"] != config.runtime_id:
                return "busy"
            owned += 1
    except (OSError, ValueError, IndexError, RecursionError, OverflowError):
        return "unknown"
    if hint == "unleased" and owned:
        return "unleased"
    return "resident" if owned == len(config.gpu_ids) else "unknown" if owned else "unleased"
