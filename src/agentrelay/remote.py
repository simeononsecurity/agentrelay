from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import sqlite3
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import skill_extension
from .domain import RelayError
from .oidc import OIDCVerifier
from .remote_config import RemoteConfig, canonical_authority, canonical_origin

if TYPE_CHECKING:
    from .config import Settings
    from .store import Store

AUDIT_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS remote_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        occurred_at REAL NOT NULL,
        client_id TEXT NOT NULL,
        action TEXT NOT NULL,
        workspace TEXT,
        target TEXT,
        outcome TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS remote_audit_time ON remote_audit(occurred_at)",
)

_SECRET = re.compile(rb"[A-Za-z0-9._~-]{43,256}")
_AUDIT_VALUE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
AuditOutcome = Literal["allowed", "denied", "succeeded", "failed"]


@dataclass(frozen=True)
class RemotePrincipal:
    id: str
    workspaces: frozenset[str]
    can_submit: bool
    can_cancel: bool
    owner: str | None = None


_CLIENT: ContextVar[RemotePrincipal | None] = ContextVar("agentrelay_remote_client", default=None)


def current_client() -> RemotePrincipal | None:
    return _CLIENT.get()


class AuditEntry(BaseModel):
    id: int
    occurred_at: float
    client_id: str
    action: str
    workspace: str | None
    target: str | None
    outcome: AuditOutcome


class AuditReport(BaseModel):
    entries: list[AuditEntry]
    next_before: int | None = None


def audit(
    store: Store,
    client: RemotePrincipal | None,
    action: str,
    workspace: str | None = None,
    target: str | None = None,
    outcome: AuditOutcome = "allowed",
) -> None:
    if client is None:
        return
    if outcome not in {"allowed", "denied", "succeeded", "failed"}:
        raise RelayError("invalid remote audit outcome")
    if any(
        not _AUDIT_VALUE.fullmatch(value)
        for value in (client.id, action, workspace, target)
        if value is not None
    ):
        raise RelayError("invalid remote audit metadata")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO remote_audit(occurred_at, client_id, action, workspace, target, outcome) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (time.time(), client.id, action, workspace, target, outcome),
        )


def audit_history(store: Store, limit: int = 50, before: int | None = None) -> AuditReport:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise RelayError("audit limit must be between 1 and 1000")
    if before is not None and (type(before) is not int or not 1 <= before < 2**63):
        raise RelayError("invalid audit page cursor")
    with store.connect() as conn:
        columns = "id, occurred_at, client_id, action, workspace, target, outcome"
        predicate = " WHERE id < ?" if before is not None else ""
        parameters = (before, limit + 1) if before is not None else (limit + 1,)
        rows = conn.execute(
            f"SELECT {columns} FROM remote_audit{predicate} ORDER BY id DESC LIMIT ?", parameters
        ).fetchall()
    return AuditReport(
        entries=[AuditEntry.model_validate(dict(row)) for row in rows[:limit]],
        next_before=rows[limit - 1]["id"] if len(rows) > limit else None,
    )


def configured_clients(config: RemoteConfig) -> list[tuple[bytes, RemotePrincipal]]:
    configured: list[tuple[bytes, RemotePrincipal]] = []
    digests: set[bytes] = set()
    for name, client in config.clients.items():
        try:
            secret = os.environ.get(client.token_env, "").encode("ascii")
        except UnicodeError:
            secret = b""
        if not _SECRET.fullmatch(secret):
            raise RelayError(
                f"remote client {name} requires a 43–256 character URL-safe bearer token"
            )
        digest = hashlib.sha256(secret).digest()
        if digest in digests:
            raise RelayError("remote client bearer tokens must be distinct")
        digests.add(digest)
        configured.append(
            (
                digest,
                RemotePrincipal(
                    name, frozenset(client.workspaces), client.can_submit, client.can_cancel
                ),
            )
        )
    return configured


class RequestDenied(Exception):
    def __init__(self, status: int, reason: str) -> None:
        self.status = status
        self.reason = reason


def singleton(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes | None:
    values = [value for key, value in headers if key.lower() == name]
    if len(values) > 1:
        raise RequestDenied(400, "ambiguous request header")
    return values[0] if values else None


class RemoteTransport:
    def __init__(
        self,
        app: ASGIApp,
        config: RemoteConfig,
        store: Store | None = None,
        *,
        settings: Settings | None = None,
    ):
        self.app = app
        self.config = config
        self.publications = {}
        if settings and store and any(w.published_skills for w in settings.workspaces.values()):
            for name, policy in config.clients.items():
                if policy.can_read_skills:
                    self.publications[name] = skill_extension.catalogue(settings, policy.workspaces)
        self.hosts = config.host_allowlist()
        self.origins = frozenset(map(canonical_origin, config.allowed_origins))
        self.clients = configured_clients(config)
        self.store = store
        self.oidc = OIDCVerifier(config.oidc) if config.oidc else None

    def verify_authority(self, scope: Scope) -> None:
        headers = scope.get("headers", [])
        host = singleton(headers, b"host")
        origin = singleton(headers, b"origin")
        try:
            if host is None or canonical_authority(host.decode("ascii")) not in self.hosts:
                raise RequestDenied(421, "host is not allowed")
        except ValueError:
            raise RequestDenied(421, "host is not allowed") from None
        try:
            if origin is not None and canonical_origin(origin.decode("ascii")) not in self.origins:
                raise RequestDenied(403, "origin is not allowed")
        except ValueError:
            raise RequestDenied(403, "origin is not allowed") from None

    async def verify(self, scope: Scope) -> RemotePrincipal:
        self.verify_authority(scope)
        headers = scope.get("headers", [])
        authorization = singleton(headers, b"authorization") or b""
        scheme, _, secret = authorization.partition(b" ")
        if scheme.lower() != b"bearer":
            raise RequestDenied(401, "bearer authentication required")
        verified = None
        if _SECRET.fullmatch(secret):
            supplied = hashlib.sha256(secret).digest()
            for expected, client in self.clients:
                if hmac.compare_digest(supplied, expected):
                    verified = client
        if verified is None and self.oidc:
            identity = await self.oidc.authenticate(secret)
            if identity is not None:
                policy = identity.policy
                verified = RemotePrincipal(
                    f"oidc.{identity.alias}.{identity.owner[:32]}",
                    frozenset(policy.workspaces),
                    policy.can_submit,
                    policy.can_cancel,
                    identity.owner,
                )
        if verified is None:
            raise RequestDenied(401, "bearer authentication required")
        return verified

    async def read_body(self, receive: Receive) -> Message:
        body = bytearray()
        try:
            async with asyncio.timeout(self.config.body_timeout_s):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return message
                    chunk = message.get("body", b"")
                    if len(chunk) + len(body) > self.config.max_request_bytes:
                        raise RequestDenied(413, "request exceeds the body limit")
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        return {"type": "http.request", "body": bytes(body), "more_body": False}
        except TimeoutError:
            raise RequestDenied(408, "request body timed out") from None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        if scope["path"] in {"/livez", "/readyz"}:
            await self.health(scope, receive, send)
            return
        if self.oidc and scope["path"] in {
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        }:
            await self.resource_metadata(scope, receive, send)
            return
        skills_path = scope["path"] == "/mcp/skills" and bool(self.publications)
        if scope["path"] != "/mcp" and not skills_path:
            await Response(status_code=404, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )
            return
        try:
            principal = await self.verify(scope)
            if skills_path and (
                principal.owner is not None or principal.id not in self.publications
            ):
                audit(self.store, principal, "skills.access", outcome="denied")
                raise RequestDenied(403, "skill access not granted")
            if scope["method"] != "POST":
                raise RequestDenied(405, "this endpoint accepts POST requests")
            headers = scope.get("headers", [])
            content_type = singleton(headers, b"content-type") or b""
            if content_type.split(b";", 1)[0].strip().lower() != b"application/json":
                raise RequestDenied(415, "Content-Type must be application/json")
            length = singleton(headers, b"content-length")
            if length is not None:
                if not re.fullmatch(rb"[0-9]{1,12}", length):
                    raise RequestDenied(400, "invalid Content-Length")
                if int(length) > self.config.max_request_bytes:
                    raise RequestDenied(413, "request exceeds the body limit")
            first = await self.read_body(receive)
        except RequestDenied as rejection:
            headers = {"Cache-Control": "no-store"}
            if rejection.status == 401:
                headers["WWW-Authenticate"] = 'Bearer realm="AgentRelay"'
                if self.oidc:
                    authority = urlsplit(self.oidc.config.resource).netloc
                    resource_metadata = (
                        f"https://{authority}/.well-known/oauth-protected-resource/mcp"
                    )
                    headers["WWW-Authenticate"] += f', resource_metadata="{resource_metadata}"'
            if rejection.status == 405:
                headers["Allow"] = "POST"
            await Response(
                rejection.reason,
                status_code=rejection.status,
                headers=headers,
                media_type="text/plain",
            )(scope, receive, send)
            return
        if first is not None and first["type"] == "http.disconnect":
            return

        if skills_path:
            status, payload, label = skill_extension.dispatch(
                first["body"], self.publications[principal.id], scope.get("headers", [])
            )
            audit(
                self.store,
                principal,
                "skills." + label,
                outcome="allowed" if status < 300 else "denied",
            )
            response = (
                JSONResponse(payload, status_code=status)
                if payload
                else Response(status_code=status)
            )
            response.headers["Cache-Control"] = "private, no-store"
            await response(scope, receive, send)
            return

        async def replay() -> Message:
            nonlocal first
            if first is not None:
                message, first = first, None
                return message
            return await receive()

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers.append((b"cache-control", b"no-store"))
            await send(message)

        # Downstream tools receive an identity through the context, never the bearer token.
        downstream = {
            **scope,
            "headers": [
                (key, value)
                for key, value in scope.get("headers", [])
                if key.lower() != b"authorization"
            ],
        }
        context = _CLIENT.set(principal)
        try:
            await self.app(downstream, replay, no_store)
        finally:
            _CLIENT.reset(context)

    async def resource_metadata(self, scope: Scope, receive: Receive, send: Send) -> None:
        assert self.oidc is not None
        headers = {"Cache-Control": "no-store"}
        try:
            self.verify_authority(scope)
            if scope["method"] != "GET":
                headers["Allow"] = "GET"
                raise RequestDenied(405, "metadata accepts GET")
        except RequestDenied as rejection:
            await Response(status_code=rejection.status, headers=headers)(scope, receive, send)
            return
        await JSONResponse(
            {
                "resource": self.oidc.config.resource,
                "authorization_servers": [self.oidc.config.issuer],
                "bearer_methods_supported": ["header"],
                "scopes_supported": [self.oidc.config.scope],
            },
            headers=headers,
        )(scope, receive, send)

    async def health(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {"Cache-Control": "no-store"}
        try:
            self.verify_authority(scope)
            if scope["method"] not in {"GET", "HEAD"}:
                raise RequestDenied(405, "health checks accept GET and HEAD")
        except RequestDenied as rejection:
            if rejection.status == 405:
                headers["Allow"] = "GET, HEAD"
            await Response(status_code=rejection.status, headers=headers)(scope, receive, send)
            return
        checks = {"listener": True}
        if scope["path"] == "/readyz":
            try:
                checks.update(
                    await asyncio.to_thread(
                        self.store.readiness,
                        self.config.worker_timeout_s,
                        self.config.ready_max_queue_age_s,
                    )
                    if self.store
                    else {"database": False}
                )
            except (OSError, sqlite3.Error):
                checks["database"] = False
        status = 200 if all(checks.values()) else 503
        response = (
            Response(status_code=status, headers=headers)
            if scope["method"] == "HEAD"
            else JSONResponse(checks, status_code=status, headers=headers)
        )
        await response(scope, receive, send)


def create_remote_app(
    server: FastMCP,
    config: RemoteConfig,
    store: Store | None = None,
    *,
    settings: Settings | None = None,
) -> RemoteTransport:
    if store is not None:
        with store.connect() as conn:
            conn.execute("SELECT id FROM remote_audit LIMIT 0")
    server.settings.debug = False
    server.settings.stateless_http = True
    server.settings.json_response = not config.stream_progress
    server.settings.streamable_http_path = "/mcp"
    server.settings.max_request_body_size = config.max_request_bytes
    # The outer transport already validates all authority and origin headers.
    server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
    return RemoteTransport(server.streamable_http_app(), config, store, settings=settings)


def run_remote(
    server: FastMCP,
    config: RemoteConfig,
    store: Store | None = None,
    *,
    settings: Settings | None = None,
) -> None:
    uvicorn.run(
        create_remote_app(server, config, store, settings=settings),
        host=config.host,
        port=config.port,
        ssl_certfile=config.tls_cert,
        ssl_keyfile=config.tls_key,
        proxy_headers=False,
        access_log=False,
        log_level="warning",
        server_header=False,
        ws="none",
        http="h11",
        workers=1,
        lifespan="on",
        limit_concurrency=config.concurrency,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=30,
    )
