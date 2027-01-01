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


def load_signals(settings, names, probe=gpu_admission):
    # Unknown is not evidence of a cold start. Hints never grant dispatch.
    signals = {}
    for name in names:
        cfg = settings.endpoints[name].gpu_admission
        if cfg:
            state = probe(cfg)
            hint, delay = capacity_hint(cfg) if state == "unleased" else ("unknown", 0)
            signals[name] = (state, delay if state == hint == "unleased" else 0)
    return signals


def resources(endpoint, placement):
    """Unknown and legacy placements conservatively reserve the entire pool."""
    if placement == "isolated" and endpoint.isolated_backend:
        return endpoint.isolated_backend.resources
    return endpoint.gpu_resources


def reserved(conn, settings):
    held = set()
    if not any(ep.gpu_resources for ep in settings.endpoints.values()):
        return held
    for name, placement in conn.execute(
        """SELECT endpoint, json_extract(routing, '$.gpu_placement')
           FROM jobs WHERE status='running' AND endpoint IS NOT NULL"""
    ):
        if name in settings.endpoints:
            held.update(resources(settings.endpoints[name], placement))
    return held


def can_isolate(request, workspace):
    """Backend aliases apply only to unpinned built-in standalone text."""
    a = request.assignment
    return bool(
        workspace
        and request.mode == "complete"
        and request.runner == "builtin"
        and not request.endpoint
        and not request.model
        and not request.evaluation
        and not request.grant_id
        and not (
            a
            and (
                a.mcp
                or a.image_base64
                or a.pdf_base64
                or a.values
                or a.texts
                or a.public_query
                or a.parent_job_id
            )
        )
    )


def placement(cfg, held, reports, *, allow_isolated):
    """Use one verified replica or reserve every backend reachable via the proxy."""
    if not cfg.gpu_resources:
        return None
    conflict = not held.isdisjoint(cfg.gpu_resources)
    target = cfg.isolated_backend
    lease = gpu_admission(cfg.gpu_admission) if cfg.gpu_admission else None
    if (
        target
        and allow_isolated
        and (conflict or not target.only_on_conflict)
        and held.isdisjoint(target.resources)
        and (not target.broker or reports.get(target.broker) == "ready")
        and lease in (None, "resident", "unleased")
    ):
        return "isolated"
    if conflict or cfg.replica_only:
        return "blocked"
    # A busy lease prevents fixed GPU dispatch. A pool may still have a ready peer.
    if lease == "busy" and not any(
        state == "ready" and target and target.broker and alias != target.broker
        for alias, state in reports.items()
    ):
        return "blocked"
    return "shared"


def placements(settings, held, states, request):
    workspace = settings.workspaces.get(request.workspace)
    eligible = can_isolate(request, workspace)
    return {
        name: placement(
            cfg,
            held,
            states.get(name, {}),
            allow_isolated=eligible and name in workspace.local_recovery,
        )
        for name, cfg in settings.endpoints.items()
        if cfg.gpu_resources
    }
