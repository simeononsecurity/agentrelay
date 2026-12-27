"""Read only explicitly granted instruction files, once during configuration loading."""

import hashlib
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

BUILTINS = frozenset({"code-review", "opsec-review", "research-verification"})
MARKER = "<!-- detail -->"
MAX_BYTES = 8192


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    version: str
    full: str
    compact: str
    raw: bytes = field(repr=False)
    license: str | None = None
    attribution: str | None = None


def read_file(root: Path, name: str) -> bytes:
    # Traverse the trusted root by descriptor. Never follow a skill directory or file link.
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("secure skill loading needs directory descriptors")
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    base = os.open(root, directory)
    try:
        folder = os.open(name, directory, dir_fd=base)
        try:
            fd = os.open("SKILL.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
                return stream.read(MAX_BYTES + 1)
        finally:
            os.close(folder)
    finally:
        os.close(base)


def load_skill(name: str, root: Path | None) -> Skill:
    if name in BUILTINS:
        root = Path(__file__).parent / "builtin_skills"
    if root is None or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name):
        raise ValueError("invalid skill name or missing skills_dir")
    try:
        return parse_skill(name, read_file(root, name))
    except (OSError, ValueError):
        raise ValueError(f"unreadable or invalid SKILL.md for {name}") from None


def parse_skill(name: str, raw: bytes) -> Skill:
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n")
        if len(raw) > MAX_BYTES or any(ord(c) < 32 and c not in "\t\n" for c in text):
            raise ValueError
        start, header, rest = text.partition("---\n")
        front, end, body = rest.partition("\n---\n")
        if start or not header or not end or body.count(MARKER) > 1:
            raise ValueError
        # A deliberately narrow, non-executable front matter subset.
        fields = {}
        for line in front.splitlines():
            key, sep, value = line.partition(":")
            if (
                key not in {"name", "description", "license", "attribution"}
                or key in fields
                or not sep
            ):
                raise ValueError
            fields[key] = value.strip().strip("\"'")
        if any(not value or len(value) > 240 for value in fields.values()):
            raise ValueError
        description = fields.get("description", "")
        if fields.get("name") != name or not 1 <= len(description) <= 240:
            raise ValueError
        compact = body.partition(MARKER)[0].strip()
        full = body.replace(MARKER, "").strip()
        if not compact or len(full) > 4096:
            raise ValueError
        return Skill(
            name,
            description,
            hashlib.sha256(raw).hexdigest(),
            full,
            compact,
            raw,
            fields.get("license"),
            fields.get("attribution"),
        )
    except (OSError, ValueError):
        raise ValueError(f"unreadable or invalid SKILL.md for {name}") from None


def scaffold(root: Path, name: str) -> Path:
    if name in BUILTINS or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name):
        raise ValueError("invalid or reserved skill name")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("use a dedicated skill directory")
    folder = root / name
    folder.mkdir(mode=0o700)
    path = folder / "SKILL.md"
    with path.open("x", encoding="utf-8") as file:
        file.write(
            f"---\nname: {name}\ndescription: Describe when to use this skill.\n---\n"
            f"State the key steps and expected output.\n{MARKER}\n"
            "Add optional checks for the full version.\n"
        )
    return path
