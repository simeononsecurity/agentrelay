"""Opt-in smoke test for the authenticated service image and a separate worker."""

import asyncio
import hashlib
import json
import os
import secrets
import ssl
import subprocess
from contextlib import contextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_integration import call, completion, run_git

from agentrelay.config import load_settings
from agentrelay.service import Relay
from agentrelay.skill_files import load_skill
from agentrelay.store import Store
from agentrelay.worker import Worker

IMAGE = os.environ.get("AGENTRELAY_MCP_SMOKE_IMAGE")
AUTHORITY = "agentrelay.test:8765"
TOKEN_ENV = "AGENTRELAY_SMOKE_TOKEN"
MARKER = "container-queue-verified"

pytestmark = pytest.mark.skipif(not IMAGE, reason="requires the local MCP service image")


@contextmanager
def running_mcp(config_dir, state, repo):
    command = [
        "docker",
        "run",
        "--detach",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--publish",
        "127.0.0.1::8765",
        "--env",
        TOKEN_ENV,
        "--mount",
        f"type=bind,src={config_dir},dst=/etc/agentrelay,readonly",
        "--mount",
        f"type=bind,src={state},dst={state}",
        "--mount",
        f"type=bind,src={repo},dst={repo},readonly",
        IMAGE,
    ]
    container = subprocess.check_output(command, text=True, timeout=30).strip()
    try:
        address = subprocess.check_output(
            ["docker", "port", container, "8765/tcp"], text=True, timeout=10
        ).strip()
        yield f"https://{address}/mcp"
    except Exception:
        subprocess.run(["docker", "logs", container], check=False, timeout=10)
        raise
    finally:
        subprocess.run(["docker", "rm", "--force", container], check=True, timeout=20)


def test_container_auth_and_worker_queue(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "--quiet")
    (repo / "marker.txt").write_text(MARKER)
    run_git(repo, "add", "marker.txt")
    run_git(
        repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "test"
    )
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    state = tmp_path / "state"
    relay_store = Store(state)

    cert = config_dir / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=agentrelay.test",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(config_dir / "key.pem"),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    config = config_dir / "agentrelay.toml"
    config.write_text(f"""
state_dir = {json.dumps(str(state))}

[endpoints.test]
base_url = "https://provider.invalid/v1"
[endpoints.test.models.fixture]

[profiles.checker]
role = "architect"

[workspaces.demo]
profiles = ["checker"]
skills.checker = ["code-review"]
published_skills.code-review = "{load_skill("code-review", None).version}"
path = {json.dumps(str(repo))}
endpoints = ["test"]
include = ["marker.txt"]

[remote]
host = "0.0.0.0"
port = 8765
tls_cert = "cert.pem"
tls_key = "key.pem"
allowed_hosts = ["{AUTHORITY}"]

[remote.clients.test]
token_env = "{TOKEN_ENV}"
workspaces = ["demo"]
can_submit = true
can_read_skills = true
""")
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv(TOKEN_ENV, token)
    relay = Relay(load_settings(config), relay_store)

    def provider(request):
        body = json.loads(request.content)
        messages = body["messages"]
        assert "Prioritize concrete defects" in messages[0]["content"]
        if messages[-1]["role"] == "tool":
            assert MARKER in messages[-1]["content"]
            return completion(MARKER)
        assert {tool["function"]["name"] for tool in body["tools"]} == {"read_file", "list_files"}
        return completion(None, [call("read-marker", "read_file", path="marker.txt")])

    async def verify(url):
        base = url.removesuffix("/mcp")
        tls = ssl.create_default_context(cafile=str(cert))
        async with httpx.AsyncClient(
            verify=tls, trust_env=False, headers={"Host": AUTHORITY}, timeout=15
        ) as client:
            for attempt in range(40):
                try:
                    anonymous = await client.post(url, json={})
                except (httpx.ConnectError, httpx.RemoteProtocolError):
                    if attempt == 39:
                        raise
                    await asyncio.sleep(0.25)
                    continue
                assert anonymous.status_code == 401
                assert anonymous.headers["WWW-Authenticate"].startswith("Bearer ")
                break
            assert (await client.get(base + "/livez")).status_code == 200
            assert (await client.get(base + "/readyz")).status_code == 503
            bearer = {"Authorization": f"Bearer {token}"}
            wrong_host = await client.post(url, json={}, headers={**bearer, "Host": "invalid.test"})
            assert wrong_host.status_code == 421
            client.headers.update(bearer)

            async def skill_rpc(method, **params):
                version = "2026-07-28"
                headers = {
                    "MCP-Protocol-Version": version,
                    "Mcp-Method": method,
                    "Accept": "application/json, text/event-stream",
                }
                if method == "resources/read":
                    headers["Mcp-Name"] = params["uri"]
                params["_meta"] = {
                    "io.modelcontextprotocol/protocolVersion": version,
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
                response = await client.post(
                    url + "/skills",
                    headers=headers,
                    json=dict(jsonrpc="2.0", method=method, params=params, id=method),
                )
                response.raise_for_status()
                return response.json()["result"]

            discover = await skill_rpc("server/discover")
            assert "io.modelcontextprotocol/skills" in discover["capabilities"]["extensions"]
            (entry,) = (await skill_rpc("skills/list"))["skills"]
            uri = entry["uri"]
            assert entry == (await skill_rpc("skills/get", uri=uri))["skill"]
            (doc,) = (await skill_rpc("resources/read", uri=uri))["contents"]
            raw = doc["text"].encode()
            assert raw == relay.settings.skill("code-review").raw
            assert entry["resources"] == [
                dict(uri=uri, size=len(raw), digest="sha256:" + hashlib.sha256(raw).hexdigest())
            ]
            async with streamable_http_client(url, http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    workspaces = await session.call_tool("list_allowed_workspaces", {})
                    assert not workspaces.isError
                    assert [row["name"] for row in workspaces.structuredContent["result"]] == [
                        "demo"
                    ]
                    assert workspaces.structuredContent["result"][0]["commit"] == commit
                    available = await session.call_tool(
                        "list_available_skills", {"workspace": "demo", "profile": "checker"}
                    )
                    assert not available.isError
                    assert available.structuredContent["result"][0]["name"] == "code-review"
                    queued = await session.call_tool(
                        "submit_workspace_job",
                        {
                            "task": "Read marker.txt.",
                            "workspace": "demo",
                            "mode": "inspect",
                            "assignment": {"profile": "checker", "skills": ["code-review"]},
                        },
                    )
                    assert not queued.isError, queued.content
                    assert queued.structuredContent["commit"] == commit
                    job_id = queued.structuredContent["id"]
                    assert relay_store.job(job_id).status == "queued"
                    stop = asyncio.Event()
                    worker = asyncio.create_task(
                        Worker(relay).run(stop, httpx.MockTransport(provider))
                    )
                    try:
                        finished = await session.call_tool(
                            "wait_for_job", {"job_id": job_id, "timeout_s": 8}
                        )
                        assert not finished.isError, finished.content
                        result = finished.structuredContent
                        assert result["status"] == "succeeded", result["error"]
                        assert result["result"] == MARKER
                        assert result["usage"]["requests"] == 2
                        assert (await client.get(base + "/readyz")).status_code == 200
                    finally:
                        stop.set()
                        await worker

    with running_mcp(config_dir, state, repo) as url:
        asyncio.run(asyncio.wait_for(verify(url), 35))
