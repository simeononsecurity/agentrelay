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


class ToolHealth(BaseModel):
    circuit_open_until: float | None = None
    empty_pause_until: float | None = None
    tool: str
    calls: int
    succeeded: int
    average_ms: float | None
    latest_at: float | None
    latest_issue: str | None
    issues: dict[str, int]


def pauses(conn, tool, workspace, alias, now, owner=None, *, operator=False):
    """Return active empty and dependency pauses without disclosing owner IDs."""
    empty, circuit = tool.empty_pause_s or 0, tool.circuit_pause_s or 0
    if not (empty or circuit):
        return None, None
    scope = "" if operator else " AND j.owner IS NOT DISTINCT FROM ?"
    rows = conn.execute(
        """
        WITH recent AS (
            SELECT a.occurred_at,a.issue,j.owner,
                ROW_NUMBER() OVER (PARTITION BY j.owner ORDER BY a.occurred_at DESC,a.id DESC) AS n
            FROM remote_audit a JOIN jobs j ON a.target=j.id
            WHERE j.workspace=? AND a.client_id='worker' AND a.action=?
            AND a.outcome IN ('failed','succeeded')
            AND json_extract(j.request, '$.purpose')='work'
            AND json_extract(j.request, '$.evaluation') IS NULL
            AND a.occurred_at BETWEEN ? AND ?
        """
        + scope
        + """
        ) SELECT occurred_at,issue,n FROM recent WHERE n<=3 ORDER BY owner,n
        """,
        (
            workspace,
            "mcp." + alias,
            now - max(empty, circuit) - 600,
            now,
            *(() if operator else (owner,)),
        ),
    )
    empty_end = circuit_end = 0
    for at, issue, n in rows:
        if n == 1:
            latest, issues = at, set()
            if issue in {"authentication", "quota", "rate_limit"}:
                circuit_end = max(circuit_end, latest + circuit)
        issues.add(issue)
        if n == 3 and latest - at <= 600:
            if issues == {"empty"}:
                empty_end = max(empty_end, latest + empty)
            elif issues <= {"timeout", "unavailable", "upstream", "connectivity"}:
                circuit_end = max(circuit_end, latest + circuit)
    return (empty_end if empty_end > now else None, circuit_end if circuit_end > now else None)


def pause_status(store, settings, workspace, alias, owner):
    tool = settings.mcp_tools[alias]
    if not (tool.empty_pause_s or tool.circuit_pause_s):
        return None, None
    with store.connect() as conn:
        return pauses(conn, tool, workspace, alias, store.database_now(conn), owner)


def pause_until(store, settings, workspace, alias, owner):
    empty, circuit = pause_status(store, settings, workspace, alias, owner)
    return empty or circuit


def health_rows(conn, workspace, start, end, owner=None, *, operator=False, purpose="all"):
    scope = "" if operator else " AND j.owner IS NOT DISTINCT FROM ?"
    return conn.execute(
        """
        SELECT a.action,a.outcome,a.issue,COUNT(*),COUNT(a.latency_ms),
               SUM(a.latency_ms),MAX(a.occurred_at)
        FROM remote_audit a JOIN jobs j ON j.id=a.target
        WHERE j.workspace=? AND a.client_id='worker' AND substr(a.action,1,4)='mcp.'
          AND (?='all' OR CASE WHEN json_extract(j.request, '$.evaluation') IS NOT NULL
            OR json_extract(j.request, '$.purpose')='test' THEN 'test'
            WHEN json_extract(j.request, '$.purpose')='work' THEN 'work' ELSE 'unknown' END=?)
          AND a.outcome IN ('succeeded','failed') AND a.occurred_at BETWEEN ? AND ?
    """
        + scope
        + " GROUP BY a.action,a.outcome,a.issue",
        (workspace, purpose, purpose, start, end, *(() if operator else (owner,))),
    ).fetchall()


def summarize_health(aliases, rows):
    result = []
    for alias in sorted(set(aliases)):
        group = [r for r in rows if r[0] == "mcp." + alias]
        latest = max(group, key=lambda r: r[6], default=None)
        measured = sum(r[4] for r in group)
        result.append(
            ToolHealth(
                tool=alias,
                calls=sum(r[3] for r in group),
                succeeded=sum(r[3] for r in group if r[1] == "succeeded"),
                average_ms=round(sum(r[5] or 0 for r in group) / measured, 1) if measured else None,
                latest_at=latest[6] if latest else None,
                latest_issue=(latest[2] or "unknown") if latest and latest[1] == "failed" else None,
                issues={r[2] or "unknown": r[3] for r in group if r[1] == "failed"},
            )
        )
    return result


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
    if req.required and (
        req.dynamic
        or len(set(req.required)) != len(req.required)
        or not set(req.required).issubset(names)
        or len(req.required) > settings.workspaces[workspace].mcp.max_calls
    ):
        raise RelayError(
            "required lookups must be static, unique and within the approved call limit"
        )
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


class LookupFailure(RelayError):
    """Only a bounded category ever reaches the audit trail."""


class MissingEvidence(RelayError):
    """A model returned an answer without the required research evidence."""


def empty_evidence(text: str) -> bool:
    if not text.strip():
        return True
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return False
    if value in (None, {}, [], ""):
        return True
    return isinstance(value, dict) and any(
        value.get(k) == [] for k in ("results", "items", "pages", "documents", "matches")
    )


def issue_for(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        issues = [issue_for(e) for e in error.exceptions]
        return next((s for s in issues if s != "unavailable"), "unavailable")
    if isinstance(error, LookupFailure):
        return str(error)
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, httpx.NetworkError):
        return "connectivity"
    if isinstance(error, httpx.HTTPStatusError):
        return {401: "authentication", 403: "authentication", 402: "quota", 429: "rate_limit"}.get(
            error.response.status_code, "unavailable"
        )
    return "unavailable"


class LimitedTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        if response.status_code in (401, 402, 403, 429):
            await response.aclose()
            raise LookupFailure(
                {401: "authentication", 403: "authentication", 402: "quota", 429: "rate_limit"}[
                    response.status_code
                ]
            )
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
            raise LookupFailure("authentication")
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
            message = " ".join(getattr(b, "text", "") for b in result.content).lower()
            if "quota" in message or "credits exhausted" in message:
                raise LookupFailure("quota")
            if "rate limit" in message:
                raise LookupFailure("rate_limit")
            if any(
                marker in message
                for marker in (
                    "unauthorized",
                    "unauthenticated",
                    "invalid api key",
                    "invalid api_key",
                    "authentication failed",
                    "invalid bearer token",
                )
            ):
                raise LookupFailure("authentication")
            raise LookupFailure("upstream")
        text = "\n".join(b.text for b in result.content if b.type == "text").strip()
        if text.lower().startswith(
            ("monthly quota reached", "quota exceeded", "insufficient credits")
        ):
            raise LookupFailure("quota")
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
            "SELECT action,outcome,occurred_at,latency_ms,issue FROM remote_audit WHERE target=? "
            "AND substr(action,1,4)='mcp.' AND client_id='worker' ORDER BY id LIMIT 100",
            (job_id,),
        ).fetchall()
    return [
        ToolEvent(tool=r[0][4:], outcome=r[1], occurred_at=r[2], latency_ms=r[3], issue=r[4])
        for r in rows
    ]


def report(store: Store, workspace: str, owner: str | None, days: int) -> list[ToolUsage]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT a.action,a.outcome,COUNT(*) FROM remote_audit a JOIN jobs j ON j.id=a.target "
            "WHERE j.workspace=? AND j.owner IS NOT DISTINCT FROM ? AND a.client_id='worker' "
            "AND substr(a.action,1,4)='mcp.' AND a.occurred_at>=? "
            "GROUP BY a.action,a.outcome ORDER BY a.action,a.outcome",
            (workspace, owner, store.database_now(conn) - days * 86400),
        ).fetchall()
    return [ToolUsage(tool=r[0][4:], outcome=r[1], count=r[2]) for r in rows]


class JobTools:
    """Model choices select aliases only. Arguments never come from the model."""

    def __init__(self, settings: Settings, store: Store, job_id: str, request: JobRequest):
        self.settings, self.store, self.job_id = settings, store, job_id
        self.workspace = request.workspace
        self.work = request.purpose == "work" and not request.evaluation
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
        self.last_issue = None
        self.research = settings.profiles[request.assignment.profile].role == "researcher"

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

    def event(self, alias: str, outcome: str, latency_ms=None, issue=None):
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO remote_audit(occurred_at,client_id,action,workspace,target,"
                "outcome,latency_ms,issue) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    self.store.database_now(conn),
                    "worker",
                    "mcp." + alias,
                    self.workspace,
                    self.job_id,
                    outcome,
                    latency_ms,
                    issue,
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
        if self.work and (tool.empty_pause_s or tool.circuit_pause_s):
            with self.store.connect() as conn:
                owner = conn.execute(
                    "SELECT owner FROM jobs WHERE id=?", (self.job_id,)
                ).fetchone()[0]
            empty, circuit = pause_status(self.store, self.settings, self.workspace, name, owner)
            if circuit:
                self.event(name, "blocked", issue="circuit_open")
                self.last_issue = "circuit_open"
                return "Dependency paused. Report missing evidence.", True
            if empty:
                self.event(name, "blocked", issue="empty_pause")
                self.last_issue = "empty"
                return "Lookup paused after repeated empty results. Report missing evidence.", True
        server = self.settings.mcp_servers[tool.server]
        started = time.monotonic()
        outcome = "failed"
        issue = None
        try:
            if self.job_id in self.store.cancellation_ids():
                raise asyncio.CancelledError
            async with asyncio.timeout(min(server.timeout_s, self.seconds)):
                text = await remote_call(server, tool, self.req.inputs, self.policy.result_chars)
            if empty_evidence(text):
                raise LookupFailure("empty")
            outcome = "succeeded"
            self.lookup_succeeded = True
            return json.dumps({"untrusted_evidence": text}, ensure_ascii=False), False
        except Exception as error:
            issue = issue_for(error)
            # Never include upstream errors, URLs, credentials or response bodies.
            return "Tool failed or timed out. Report missing evidence.", True
        finally:
            elapsed = time.monotonic() - started
            self.seconds -= elapsed
            self.last_issue = issue
            self.event(name, outcome, round(elapsed * 1000), issue)
