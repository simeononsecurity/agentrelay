"""Operator-only review and atomic activation of instruction bundles."""

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import tomllib
from pathlib import Path

from .skill_files import BUILTINS, MAX_BYTES, parse_skill, read_file

DIGEST = re.compile(r"[0-9a-f]{64}")
LIMIT = 64 * MAX_BYTES * 3
AUXILIARY = {"SKILL.md", "agents/openai.yaml", "LICENSE", "LICENSE.md", "NOTICE", "README.md"}
DEPENDENCY = re.compile(
    r"(?im)(?:^\s*(?:```|~~~)(?:bash|sh|zsh|shell|powershell|python\d*|node)\b"
    r"|(?:scripts|references|assets)/"
    r"|^\s*(?:requires?|dependencies|allowed-tools|permissions)\s*:"
    r"|\]\((?!https?://|#)[^)]+\)|\b(?:sudo|npx|pip3? install|npm install|uv run)\s+"
    r"|(?:^\s*|`)(?:curl|wget|docker|python3?|bash|sh)\s+)"
)


def validate_sources(root, sources):
    names = [name for source in sources.values() for name in source.names]
    if len(names) != len(set(names)) or len(names) > 256 or BUILTINS.intersection(names):
        raise ValueError("duplicate, reserved or excessive skill source names")
    if sources and (root is None or root.is_symlink()):
        raise ValueError("configure a dedicated skills_dir without links")
    return set(names)


def read_regular(path, limit):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("invalid skill store file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("oversized skill store file")
        return data


def inspect_markdown(name, raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized SKILL.md")
    text = raw.decode("utf-8")
    fields, _, body = text.replace("\r\n", "\n")[4:].partition("\n---")
    for line in fields.splitlines():
        key = line.partition(":")[0].strip().lower()
        if key in {"permissions", "allowed-tools", "tools", "dependencies", "requires", "hooks"}:
            raise ValueError("unsupported permission or dependency declaration")
    if DEPENDENCY.search(body):
        raise ValueError("script command or external resource dependency requires adaptation")
    return parse_skill(name, raw)


def from_checkout(path, name, revision):
    # Read regular blobs from a pinned, local Git tree. Ignore checkout filters and edits.
    def git(*args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_NO_LAZY_FETCH="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        return subprocess.run(
            [
                "git",
                "--no-pager",
                "--no-replace-objects",
                "--literal-pathspecs",
                "-C",
                str(path),
                *args,
            ],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).stdout

    if path.is_symlink():
        raise ValueError("linked source directories are unsupported")
    if git("cat-file", "-t", revision).strip() != b"commit":
        raise ValueError("expected an installed Git commit")
    oid = None
    for row in git("ls-tree", "-rz", revision, "--", name).split(b"\0"):
        if not row:
            continue
        meta, filename = row.split(b"\t", 1)
        mode, kind, blob = meta.split()
        relative = filename.decode().removeprefix(name + "/")
        if mode != b"100644" or kind != b"blob" or relative not in AUXILIARY:
            raise ValueError("unsupported extra files, scripts, executables or links")
        if relative == "SKILL.md":
            oid = blob.decode()
    if not oid or int(git("cat-file", "-s", oid)) > MAX_BYTES:
        raise ValueError("missing or oversized SKILL.md at pinned revision")
    return git("cat-file", "blob", oid)


def from_directory(path, name):
    folder = path / name
    if path.is_symlink() or folder.is_symlink():
        raise ValueError("linked source directories are unsupported")
    for entry in folder.iterdir():
        if entry.is_symlink():
            raise ValueError("linked skill resources are unsupported")
        if entry.name == "agents" and entry.is_dir():
            for child in entry.iterdir():
                if (
                    child.name != "openai.yaml"
                    or not child.is_file()
                    or child.is_symlink()
                    or child.stat().st_mode & 0o111
                ):
                    raise ValueError("unsupported agent resources")
        elif entry.name not in AUXILIARY or not entry.is_file() or entry.stat().st_mode & 0o111:
            raise ValueError("unsupported extra files, scripts, executables or dependencies")
    return read_file(path, name)


def preview(source, entry, base):
    files = {}
    errors = []
    path = base / Path(entry.path).expanduser()
    for name in sorted(entry.names):
        try:
            raw = (
                from_checkout(path, name, entry.revision)
                if entry.revision
                else from_directory(path, name)
            )
            skill = inspect_markdown(name, raw)
            files[name] = raw.decode()
            print(name, skill.version, "compact" if skill.compact != skill.full else "full only")
        except (OSError, UnicodeError, subprocess.SubprocessError):
            errors.append(f"{name}: unreadable source, encoding or Git revision")
        except ValueError as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        raise ValueError("\n".join(errors))
    return json.dumps(
        dict(source=source, revision=entry.revision, files=files),
        sort_keys=True,
        ensure_ascii=False,
    ).encode()


def store_path(root, source):
    folder = root / (".bundles-" + source)
    if root.is_symlink() or folder.is_symlink():
        raise ValueError("linked skill storage is unsupported")
    return folder


def read_bundle(folder, source, names, digest):
    if not DIGEST.fullmatch(digest):
        raise ValueError("invalid skill bundle digest")
    raw = read_regular(folder / digest, LIMIT)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("modified skill bundle")
    bundle = json.loads(raw)
    if (
        not isinstance(bundle, dict)
        or bundle.get("source") != source
        or not isinstance(bundle.get("files"), dict)
        or set(bundle["files"]) != set(names)
    ):
        raise ValueError("bundle does not match approved skill list")
    result = {}
    for name, value in bundle["files"].items():
        if not isinstance(value, str):
            raise ValueError("invalid skill content")
        result[name] = inspect_markdown(name, value.encode())
    return result


def active(root, source, names):
    folder = store_path(root, source)
    try:
        digest = read_regular(folder / "active", 64).decode()
        return read_bundle(folder, source, names, digest)
    except OSError:
        raise ValueError(f"missing active skill bundle for {source}; run skill-import") from None


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
        file.close()
        os.replace(file.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(args):
    import fcntl

    from .config import Settings

    config = args.config.resolve(strict=True)
    with config.open("rb") as stream:
        settings = Settings.model_validate(
            tomllib.load(stream), context={"base": config.parent, "inspect_sources": True}
        )
    entry = settings.skill_sources.get(args.source)
    if not entry:
        raise ValueError("choose a configured skill source")
    root = config.parent / Path(settings.skills_dir).expanduser()
    folder = store_path(root, args.source)
    target = folder / "active"
    if args.command == "skill-history":
        current = read_regular(target, 64).decode()
        for path in sorted(folder.iterdir()):
            if DIGEST.fullmatch(path.name):
                print(path.name, "active" if path.name == current else "saved")
        return
    if args.command == "skill-sync" and not target.exists():
        raise ValueError("no active bundle; use skill-import")
    rollback = args.command == "skill-rollback"
    if rollback:
        digest = args.digest
        if not DIGEST.fullmatch(digest):
            raise ValueError("invalid skill bundle digest")
    else:
        raw = preview(args.source, entry, config.parent)
        digest = hashlib.sha256(raw).hexdigest()
        print("Bundle", digest)
        if not args.apply:
            print("Preview only. Review the source before applying this digest.")
            return
        if args.apply != digest:
            raise ValueError("source changed or digest mismatch; review the new preview")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("use a private operator-owned skill store")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        exists = target.exists()
        if args.command == "skill-import" and exists:
            raise ValueError("already imported; use skill-sync")
        if args.command != "skill-import" and not exists:
            raise ValueError("no active bundle; use skill-import")
        if not rollback and not (folder / digest).exists():
            write_atomic(folder / digest, raw)
        read_bundle(folder, args.source, entry.names, digest)
        write_atomic(target, digest.encode())
    finally:
        os.close(fd)
    print("Activated", digest, "for the next service start. Check skills before restarting.")
