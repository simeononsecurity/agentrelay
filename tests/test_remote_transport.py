import asyncio
import secrets

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ValidationError

from agentrelay.domain import RelayError
from agentrelay.remote import AUDIT_SCHEMA, audit, audit_history, create_remote_app, current_client
from agentrelay.remote_config import RemoteConfig
from agentrelay.store import Store

BASE = "http://127.0.0.1:8765"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "tests", "version": "1"},
    },
}


@pytest.fixture
def listeners(monkeypatch, tmp_path):
    token_a, token_b = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    monkeypatch.setenv("AGENTRELAY_REMOTE_ONE", token_a)
    monkeypatch.setenv("AGENTRELAY_REMOTE_TWO", token_b)
    settings = RemoteConfig(
        max_request_bytes=1024,
        clients={
            "one": {
                "token_env": "AGENTRELAY_REMOTE_ONE",
                "workspaces": ["demo"],
                "can_submit": True,
            },
            "two": {
                "token_env": "AGENTRELAY_REMOTE_TWO",
                "workspaces": ["public"],
                "can_cancel": True,
            },
        },
    )
    store = Store(tmp_path / "state")
    with store.connect() as conn:
        for statement in AUDIT_SCHEMA:
            conn.execute(statement)
    return settings, store, token_a, token_b


def test_streamable_http_preserves_client_context_and_local_audit(listeners):
    settings, store, token_a, token_b = listeners
    server = FastMCP("AgentRelay test")

    class Identity(BaseModel):
        id: str
        workspaces: list[str]
        can_submit: bool
        can_cancel: bool

    @server.tool()
    async def identified() -> Identity:
        principal = current_client()
        assert principal is not None
        await asyncio.sleep(0)
        audit(store, principal, "identified", workspace=sorted(principal.workspaces)[0])
        return Identity(
            id=principal.id,
            workspaces=sorted(principal.workspaces),
            can_submit=principal.can_submit,
            can_cancel=principal.can_cancel,
        )

    @server.tool()
    def sync_identity() -> str:
        # Synchronous FastMCP tools retain the same authenticated context.
        principal = current_client()
        assert principal is not None
        return principal.id

    async def execute():
        app = create_remote_app(server, settings)
        transport = httpx.ASGITransport(app=app)

        async def caller(secret):
            async with (
                httpx.AsyncClient(
                    transport=transport,
                    headers={"Authorization": f"Bearer {secret}"},
                ) as http_client,
                streamable_http_client(f"{BASE}/mcp", http_client=http_client) as streams,
            ):
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    assert {tool.name for tool in (await session.list_tools()).tools} == {
                        "identified",
                        "sync_identity",
                    }
                    result = await session.call_tool("identified", {})
                    assert not result.isError
                    assert result.structuredContent is not None
                    sync = await session.call_tool("sync_identity", {})
                    assert not sync.isError
                    assert sync.structuredContent == {"result": result.structuredContent["id"]}
                    return result.structuredContent

        async with server.session_manager.run():
            results = await asyncio.gather(caller(token_a), caller(token_b))

        assert results == [
            {"id": "one", "workspaces": ["demo"], "can_submit": True, "can_cancel": False},
            {"id": "two", "workspaces": ["public"], "can_submit": False, "can_cancel": True},
        ]
        assert current_client() is None

    asyncio.run(execute())
    page = audit_history(store, limit=1)
    assert page.next_before is not None
    other = audit_history(store, limit=1, before=page.next_before)
    assert {page.entries[0].client_id, other.entries[0].client_id} == {"one", "two"}
    assert other.next_before is None
    assert token_a not in page.model_dump_json() and token_b not in other.model_dump_json()


def test_remote_rejects_bad_credentials_authority_origin_and_body(listeners):
    settings, _, token_a, _ = listeners
    server = FastMCP("AgentRelay test")

    async def execute():
        app = create_remote_app(server, settings)
        transport = httpx.ASGITransport(app=app)
        authorized = {"Authorization": f"Bearer {token_a}"}

        async with (
            server.session_manager.run(),
            httpx.AsyncClient(transport=transport, base_url=BASE) as client,
        ):
            response = await client.post("/mcp", json=INITIALIZE)
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"].startswith("Bearer")
            wrong = await client.post(
                "/mcp",
                json=INITIALIZE,
                headers={"Authorization": f"Bearer {secrets.token_urlsafe(32)}"},
            )
            assert wrong.status_code == 401
            for extra, code in [
                ({"Host": "attacker.example", "X-Forwarded-Host": "127.0.0.1:8765"}, 421),
                ({"Origin": "https://attacker.example"}, 403),
                ({"Origin": "null"}, 403),
            ]:
                response = await client.post(
                    "/mcp",
                    json=INITIALIZE,
                    headers={**authorized, **extra},
                )
                assert response.status_code == code
                assert token_a not in response.text
            duplicate = await client.post(
                "/mcp",
                json=INITIALIZE,
                headers=list(authorized.items()) + [("Authorization", f"Bearer {token_a}")],
            )
            assert duplicate.status_code == 400
            unsafe_media = await client.post(
                "/mcp",
                content="",
                headers={**authorized, "Content-Type": token_a},
            )
            assert unsafe_media.status_code == 415
            assert token_a not in unsafe_media.text
            large = await client.post("/mcp", json={"data": "x" * 1400}, headers=authorized)
            assert large.status_code == 413

            async def chunked():
                yield b"x" * 800
                yield b"x" * 800

            large_stream = await client.post(
                "/mcp",
                content=chunked(),
                headers={**authorized, "Content-Type": "application/json"},
            )
            assert large_stream.status_code == 413
            stream = await client.get("/mcp", headers=authorized)
            assert stream.status_code == 405
            assert stream.headers["Allow"] == "POST"

    asyncio.run(execute())


def test_remote_startup_rejects_non_tls_binds_and_duplicate_tokens(listeners, monkeypatch):
    settings, _, token_a, _ = listeners
    with pytest.raises(ValidationError, match="non-loopback"):
        RemoteConfig(host="0.0.0.0", clients=settings.clients)
    with pytest.raises(ValidationError, match="both tls"):
        RemoteConfig(tls_cert="cert.pem", clients=settings.clients)
    monkeypatch.setenv("AGENTRELAY_REMOTE_TWO", token_a)
    with pytest.raises(RelayError, match="must be distinct"):
        create_remote_app(FastMCP("AgentRelay test"), settings)


def test_remote_body_deadline_precedes_mcp_dispatch(listeners):
    settings, _, token_a, _ = listeners
    settings = settings.model_copy(update={"body_timeout_s": 1})
    server = FastMCP("AgentRelay test")
    app = create_remote_app(server, settings)

    async def execute():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            response = await client.post(
                "/mcp",
                content=stalled_content(),
                headers={
                    "Authorization": f"Bearer {token_a}",
                    "Content-Type": "application/json",
                },
            )
            assert response.status_code == 408

    async def stalled_content():
        yield b"{"
        await asyncio.sleep(10)
        pytest.fail("middleware did not stop reading after its deadline")

    asyncio.run(execute())
