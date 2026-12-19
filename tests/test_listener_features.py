import asyncio
import json
import secrets
import socket
import sqlite3
import time
from contextlib import asynccontextmanager

import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_integration import completion, run_git

from agentrelay.config import Settings
from agentrelay.domain import JobRequest
from agentrelay.mcp_server import create_server
from agentrelay.remote import audit_history, create_remote_app
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker

TOKEN_ENV = "LISTENER_TEST_BEARER"
ISSUER = "https://issuer.example.test"
RESOURCE = "https://relay.example.test/mcp"


def listener(tmp_path, monkeypatch, **remote_overrides):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    (repo / "data.txt").write_text("fixture")
    run_git(repo, "add", "data.txt")
    run_git(
        repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "test"
    )
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv(TOKEN_ENV, token)
    settings = Settings(
        endpoints={"fixture": {"base_url": "https://provider.test/v1", "models": {"fixture": {}}}},
        workspaces={"demo": {"path": str(repo), "endpoints": ["fixture"], "include": ["data.txt"]}},
        remote={
            "clients": {
                "legacy": {"token_env": TOKEN_ENV, "workspaces": ["demo"], "can_submit": True}
            },
            **remote_overrides,
        },
    )
    return Relay(settings, Store(tmp_path / "state")), token


@asynccontextmanager
async def connect(http, url, token):
    http.headers["Authorization"] = f"Bearer {token}"
    async with streamable_http_client(url, http_client=http) as parts:
        async with ClientSession(parts[0], parts[1]) as session:
            await session.initialize()
            yield session


def test_health_checks_worker_queue_and_database(tmp_path, monkeypatch):
    relay, _ = listener(tmp_path, monkeypatch, ready_max_queue_age_s=1)
    app = create_remote_app(create_server(relay, remote=True), relay.settings.remote, relay.store)

    async def verify():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            denied = await client.get("/livez", headers={"Host": "invalid.test"})
            assert denied.status_code == 421
            assert (await client.get("/livez")).json() == {"listener": True}
            result = await client.get("/readyz")
            assert result.status_code == 503
            assert result.json() == {
                "listener": True,
                "database": True,
                "worker": False,
                "queue": True,
            }
            relay.store.heartbeat("test")
            assert (await client.get("/readyz")).status_code == 200
            assert (await client.post("/mcp", json={})).status_code == 401

    async def verify_failures():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            with relay.store.connect() as conn:
                conn.execute("UPDATE worker_heartbeats SET seen_at = 0")
            assert (await client.get("/readyz")).status_code == 503
            relay.store.heartbeat("test")
            job = await relay.submit(JobRequest(task="Test queue.", workspace="demo"))
            with relay.store.connect() as conn:
                conn.execute("UPDATE jobs SET submitted_at = 0 WHERE id = ?", (job.id,))
            result = await client.get("/readyz")
            assert result.status_code == 503 and not result.json()["queue"]

            def unavailable(*_):
                raise sqlite3.DatabaseError("fixture failure")

            monkeypatch.setattr(relay.store, "readiness", unavailable)
            result = await client.get("/readyz")
            assert result.status_code == 503 and not result.json()["database"]
            assert (await client.head("/livez")).status_code == 200

    asyncio.run(verify())
    asyncio.run(verify_failures())


def test_streamable_http_watch_reports_live_transitions(tmp_path, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        relay, token = listener(tmp_path, monkeypatch, port=port, stream_progress=True)
        app = create_remote_app(
            create_server(relay, remote=True, canonical_only=True),
            relay.settings.remote,
            relay.store,
        )

        async def verify():
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            while not server.started:
                await asyncio.sleep(0.01)
            stop, release = asyncio.Event(), asyncio.Event()
            worker = None
            events = []

            async def provider(_):
                await release.wait()
                return completion("done")

            async def progress(sequence, _total, message):
                nonlocal worker
                update = json.loads(message)
                events.append((sequence, update))
                if update["status"] == "queued" and worker is None:
                    worker = asyncio.create_task(
                        Worker(relay).run(stop, httpx.MockTransport(provider))
                    )
                if update["status"] == "running":
                    release.set()

            try:
                async with httpx.AsyncClient(trust_env=False, timeout=12) as http:
                    async with connect(http, url, token) as session:
                        names = {tool.name for tool in (await session.list_tools()).tools}
                        assert "submit_workspace_job" in names and "run_agent" not in names
                        submitted = await session.call_tool(
                            "submit_workspace_job", {"task": "Report done.", "workspace": "demo"}
                        )
                        assert not submitted.isError
                        watched = await session.call_tool(
                            "watch_job",
                            {"job_id": submitted.structuredContent["id"], "timeout_s": 9},
                            progress_callback=progress,
                        )
                        assert not watched.isError
                        assert watched.structuredContent["result"] == "done"
                        assert [i for i, _ in events] == [0, 1, 2]
                        assert [value["status"] for _, value in events] == [
                            "queued",
                            "running",
                            "succeeded",
                        ]
                        assert events[0][1]["queue_position"] == 1
                        assert events[1][1]["model"] == "fixture"
                        polled = await session.call_tool(
                            "get_job_progress", {"job_id": submitted.structuredContent["id"]}
                        )
                        assert polled.structuredContent == events[-1][1]
            finally:
                stop.set()
                release.set()
                if worker is not None:
                    await worker
                server.should_exit = True
                await serving

        asyncio.run(asyncio.wait_for(verify(), 18))


def test_oidc_job_and_batch_ownership(tmp_path, monkeypatch):
    relay, legacy = listener(
        tmp_path,
        monkeypatch,
        allowed_hosts=["relay.example.test"],
        oidc={
            "issuer": ISSUER,
            "jwks_url": f"{ISSUER}/keys",
            "resource": RESOURCE,
            "users": {
                name: {
                    "subject": f"id-{name}",
                    "workspaces": ["demo"],
                    "can_submit": True,
                    "can_cancel": True,
                }
                for name in ("alice", "bob")
            },
        },
    )
    server = create_server(relay, remote=True)
    app = create_remote_app(server, relay.settings.remote, relay.store)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    untrusted_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": "test-key"}
    encryption_jwk = {
        **jwt.algorithms.RSAAlgorithm.to_jwk(untrusted_key.public_key(), as_dict=True),
        "kid": "encryption-only",
        "key_ops": ["encrypt"],
    }
    keys = [jwk, encryption_jwk]
    key_requests = []
    http_client = httpx.AsyncClient

    def serve_keys(request):
        assert request.method == "GET" and str(request.url) == f"{ISSUER}/keys"
        key_requests.append(str(request.url))
        return httpx.Response(200, json={"keys": keys})

    def mock_oidc_http_client(**kwargs):
        if kwargs.get("follow_redirects") is False and "transport" not in kwargs:
            kwargs["transport"] = httpx.MockTransport(serve_keys)
        return http_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_oidc_http_client)

    def token(name, *, signing_key=key, kid="test-key", **changes):
        now = int(time.time())
        claims = {
            "sub": f"id-{name}",
            "iss": ISSUER,
            "aud": RESOURCE,
            "scope": "agentrelay:jobs",
            "iat": now,
            "exp": now + 60,
            **changes,
        }
        return jwt.encode(
            claims, signing_key, algorithm="RS256", headers={"kid": kid, "typ": "at+jwt"}
        )

    async def verify():
        async with (
            server.session_manager.run(),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http,
        ):
            metadata = await http.get(
                "https://relay.example.test/.well-known/oauth-protected-resource/mcp"
            )
            assert metadata.status_code == 200
            assert metadata.json()["resource"] == RESOURCE
            for invalid in (
                token("alice", aud=ISSUER),
                token("alice", scope="openid"),
                token("mallory"),
                token("alice", iss=RESOURCE),
                token("alice", exp=0),
                token("alice", signing_key=untrusted_key),
                token("alice", kid="encryption-only", signing_key=untrusted_key),
            ):
                denied = await http.post(
                    RESOURCE, headers={"Authorization": f"Bearer {invalid}"}, json={}
                )
                assert denied.status_code == 401
                assert "resource_metadata=" in denied.headers["WWW-Authenticate"]
            args = {"workspace": "demo", "task": "Unique job.", "request_id": "same-request"}
            async with connect(http, RESOURCE, token("alice")) as alice:
                first = await alice.call_tool("submit_workspace_job", args)
                assert not first.isError
                job_id = first.structuredContent["id"]
                batch = await alice.call_tool(
                    "submit_job_batch",
                    {
                        "workspace": "demo",
                        "request_id": "same-request",
                        "items": [
                            {"task": task, "mode": "inspect"} for task in ("First", "Second")
                        ],
                    },
                )
                assert not batch.isError
                batch_id = batch.structuredContent["id"]
                batch_jobs = [row["id"] for row in batch.structuredContent["jobs"]]
                lookup = {"workspace": "demo", "request_id": "same-request"}
                recovered = await alice.call_tool("find_submission", lookup)
                assert recovered.structuredContent == {"job_id": job_id, "batch_id": batch_id}
                assert not (await alice.call_tool("get_job_progress", {"job_id": job_id})).isError
            for other in (legacy, token("bob")):
                async with connect(http, RESOURCE, other) as caller:
                    empty = await caller.call_tool("find_submission", lookup)
                    assert empty.structuredContent == {"job_id": None, "batch_id": None}
                    own = await caller.call_tool("submit_workspace_job", args)
                    assert not own.isError and own.structuredContent["id"] != job_id
                    found = await caller.call_tool("find_submission", lookup)
                    assert found.structuredContent == {
                        "job_id": own.structuredContent["id"],
                        "batch_id": None,
                    }
                    own_progress = await caller.call_tool(
                        "get_job_progress", {"job_id": own.structuredContent["id"]}
                    )
                    assert own_progress.structuredContent["queue_position"] == 1
                    for tool in (
                        "get_job_progress",
                        "get_job_status",
                        "get_job_patch",
                        "watch_job",
                        "cancel_agent_job",
                    ):
                        denied = await caller.call_tool(tool, {"job_id": job_id})
                        assert denied.isError and "not authorized" in denied.content[0].text
                    assert (
                        await caller.call_tool("get_job_batch_status", {"batch_id": batch_id})
                    ).isError
                    combined = await caller.call_tool(
                        "submit_combined_patch_verification",
                        {"workspace": "demo", "job_ids": batch_jobs},
                    )
                    assert combined.isError and "not authorized" in combined.content[0].text
                    assert (await caller.call_tool("list_recent_jobs", {"before": job_id})).isError
                    listed = await caller.call_tool("list_recent_jobs", {})
                    assert [row["id"] for row in listed.structuredContent["jobs"]] == [
                        own.structuredContent["id"]
                    ]
            async with connect(http, RESOURCE, token("alice")) as alice:
                same = await alice.call_tool("submit_workspace_job", args)
                assert same.structuredContent["id"] == job_id
                can_read = await alice.call_tool("get_job_batch_status", {"batch_id": batch_id})
                assert not can_read.isError
            assert len(key_requests) == 1
            keys[:] = [
                {
                    **jwt.algorithms.RSAAlgorithm.to_jwk(untrusted_key.public_key(), as_dict=True),
                    "kid": "new-key",
                    "key_ops": ["verify"],
                }
            ]
            app.oidc.refresh_after = 0
            rotated = token("alice", kid="new-key", signing_key=untrusted_key)
            async with connect(http, RESOURCE, rotated) as alice:
                status = await alice.call_tool("get_job_status", {"job_id": job_id})
                assert not status.isError
            assert len(key_requests) == 2

    asyncio.run(verify())
    entries = audit_history(relay.store).entries
    assert any(
        item.client_id.startswith("oidc.alice.") and item.outcome == "allowed" for item in entries
    )
    assert any(
        item.client_id.startswith("oidc.bob.") and item.outcome == "denied" for item in entries
    )
