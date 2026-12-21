"""Job-scoped read access to operator-selected MCP tools."""

import asyncio
import json
import os
import re
import time
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation
from pydantic import BaseModel

from . import USER_AGENT, __version__
from .config import MCPServer, MCPTool, Name, Settings
from .domain import JobRequest, RelayError, ToolEvent, ToolRequest
from .providers import ToolCall
from .store import Store


class ToolInfo(BaseModel):
    name: Name
    description: str
    inputs: list[Name]
    visibility: str


class Permissions(BaseModel):
    tools: list[ToolInfo]
    models: dict[str, list[str]]
    max_calls: int
    max_seconds: float
    result_chars: int


class ToolUsage(BaseModel):
    tool: str
    outcome: str
    count: int


def catalog(settings: Settings, workspace: str, profile: str) -> list[ToolInfo]:
    ws = settings.workspaces.get(workspace)
    if not ws or not ws.mcp:
        return []
    return [
        ToolInfo(
            name=name,
            description=tool.description,
            inputs=sorted(set(tool.bindings.values())),
            visibility=tool.visibility,
        )
        for name in ws.mcp.profiles.get(profile, [])
        for tool in [settings.mcp_tools[name]]
    ]


def permissions(settings: Settings, workspace: str, profile: str) -> Permissions:
    tools = catalog(settings, workspace, profile)
    if not tools:
        return Permissions(tools=[], models={}, max_calls=0, max_seconds=0, result_chars=0)
    policy = settings.workspaces[workspace].mcp
    return Permissions(
        tools=tools,
        models=policy.models,
        max_calls=policy.max_calls,
        max_seconds=policy.max_seconds,
        result_chars=policy.result_chars,
    )


def check_public_url(value: str) -> None:
    # The upstream service performs DNS and redirect checks. Only the caller supplies URLs.
    try:
        url = urlsplit(value)
        host = (url.hostname or "").rstrip(".").lower()
        if (
            url.scheme != "https"
            or not host
            or "." not in host
            or "@" in url.netloc
            or url.port not in (443, None)
            or "\\" in value
            or not value.isascii()
            or host.endswith((".local", ".internal", ".localhost", ".home.arpa"))
            or any(ord(c) <= 32 or ord(c) == 127 for c in value)
            or not host[-1].isalpha()
        ):
            raise ValueError
        try:
            ip_address(host)
        except ValueError:
            return
    except ValueError:
        pass
    raise RelayError("supply a public HTTPS URL with a DNS hostname")


def resolve(settings: Settings, workspace: str, profile: str, req: ToolRequest) -> list[ToolInfo]:
    available = {t.name: t for t in catalog(settings, workspace, profile)}
    keys = set(req.inputs)
    if any(not v.strip() or any(ord(c) < 32 for c in v) for v in req.inputs.values()):
        raise RelayError("tool inputs must be nonblank single-line text")
    eligible = {k: v for k, v in available.items() if keys.issuperset(v.inputs)}
    names = req.tools if req.tools is not None else list(eligible)
    if not names or len(set(names)) != len(names) or set(names) - eligible.keys():
        raise RelayError("tool unavailable or missing approved inputs for this profile")
    if keys - {field for name in names for field in available[name].inputs}:
        raise RelayError("remove unused tool inputs")
    for alias in names:
        tool = settings.mcp_tools[alias]
        for field, key in tool.bindings.items():
            if field.lower().endswith("url"):
                check_public_url(req.inputs[key])
                if tool.url_hosts and urlsplit(req.inputs[key]).hostname not in tool.url_hosts:
                    raise RelayError("URL host outside the approved reference sources")
    return [eligible[n] for n in names]


def counts(text: str) -> str:
    """Keep only validated totals from a one-line summary. Reject unknown formats."""
    match = re.fullmatch(
        r"[^\d\n:]{1,100}: ([0-9]{1,7}) total, ([0-9]{1,7}) online, ([0-9]{1,7}) offline\.?",
        text.partition("\n")[0],
    )
    if not match:
        raise RelayError("invalid inventory summary")
    total, online, offline = map(int, match.groups())
    if online + offline != total:
        raise RelayError("inconsistent inventory summary")
    return json.dumps({"total": total, "online": online, "offline": offline})


class LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        remaining = 2_000_000
        async for part in self.stream:
            remaining -= len(part)
            if remaining < 0:
                raise RelayError("MCP response too large")
            yield part

    async def aclose(self):
        await self.stream.aclose()


class LimitedTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        if (
            response.is_redirect
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            await response.aclose()
            raise RelayError("unsupported MCP response")
        response.stream = LimitedStream(response.stream)
        return response


async def remote_call(server: MCPServer, tool: MCPTool, inputs: dict[str, str], limit: int) -> str:
    args = {**tool.constants, **{k: inputs[v] for k, v in tool.bindings.items()}}
    headers = {"Accept-Encoding": "identity", "User-Agent": USER_AGENT}
    if server.token_env:
        secret = os.environ.get(server.token_env)
        if not secret:
            raise RelayError("MCP credential missing")
        headers["Authorization"] = "Bearer " + secret
    async with (
        httpx.AsyncClient(
            headers=headers,
            trust_env=False,
            follow_redirects=False,
            transport=LimitedTransport(trust_env=False, uds=server.unix_socket),
            timeout=server.timeout_s,
        ) as client,
        streamable_http_client(server.url, http_client=client) as streams,
        ClientSession(
            *streams[:2], client_info=Implementation(name="AgentRelay", version=__version__)
        ) as session,
    ):
        hello = await session.initialize()
        if hello.serverInfo.name.casefold() == "agentrelay":
            raise RelayError("recursive MCP access is forbidden")
        cursor = None
        for _ in range(8):
            page = await session.list_tools(cursor=cursor)
            selected = next((x for x in page.tools if x.name == tool.name), None)
            if selected or not page.nextCursor:
                break
            cursor = page.nextCursor
        if not selected:
            raise RelayError("MCP tool missing")
        hints = selected.annotations
        if (
            hints
            and (hints.readOnlyHint is False or hints.destructiveHint is True)
            or not tool.allow_unannotated
            and not (hints and hints.readOnlyHint is True)
        ):
            raise RelayError("MCP tool lacks read-only approval")
        schema = selected.inputSchema
        if (
            set(schema.get("required", [])) - args.keys()
            or args.keys() - schema.get("properties", {}).keys()
        ):
            raise RelayError("MCP input contract changed")
        result = await session.call_tool(tool.name, args)
        if result.isError:
            raise RelayError("upstream MCP tool failed")
        text = "\n".join(b.text for b in result.content if b.type == "text").strip()
        if tool.counts_only:
            text = counts(text)
        elif not text and result.structuredContent is not None:
            text = json.dumps(result.structuredContent, allow_nan=False)
        if not text:
            raise RelayError("no text returned")
        return text[:limit]


def history(store: Store, job_id: str) -> list[ToolEvent]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT action,outcome,occurred_at FROM remote_audit WHERE target=? "
            "AND action LIKE 'mcp.%' AND client_id='worker' ORDER BY id LIMIT 100",
            (job_id,),
        ).fetchall()
    return [ToolEvent(tool=r[0][4:], outcome=r[1], occurred_at=r[2]) for r in rows]


def report(store: Store, workspace: str, owner: str | None, days: int) -> list[ToolUsage]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT a.action,a.outcome,COUNT(*) FROM remote_audit a JOIN jobs j ON j.id=a.target "
            "WHERE j.workspace=? AND j.owner IS NOT DISTINCT FROM ? AND a.client_id='worker' "
            "AND a.action LIKE 'mcp.%' AND a.occurred_at>=? "
            "GROUP BY a.action,a.outcome ORDER BY a.action,a.outcome",
            (workspace, owner, store.database_now(conn) - days * 86400),
        ).fetchall()
    return [ToolUsage(tool=r[0][4:], outcome=r[1], count=r[2]) for r in rows]


class JobTools:
    """Model choices select aliases only. Arguments never come from the model."""

    def __init__(self, settings: Settings, store: Store, job_id: str, request: JobRequest):
        self.settings, self.store, self.job_id = settings, store, job_id
        self.workspace = request.workspace
        self.policy = settings.workspaces[self.workspace].mcp
        self.req = request.assignment.mcp
        self.available = {
            t.name: t
            for t in resolve(settings, self.workspace, request.assignment.profile, self.req)
        }
        self.active = set() if self.req.dynamic else set(self.available)
        self.remaining = self.policy.max_calls
        self.seconds = self.policy.max_seconds
        self.lookup_succeeded = False

    def specs(self) -> list[dict]:
        if self.remaining <= 0 or self.seconds <= 0:
            return []
        specs = [
            {
                "name": alias,
                "description": info.description + " Use empty arguments.",
                "schema": {"type": "object", "properties": {}, "additionalProperties": False},
            }
            for alias, info in self.available.items()
            if alias in self.active
        ]
        pending = sorted(self.available.keys() - self.active)
        if pending:
            specs.append(
                {
                    "name": "request_tool_access",
                    "description": "Unlock one approved tool for this job only. "
                    + " ".join(k + ": " + self.available[k].description for k in pending),
                    "schema": {
                        "type": "object",
                        "properties": {"tool": {"type": "string", "enum": pending}},
                        "required": ["tool"],
                        "additionalProperties": False,
                    },
                }
            )
        return specs

    def event(self, alias: str, outcome: str):
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO remote_audit(occurred_at,client_id,action,workspace,target,outcome) "
                "VALUES (?,?,?,?,?,?)",
                (
                    self.store.database_now(conn),
                    "worker",
                    "mcp." + alias,
                    self.workspace,
                    self.job_id,
                    outcome,
                ),
            )

    async def invoke(self, call: ToolCall) -> tuple[str, bool]:
        name, args = call.name, call.arguments
        if name == "request_tool_access" and self.req.dynamic and args and set(args) == {"tool"}:
            alias = args["tool"]
            if isinstance(alias, str) and alias in self.available and alias not in self.active:
                self.active.add(alias)
                self.event(alias, "allowed")
                return "Granted for this job. Call the tool with empty arguments.", False
        if name not in self.active or args != {} or self.remaining <= 0 or self.seconds <= 0:
            self.event(name if name in self.available else "unknown", "denied")
            return "Tool unavailable. Use only listed tools with empty arguments.", True
        self.active.remove(name)
        self.available.pop(name)
        self.remaining -= 1
        tool = self.settings.mcp_tools[name]
        server = self.settings.mcp_servers[tool.server]
        started = time.monotonic()
        outcome = "failed"
        try:
            if self.job_id in self.store.cancellation_ids():
                raise asyncio.CancelledError
            async with asyncio.timeout(min(server.timeout_s, self.seconds)):
                text = await remote_call(server, tool, self.req.inputs, self.policy.result_chars)
            outcome = "succeeded"
            self.lookup_succeeded = True
            return json.dumps({"untrusted_evidence": text}, ensure_ascii=False), False
        except Exception:
            # Never include upstream errors, URLs, credentials or response bodies.
            return "Tool failed or timed out. Report missing evidence.", True
        finally:
            self.seconds -= time.monotonic() - started
            self.event(name, outcome)
