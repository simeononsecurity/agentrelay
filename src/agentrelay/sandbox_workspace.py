import os
import stat
from pathlib import Path

from .domain import RelayError
from .workspace import DeleteArgs, Snapshot, WriteArgs, in_scope, valid_path

MAX_WORKSPACE_BYTES = 8_000_000
RUNNER_METADATA = {
    ".opencode",
    ".mcp.json",
    ".config",
    ".agents",
    ".claude",
    "opencode.json",
    "opencode.jsonc",
    "opencode.config.json",
    "opencode.config.jsonc",
}


def runner_path(path: str) -> bool:
    return valid_path(path) and not any(
        part.casefold() in RUNNER_METADATA for part in path.split("/")
    )


def as_text(data: bytes) -> str:
    if b"\0" in data:
        raise ValueError("binary file")
    return data.decode("utf-8")


def materialize_tree(snapshot: Snapshot, directory: Path, contents: dict[str, bytes]) -> None:
    directory.mkdir(mode=0o700)
    for name, data in contents.items():
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        blob = snapshot.visible.get(name)
        target.chmod(0o700 if blob and blob.executable else 0o600)


async def export_snapshot(snapshot: Snapshot, directory: Path) -> dict[str, bytes]:
    total = 0
    files: dict[str, bytes] = {}
    seen: dict[str, str] = {}
    for name in sorted(snapshot.visible):
        if not runner_path(name):
            continue
        data = await snapshot.original(name)
        try:
            as_text(data)
        except ValueError:
            continue
        total += len(data)
        if total > MAX_WORKSPACE_BYTES:
            raise RelayError("OpenCode snapshot is too large; narrow the configured include paths")
        parts = name.split("/")
        for length in range(1, len(parts) + 1):
            path = "/".join(parts[:length])
            if seen.setdefault(path.casefold(), path) != path:
                raise RelayError("OpenCode snapshot contains case-conflicting paths")
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if snapshot.visible[name].executable:
            target.chmod(0o700)
        files[name] = data
    return files


def read_regular(path: Path, limit: int) -> bytes:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise RelayError("OpenCode created a non-regular or oversized file")
            data = stream.read(limit + 1)
    except OSError:
        raise RelayError("OpenCode created an unreadable or unsafe file") from None
    if len(data) > limit:
        raise RelayError("OpenCode created an oversized file")
    return data


async def collect_changes(
    snapshot: Snapshot,
    directory: Path,
    before: dict[str, bytes],
) -> dict[str, bytes]:
    after: dict[str, bytes] = {}
    total = 0
    entries = 0
    seen: set[str] = set()
    known_directories = {
        str(parent) for name in before for parent in Path(name).parents if parent != Path(".")
    }

    def scan_failure(_: OSError) -> None:
        raise RelayError("OpenCode created an unreadable workspace directory")

    for root, dirs, names in os.walk(directory, followlinks=False, onerror=scan_failure):
        for name in sorted(dirs + names):
            entries += 1
            if entries > snapshot.workspace.max_files * 5 + 64:
                raise RelayError("OpenCode exceeded the workspace entry limit")
            path = Path(root) / name
            relative = path.relative_to(directory).as_posix()
            if not runner_path(relative):
                raise RelayError("OpenCode wrote a path reserved for sandbox configuration")
            folded = relative.casefold()
            if folded in seen:
                raise RelayError("OpenCode created case-conflicting paths")
            seen.add(folded)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                if relative not in known_directories and not snapshot.writable:
                    raise RelayError("OpenCode inspection modified the snapshot")
                continue
            if not in_scope(relative, snapshot.workspace):
                raise RelayError("OpenCode wrote a file outside the configured workspace scope")
            data = read_regular(path, snapshot.workspace.max_file_bytes)
            total += len(data)
            if total > MAX_WORKSPACE_BYTES:
                raise RelayError("OpenCode output exceeded the workspace byte limit")
            after[relative] = data
    if len(after) > snapshot.workspace.max_files:
        raise RelayError("OpenCode exceeded the workspace file limit")
    if before == after:
        return after
    if not snapshot.writable:
        raise RelayError("OpenCode inspection modified the snapshot")
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if new is None:
            await snapshot.change(DeleteArgs(path=path))
        else:
            try:
                content = as_text(new)
            except ValueError:
                raise RelayError("OpenCode produced a non-text file") from None
            await snapshot.change(WriteArgs(path=path, content=content))
        if new is not None:
            # Remove metadata changes the patch does not carry.
            executable = path in snapshot.visible and snapshot.visible[path].executable
            (directory / path).chmod(0o700 if executable else 0o600)
    return after
