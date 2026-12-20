import asyncio
import fnmatch
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .config import StrictModel, Workspace
from .domain import RelayError

MAX_TREE_BYTES = 8_000_000
MAX_PATCH_BYTES = 256_000
MAX_CHANGED_FILES = 32
PATH_PATTERN = re.compile(r"[A-Za-z0-9._/-]{1,240}", re.ASCII)


async def git(
    root: str,
    *args: str,
    limit: int,
    exit_codes: tuple[int, ...] = (0,),
) -> bytes:
    executable = shutil.which("git")
    if executable is None:
        raise RelayError("Git must be installed for workspace jobs")
    git_env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    process = await asyncio.create_subprocess_exec(
        executable,
        "--no-pager",
        "-C",
        root,
        *args,
        env=git_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    output = bytearray()
    assert process.stdout is not None
    try:
        async with asyncio.timeout(20):
            while chunk := await process.stdout.read(65536):
                if len(output) + len(chunk) > limit:
                    raise RelayError("Git output exceeded the workspace or patch limit")
                output.extend(chunk)
            if await process.wait() not in exit_codes:
                raise RelayError("Git operation failed; check the workspace and pinned commit")
    except TimeoutError:
        raise RelayError("Git operation timed out") from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            # Drain stdout so subprocess transport closure also completes after oversized output.
            await process.stdout.read()
            await process.wait()
    return bytes(output)


async def ensure_root(workspace: Workspace) -> None:
    if workspace.text_only or workspace.path is None:
        raise RelayError("text-only workspace has no repository")
    top = await git(workspace.path, "rev-parse", "--show-toplevel", limit=8192)
    if os.fsdecode(top.rstrip(b"\n")) != workspace.path:
        raise RelayError("workspace path must name the Git repository root")


async def current_commit(workspace: Workspace) -> str:
    await ensure_root(workspace)
    sha = (
        (
            await git(
                workspace.path,
                "rev-parse",
                "--verify",
                "HEAD^{commit}",
                limit=128,
            )
        )
        .decode("ascii")
        .strip()
    )
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
        raise RelayError("Git returned an invalid commit ID")
    return sha


def valid_path(path: str) -> bool:
    return bool(PATH_PATTERN.fullmatch(path)) and all(
        part and part.casefold() not in {".", "..", ".git"} for part in path.split("/")
    )


def in_scope(path: str, workspace: Workspace) -> bool:
    return any(fnmatch.fnmatchcase(path, glob) for glob in workspace.include) and not any(
        fnmatch.fnmatchcase(path, glob) for glob in workspace.exclude
    )


@dataclass(frozen=True)
class Blob:
    sha: str
    size: int
    executable: bool


class ListArgs(StrictModel):
    prefix: str = Field(default="", max_length=240)
    after: str = Field(default="", max_length=240)


class ReadArgs(StrictModel):
    path: Annotated[str, Field(min_length=1, max_length=240)]
    start_line: int = Field(default=1, ge=1)
    line_count: int = Field(default=100, ge=1, le=200)


class WriteArgs(StrictModel):
    path: Annotated[str, Field(min_length=1, max_length=240)]
    content: str = Field(max_length=262_144)


class DeleteArgs(StrictModel):
    path: Annotated[str, Field(min_length=1, max_length=240)]


TOOL_SPECS = {
    "list_files": (ListArgs, "List up to 100 in-scope paths. Use next_after to continue."),
    "read_file": (ReadArgs, "Read text from a repository path, one page of lines at a time."),
    "write_file": (WriteArgs, "Stage complete UTF-8 file content in the proposed patch."),
    "delete_file": (DeleteArgs, "Stage the removal of one file in the proposed patch."),
}


class Snapshot:
    def __init__(
        self,
        workspace: Workspace,
        occupied: set[str],
        visible: dict[str, Blob],
        writable: bool,
    ):
        self.workspace = workspace
        self.occupied = occupied
        self.visible = visible
        self.writable = writable
        self.changes: dict[str, bytes | None] = {}
        self.originals: dict[str, bytes] = {}

    @classmethod
    async def open(cls, workspace: Workspace, commit: str, writable: bool) -> "Snapshot":
        await ensure_root(workspace)
        tree = await git(
            workspace.path,
            "ls-tree",
            "-r",
            "-z",
            "-l",
            "--full-tree",
            commit,
            limit=MAX_TREE_BYTES,
        )
        occupied: set[str] = set()
        visible: dict[str, Blob] = {}
        for record in tree.rstrip(b"\0").split(b"\0") if tree else ():
            header, raw_path = record.split(b"\t", 1)
            path = os.fsdecode(raw_path)
            occupied.add(path)
            mode, kind, oid, size = header.decode("ascii").split()
            if (
                kind == "blob"
                and mode in {"100644", "100755"}
                and valid_path(path)
                and in_scope(path, workspace)
                and int(size) <= workspace.max_file_bytes
            ):
                visible[path] = Blob(oid, int(size), mode == "100755")
        if len(visible) > workspace.max_files:
            raise RelayError("too many visible files; narrow the configured include patterns")
        return cls(workspace, occupied, visible, writable)

    def specs(self) -> list[dict[str, Any]]:
        return [
            {"name": name, "description": description, "schema": model.model_json_schema()}
            for name, (model, description) in TOOL_SPECS.items()
            if self.writable or name in {"list_files", "read_file"}
        ]

    async def original(self, path: str) -> bytes:
        if path not in self.originals:
            blob = self.visible[path]
            self.originals[path] = await git(
                self.workspace.path,
                "cat-file",
                "blob",
                blob.sha,
                limit=blob.size,
            )
        return self.originals[path]

    async def text_bytes(self, path: str) -> bytes:
        if path in self.changes:
            data = self.changes[path]
        elif path in self.visible:
            data = await self.original(path)
        else:
            data = None
        if data is None:
            raise RelayError("file is absent or outside workspace scope")
        if b"\0" in data:
            raise RelayError("file is binary or unsupported")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise RelayError("file is binary or unsupported") from None
        return data

    def list_files(self, args: ListArgs) -> dict[str, Any]:
        names = self.visible.keys() | self.changes.keys()
        matching = sorted(
            name
            for name in names
            if (name not in self.changes or self.changes[name] is not None)
            and name.startswith(args.prefix)
            and name > args.after
        )
        return {
            "paths": matching[:100],
            "next_after": matching[99] if len(matching) > 100 else None,
        }

    async def read_file(self, args: ReadArgs) -> dict[str, Any]:
        data = await self.text_bytes(args.path)
        lines = data.decode().splitlines(keepends=True)
        start = args.start_line - 1
        end = min(start + args.line_count, len(lines))
        page = "".join(lines[start:end])
        if len(page) > 12_000:
            raise RelayError("too much text for one page; request fewer lines")
        return {
            "path": args.path,
            "start_line": args.start_line,
            "content": page,
            "next_line": end + 1 if end < len(lines) else None,
        }

    def check_write_path(self, path: str) -> None:
        if not valid_path(path) or not in_scope(path, self.workspace):
            raise RelayError(
                "target path is outside workspace scope or uses unsupported characters"
            )
        if path in self.occupied and path not in self.visible:
            raise RelayError("target is an unsupported or excluded Git entry")
        folded = path.lower()
        for other in self.occupied | self.changes.keys():
            if other == path:
                continue
            other_folded = other.lower()
            if (
                other_folded == folded
                or other_folded.startswith(folded + "/")
                or folded.startswith(other_folded + "/")
            ):
                raise RelayError("target collides with an existing file or directory")

    async def change(self, args: WriteArgs | DeleteArgs) -> dict[str, Any]:
        path = args.path
        self.check_write_path(path)
        if path in self.visible or isinstance(args, DeleteArgs):
            await self.text_bytes(path)
        old = await self.original(path) if path in self.visible else None
        new = args.content.encode("utf-8") if isinstance(args, WriteArgs) else None
        if new is not None and (len(new) > self.workspace.max_file_bytes or b"\0" in new):
            raise RelayError("proposed content exceeds the file limit or contains a NUL")
        if new == old:
            self.changes.pop(path, None)
        else:
            proposed = self.changes | {path: new}
            if (
                len(proposed) > MAX_CHANGED_FILES
                or sum(
                    len(self.originals.get(name, b"")) + len(content or b"")
                    for name, content in proposed.items()
                )
                > MAX_PATCH_BYTES
            ):
                raise RelayError("proposal exceeds the changed-file or patch byte budget")
            self.changes[path] = new
        return {"path": path, "changed": path in self.changes}

    async def invoke(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "list_files":
            return self.list_files(ListArgs.model_validate(arguments))
        if name == "read_file":
            return await self.read_file(ReadArgs.model_validate(arguments))
        if self.writable and name == "write_file":
            return await self.change(WriteArgs.model_validate(arguments))
        if self.writable and name == "delete_file":
            return await self.change(DeleteArgs.model_validate(arguments))
        raise RelayError("this tool is unavailable in the selected mode")

    async def patch(self) -> str | None:
        if not self.changes:
            return None
        with tempfile.TemporaryDirectory(prefix="agentrelay-") as directory:
            for path, content in self.changes.items():
                original = self.visible.get(path)
                mode = 0o755 if original and original.executable else 0o644
                for folder, data in [("before", self.originals.get(path)), ("after", content)]:
                    if data is not None:
                        target = Path(directory, folder, path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
                        target.chmod(mode)
            for folder in ("before", "after"):
                Path(directory, folder).mkdir(exist_ok=True)
            data = await git(
                directory,
                "diff",
                "--no-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--no-color",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--",
                "before",
                "after",
                limit=MAX_PATCH_BYTES,
                exit_codes=(0, 1),
            )
        return data.decode()
