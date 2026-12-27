"""Read-only Skills over MCP (SEP-2640). Independent of the legacy tools protocol."""

import base64
import json
import re
from collections.abc import Iterable
from typing import BinaryIO

from . import __version__
from .skill_files import Skill

PROTOCOL = "2026-07-28"
PREFIX = "io.modelcontextprotocol/"
EXTENSION = PREFIX + "skills"
MAX_LINE = 1024 * 1024
METHODS = frozenset(
    {
        "server/discover",
        "ping",
        "skills/list",
        "skills/get",
        "resources/list",
        "resources/templates/list",
        "resources/read",
    }
)


def frontmatter(skill: Skill) -> dict[str, str]:
    """Only publish the parser's unambiguous single-line YAML string subset."""
    fields = {}
    header = skill.raw.decode().replace("\r\n", "\n")[4:].partition("\n---\n")[0]
    for line in header.splitlines():
        key, _, value = line.partition(":")
        expected = getattr(skill, key)
        value = value.strip()
        if value == json.dumps(expected, ensure_ascii=False) or (
            value == f"'{expected}'" and "'" not in expected
        ):
            pass
        elif (
            value != expected
            or not value[0].isalpha()
            or value.casefold() in {"yes", "no", "true", "false", "null", "on", "off", "y", "n"}
            or re.search(r"\s#|:(?:\s|$)", value)
        ):
            raise ValueError("use unambiguous YAML strings for published skills")
        if not line.startswith(key + ": ") or any(ord(char) < 32 for char in value):
            raise ValueError("invalid published skill frontmatter")
        fields[key] = expected
    return fields


def validate_publication(skill: Skill, digest: str):
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill.name):
        raise ValueError("use lowercase kebab-case for published skills")
    if skill.version == digest:
        frontmatter(skill)


def catalogue(settings, spaces: Iterable[str]) -> dict[str, Skill]:
    entries = {}
    for workspace in spaces:
        for name, digest in settings.workspaces[workspace].published_skills.items():
            skill = settings.skill(name)
            # A private refresh must never implicitly publish a different document.
            if skill.version == digest:
                entries[f"skill://{name}/SKILL.md"] = skill
    return dict(sorted(entries.items()))


def manifest(uri: str, skill: Skill):
    return dict(
        uri=uri,
        frontmatter=frontmatter(skill),
        resources=[dict(uri=uri, digest="sha256:" + skill.version, size=len(skill.raw))],
    )


def headers_match(headers, method, version, params):
    def header(key):
        values = [v for k, v in headers if k.lower() == key]
        if len(values) > 1:
            raise ValueError
        return values[0] if values else None

    try:
        if header(b"mcp-method") != method.encode("ascii") or header(
            b"mcp-protocol-version"
        ) != version.encode("ascii"):
            return False
        value = header(b"mcp-name")
        if value is None:
            return method not in {"resources/read", "tools/call", "prompts/get"}
        if not re.fullmatch(rb"[\x21-\x7e](?:[\t\x20-\x7e]*[\x21-\x7e])?", value):
            return False
        if value.startswith(b"=?base64?") and value.endswith(b"?="):
            value = base64.b64decode(value[9:-2], validate=True)
        return value.decode() == params.get(
            "uri" if method in {"resources/read", "skills/get"} else "name"
        )
    except ValueError:
        return False


def result_for(method, params, entries):
    if method == "server/discover":
        return dict(
            supportedVersions=[PROTOCOL],
            capabilities={"resources": {}, "extensions": {EXTENSION: {}}},
        )
    if method == "ping":
        return {}
    if method in {"skills/list", "resources/list", "resources/templates/list"}:
        # The configured catalog is bounded to 256 unique files. Return one stable page.
        if "cursor" in params:
            return None
        if method == "skills/list":
            return dict(skills=[manifest(uri, s) for uri, s in entries.items()])
        if method == "resources/templates/list":
            return dict(resourceTemplates=[])
        return dict(
            resources=[
                dict(
                    uri=uri,
                    name=s.name,
                    description=s.description,
                    mimeType="text/markdown",
                    size=len(s.raw),
                )
                for uri, s in entries.items()
            ]
        )
    uri = params.get("uri")
    if not isinstance(uri, str) or uri not in entries:
        return None
    skill = entries[uri]
    if method == "skills/get":
        return dict(skill=manifest(uri, skill))
    if method == "resources/read":
        return dict(contents=[dict(uri=uri, mimeType="text/markdown", text=skill.raw.decode())])
    return None


def unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


def dispatch(raw: bytes, entries: dict[str, Skill], headers=None):
    """Return HTTP status, JSON-RPC message and a fixed audit label. Never echo parameters."""
    envelope = {"jsonrpc": "2.0"}
    label = "invalid"

    def error(code, message, status=400, **extra):
        return status, {**envelope, "error": dict(code=code, message=message, **extra)}, label

    try:
        request = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda value: int(value),
        )
    except (ValueError, RecursionError):
        return error(-32700, "Invalid JSON")
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return error(-32600, "Invalid request")
    method = request.get("method")
    key = request.get("id")
    if not isinstance(method, str) or not method or "error" in request or "result" in request:
        return error(-32600, "Invalid request")
    if "id" not in request:
        return 202, None, "notification"
    if type(key) not in (int, str) or (isinstance(key, str) and re.search(r"[\ud800-\udfff]", key)):
        return error(-32600, "Invalid request ID")
    envelope["id"] = key
    params = request.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict) or not isinstance(meta.get(PREFIX + "clientCapabilities"), dict):
        return error(-32602, "Missing request metadata")
    version = meta.get(PREFIX + "protocolVersion")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version):
        return error(-32602, "Invalid protocol version")
    if headers is not None and not headers_match(headers, method, version, params):
        return error(-32020, "Header mismatch")
    if version != PROTOCOL:
        return error(
            -32022,
            "Unsupported protocol version",
            data={"supported": [PROTOCOL], "requested": version},
        )
    if method not in METHODS:
        return error(-32601, "Method not found", 404)
    label = method.replace("/", ".")
    result = result_for(method, params, entries)
    if result is None:
        return error(-32602, "Invalid parameters or unavailable resource")
    result.update(
        resultType="complete",
        _meta={PREFIX + "serverInfo": {"name": "AgentRelay", "version": __version__}},
    )
    if method != "ping":
        result.update(ttlMs=0, cacheScope="private")
    return 200, {**envelope, "result": result}, label


def serve_stdio(settings, source: BinaryIO, sink: BinaryIO):
    entries = catalogue(settings, settings.workspaces)
    while line := source.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE:
            while line and not line.endswith(b"\n"):
                line = source.readline(MAX_LINE + 1)
            line = b""
        _, response, _ = dispatch(line, entries)
        if response is not None:
            sink.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")
            sink.flush()
