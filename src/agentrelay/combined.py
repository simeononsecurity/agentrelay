import asyncio
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path

from .config import Sandbox
from .domain import CheckResult, Patch, ProtectedCheckResult, RelayError
from .sandbox import Docker, verify_workspace_patch
from .sandbox_workspace import (
    MAX_WORKSPACE_BYTES,
    as_text,
    export_snapshot,
    materialize_tree,
    read_regular,
    runner_path,
)
from .workspace import MAX_CHANGED_FILES, MAX_PATCH_BYTES, DeleteArgs, Snapshot, WriteArgs, git

MAX_SOURCES = 12

PatchChanges = dict[str, bytes | None]


@dataclass(frozen=True)
class CombinedResult:
    patch: str | None = None
    checks: list[CheckResult] = field(default_factory=list)
    protected_checks: list[ProtectedCheckResult] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


def parse_patch_paths(stats: bytes, snapshot: Snapshot, before: dict[str, bytes]) -> set[str]:
    paths: set[str] = set()
    try:
        for record in stats.rstrip(b"\0").split(b"\0"):
            added, deleted, encoded = record.split(b"\t", 2)
            name = encoded.decode("ascii")
            if not added.isdigit() or not deleted.isdigit() or not runner_path(name):
                raise ValueError
            if name in paths or (name in snapshot.occupied and name not in before):
                raise ValueError
            snapshot.check_write_path(name)
            paths.add(name)
    except ValueError:
        raise RelayError("proposal references a binary, unsupported, or excluded path") from None
    if len(paths) > MAX_CHANGED_FILES:
        raise RelayError("source proposal exceeds the changed-file limit")
    return paths


def validate_patch_headers(text: str) -> bytes:
    data = text.encode("utf-8")
    if len(data) > MAX_PATCH_BYTES or not data.startswith(b"diff --git ") or b"\0" in data:
        raise RelayError("source proposal is not a bounded AgentRelay Git patch")
    for line in data.split(b"\n"):
        if line.startswith((b"old mode ", b"new mode ", b"rename ", b"copy ")):
            raise RelayError(
                "combined verification rejects patch renames, copies, and mode changes"
            )
        if line.startswith(b"new file mode ") and line != b"new file mode 100644":
            raise RelayError("combined verification requires regular non-executable new files")
        if line.startswith(b"deleted file mode ") and line not in {
            b"deleted file mode 100644",
            b"deleted file mode 100755",
        }:
            raise RelayError("combined verification requires a regular deleted file")
    return data


async def replay_patch(
    snapshot: Snapshot,
    before: dict[str, bytes],
    proposal: Patch,
    directory: Path,
    git_dir: Path,
) -> PatchChanges:
    with tempfile.TemporaryDirectory(prefix="proposal-", dir=directory) as scratch:
        root = Path(scratch)
        artifact = root / "input.patch"
        artifact.write_bytes(validate_patch_headers(proposal.patch))
        tree = root / "tree"
        tree.mkdir(mode=0o700)
        command = (f"--git-dir={git_dir}", f"--work-tree={tree}", "apply", "-p2")
        stats = await git(str(tree), *command, "--numstat", "-z", "--", str(artifact), limit=12_000)
        paths = parse_patch_paths(stats, snapshot, before)
        tree.rmdir()
        materialize_tree(snapshot, tree, {name: before[name] for name in paths if name in before})
        await git(str(tree), *command, "--whitespace=nowarn", "--", str(artifact), limit=8_192)
        return replayed_changes(tree, snapshot, before, paths)


def replayed_changes(
    tree: Path,
    snapshot: Snapshot,
    before: dict[str, bytes],
    paths: set[str],
) -> PatchChanges:
    staged: PatchChanges = dict.fromkeys(paths)
    for folder, dirs, names in os.walk(tree, followlinks=False):
        for name in dirs + names:
            target = Path(folder, name)
            relative = target.relative_to(tree).as_posix()
            mode = target.lstat().st_mode
            if stat.S_ISDIR(mode):
                continue
            if relative not in paths or not stat.S_ISREG(mode):
                raise RelayError("source proposal produced an unexpected or unsafe path")
            old = snapshot.visible.get(relative)
            if bool(mode & stat.S_IXUSR) != bool(old and old.executable):
                raise RelayError("source proposal changed a file's executable mode")
            data = read_regular(target, snapshot.workspace.max_file_bytes)
            try:
                as_text(data)
            except ValueError:
                raise RelayError("source proposal produced unsupported text") from None
            staged[relative] = data
    return {path: data for path, data in staged.items() if data != before.get(path)}


async def merge_lines(
    directory: Path,
    git_dir: Path,
    base: bytes,
    current: bytes,
    proposal: bytes,
    file_limit: int,
) -> bytes | None:
    for name, data in (("current", current), ("original", base), ("proposed", proposal)):
        (directory / name).write_bytes(data)
    executable = shutil.which("git")
    if executable is None:
        raise RelayError("Git must be installed for combined patch verification")
    process = await asyncio.create_subprocess_exec(
        executable,
        f"--git-dir={git_dir}",
        "merge-file",
        "--",
        "current",
        "original",
        "proposed",
        cwd=directory,
        env={
            "PATH": os.defpath,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(20):
            status = await process.wait()
    except TimeoutError:
        raise RelayError("Git merge-file timed out") from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if status == 0:
        return read_regular(directory / "current", file_limit)
    if 1 <= status <= 127:
        return None
    raise RelayError("Git merge-file could not compare the source proposals")


def file_conflicts(paths: set[str]) -> set[str]:
    # Compare every prefix so case aliases and file/directory splits are caught before export.
    prefixes: dict[str, tuple[str, bool, str]] = {}
    conflicts: set[str] = set()
    for path in sorted(paths):
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            is_file = depth == len(parts)
            previous = prefixes.setdefault(prefix.casefold(), (prefix, is_file, path))
            if previous[:2] != (prefix, is_file):
                conflicts.update((previous[2], path))
    return conflicts


async def merge_sources(
    snapshot: Snapshot,
    before: dict[str, bytes],
    patches: list[Patch],
    directory: Path,
    git_dir: Path,
) -> tuple[PatchChanges, set[str]]:
    combined: PatchChanges = {}
    conflicts: set[str] = set()
    merge_dir = directory / "merge"
    merge_dir.mkdir(mode=0o700)
    for proposal in patches:
        changes = await replay_patch(snapshot, before, proposal, directory, git_dir)
        for path, revised in changes.items():
            if path in conflicts:
                continue
            base = before.get(path)
            current = combined.get(path, base)
            if current == base or current == revised:
                combined[path] = revised
            elif base is None or current is None or revised is None:
                # Divergent additions and delete/modify pairs require human resolution.
                conflicts.add(path)
            else:
                merged = await merge_lines(
                    merge_dir,
                    git_dir,
                    base,
                    current,
                    revised,
                    snapshot.workspace.max_file_bytes,
                )
                if merged is None:
                    conflicts.add(path)
                else:
                    combined[path] = merged
    return combined, conflicts


async def combine(
    snapshot: Snapshot,
    patches: list[Patch],
    sandbox: Sandbox,
    state_dir: Path,
) -> CombinedResult:
    if not 2 <= len(patches) <= MAX_SOURCES or len({patch.id for patch in patches}) != len(patches):
        raise RelayError("combined verification needs 2 to 12 distinct proposal patches")
    if len({patch.commit for patch in patches}) != 1:
        raise RelayError("source proposals must use the same pinned commit")
    if not snapshot.writable or snapshot.changes or not snapshot.workspace.protected_checks:
        raise RelayError("combined verification needs a writable snapshot with protected checks")
    with tempfile.TemporaryDirectory(prefix="combine-", dir=state_dir) as scratch:
        directory = Path(scratch)
        base_export = directory / "original"
        base_export.mkdir(mode=0o700)
        before = await export_snapshot(snapshot, base_export)
        git_dir = directory / "replay.git"
        await git(str(directory), "init", "--bare", "--template=", "--", str(git_dir), limit=8192)
        changes, conflicts = await merge_sources(snapshot, before, patches, directory, git_dir)
        after = before.copy()
        for name, data in changes.items():
            if data is None:
                after.pop(name, None)
            else:
                after[name] = data
        conflicts.update(file_conflicts(set(after)))
        if conflicts:
            return CombinedResult(conflicts=sorted(conflicts))
        if (
            len(after) > snapshot.workspace.max_files
            or sum(map(len, after.values())) > MAX_WORKSPACE_BYTES
        ):
            raise RelayError("combined verification exceeds the workspace size limit")
        for name, data in sorted(changes.items()):
            args = (
                DeleteArgs(path=name)
                if data is None
                else WriteArgs(path=name, content=as_text(data))
            )
            await snapshot.change(args)
        patch = await snapshot.patch()
        if patch is None:
            return CombinedResult()
        entry = directory / "entry.py"
        entry.write_bytes(files("agentrelay").joinpath("sandbox_entry.py").read_bytes())
        docker = await Docker.open(sandbox)
        checks, protected = await verify_workspace_patch(
            docker,
            entry,
            snapshot,
            directory,
            before,
            after,
        )
        return CombinedResult(patch=patch, checks=checks, protected_checks=protected)
