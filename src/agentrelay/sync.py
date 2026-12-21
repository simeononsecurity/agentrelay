"""Publish filtered local Git commits into a dedicated, inspection-only object store."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from .domain import RelayError
from .workspace import Snapshot, current_commit, git


def publish(dest, previous, source, files):
    # No checkout, filters, hooks, copied repository metadata or parent from the source.
    stamp = int(time.time())
    stream = bytearray(
        (
            "commit refs/heads/snapshot\n"
            f"committer Snapshot <snapshot@example.invalid> {stamp} +0000\n"
            f"data {len(source) + 7}\nsource {source}\n"
        ).encode()
    )
    if previous:
        stream.extend(f"from {previous}\n".encode())
    stream.extend(b"deleteall\n")
    for path, mode, data in files:
        stream.extend(f"M {mode} inline {path}\ndata {len(data)}\n".encode())
        stream.extend(data)
        stream.extend(b"\n")
    stream.extend(b"\ndone\n")
    try:
        subprocess.run(
            [
                "git",
                "-C",
                str(dest),
                "-c",
                "core.hooksPath=/dev/null",
                "fast-import",
                "--quiet",
                "--done",
            ],
            input=stream,
            timeout=60,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        )
    except subprocess.SubprocessError:
        raise RelayError("snapshot import failed") from None


async def refresh(workspace, source: Path, branch: str):
    if (
        not workspace
        or workspace.writable
        or workspace.text_only
        or workspace.temporary
        or workspace.opencode
    ):
        raise RelayError("choose a permanent read-only built-in repository workspace")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,160}", branch):
        raise RelayError("invalid branch name")
    source = source.resolve(strict=True)
    dest = Path(workspace.path).resolve()
    if source == dest or source in dest.parents or dest in source.parents:
        raise RelayError("snapshot and source must be separate")
    src = workspace.model_copy(update={"path": str(source)})
    await git(str(source), "check-ref-format", "refs/heads/" + branch, limit=256)
    sha = (
        (
            await git(
                str(source), "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}", limit=128
            )
        )
        .decode()
        .strip()
    )
    snapshot = await Snapshot.open(src, sha, False)
    if not snapshot.visible or sum(b.size for b in snapshot.visible.values()) > 32_000_000:
        raise RelayError("empty or oversized snapshot")
    policy = json.dumps(
        [str(source), branch, workspace.include, workspace.exclude, workspace.max_file_bytes]
    )
    identity = hashlib.sha256(policy.encode()).hexdigest()
    marker = dest / ".git" / "agentrelay-source"
    if not dest.exists():
        dest.mkdir(mode=0o700)
        await git(
            str(dest), "init", "--quiet", "--template=", "--initial-branch=snapshot", limit=512
        )
        marker.write_text(identity)
    if (
        dest.stat().st_uid != os.getuid()
        or dest.stat().st_mode & 0o077
        or not marker.is_file()
        or marker.read_text() != identity
    ):
        raise RelayError("use a new private destination for this source, branch and scope")
    with marker.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prev = None
        if await git(str(dest), "for-each-ref", "refs/heads/snapshot", limit=512):
            prev = await current_commit(workspace)
            subject = (
                (await git(str(dest), "log", "-1", "--format=%s", prev, limit=160)).decode().strip()
            )
            if not re.fullmatch("source [0-9a-f]{40,64}", subject):
                raise RelayError("snapshot provenance mismatch")
            old = subject.split()[1]
            if old == sha:
                return {"source": sha, "snapshot": prev, "updated": False}
            await git(str(source), "merge-base", "--is-ancestor", old, sha, limit=128)
        files = []
        for path, blob in sorted(snapshot.visible.items()):
            if any(
                part.lower().startswith(".env")
                or part.lower().endswith((".key", ".pem", ".p12"))
                or part.lower() in {"agentrelay.toml", "id_rsa", "id_ed25519", ".npmrc", ".netrc"}
                for part in path.split("/")
            ):
                raise RelayError("exclude sensitive filenames before synchronizing")
            data = await snapshot.text_bytes(path)
            if re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----", data):
                raise RelayError("private key material detected")
            files.append((path, "100755" if blob.executable else "100644", data))
        await asyncio.to_thread(publish, dest, prev, sha, files)
        return {"source": sha, "snapshot": await current_commit(workspace), "updated": True}


async def follow(settings, args):
    if args.interval and not 15 <= args.interval <= 86400:
        raise RelayError("choose 0 or a polling interval of 15 to 86400 seconds")
    while True:
        result = await refresh(settings.workspaces.get(args.workspace), args.source, args.branch)
        if result["updated"] or not args.interval:
            print(json.dumps(result), flush=True)
        if not args.interval:
            return
        await asyncio.sleep(args.interval)
