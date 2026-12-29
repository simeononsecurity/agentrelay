import asyncio
import json
import socket

import httpx
import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from test_integration import call, completion
from test_profiles import configuration, execute, job

from agentrelay import USER_AGENT, __version__, tool_access
from agentrelay.config import Settings
from agentrelay.domain import JobRequest, RelayError, ToolRequest
from agentrelay.mcp_server import create_server
from agentrelay.remote import RemotePrincipal, audit_history
from agentrelay.service import Relay
from agentrelay.store import Store


def settings(tmp_path):
    data = configuration(tmp_path)
    data["mcp_servers"] = {"docs": {"url": "https://docs.example.invalid/mcp"}}
    data["mcp_tools"] = {
        "read_docs": {
            "server": "docs",
            "name": "lookup",
            "description": "Look up public documentation",
            "bindings": {"queryText": "topic"},
            "constants": {"numResults": 2},
        },
        "source": {
            "server": "docs",
            "name": "fetch",
            "description": "Read a public page",
            "bindings": {"url": "page"},
        },
        "other": {
            "server": "docs",
            "name": "other",
            "description": "Other reference",
            "bindings": {"query": "topic"},
        },
    }
    data["workspaces"]["general"].update(
        endpoints=["alpha", "beta"],
        mcp={
            "profiles": {"reasoner": ["read_docs", "source", "other"], "researcher": ["read_docs"]},
            "models": {"alpha": ["fixture"]},
            "max_calls": 1,
        },
    )
    return data


@pytest.fixture
def relay(tmp_path):
    return Relay(Settings.model_validate(settings(tmp_path)), Store(tmp_path / "state"))


@pytest.mark.parametrize(
    "bad", ["http", "url_key", "alias", "mixed", "route", "loop", "credential", "tool"]
)
def test_invalid_policies(tmp_path, bad):
    data = settings(tmp_path)
    server = data["mcp_servers"]["docs"]
    profile = data["workspaces"]["general"]["mcp"]
    if bad == "http":
        server["url"] = "http://example.org/mcp"
    if bad == "url_key":
        server["url"] = "https://example.org/mcp?token=example"
    if bad == "alias":
        profile["profiles"]["reasoner"].append("missing")
    if bad == "mixed":
        data["mcp_tools"]["source"]["visibility"] = "private"
    if bad == "route":
        profile["models"] = {"beta": ["other"]}
    if bad == "loop":
        data["mcp_tools"]["source"]["name"] = "gateway_submit_profile_job"
    if bad == "credential":
        server["token_env"] = data["endpoints"]["alpha"]["key_env"] = "SAME_KEY"
    if bad == "tool":
        data["endpoints"]["alpha"]["models"]["fixture"]["tools"] = False
    with pytest.raises(ValueError):
        Settings.model_validate(data)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://127.0.0.1",
        "https://[::1]/",
        "https://name@example.org",
        "file:///etc/hosts",
        "https://localhost",
    ],
)
def test_public_urls_only(relay, url):
    with pytest.raises(RelayError):
        asyncio.run(relay.submit(job(mcp={"inputs": {"page": url}})))


def test_scope_and_explicit_narrowing(relay):
    request = job(mcp={"inputs": {"topic": "example"}})
    assert [r.endpoint for r in relay.routes(request.model_copy(update={"endpoint": None}))] == [
        "alpha"
    ]
    assert not relay.routes(request.model_copy(update={"endpoint": "beta"}))
    for bad in [
        job("reviewer", review_text="x", mcp={"inputs": {"topic": "sample"}}),
        job(mcp={"inputs": {"topic": "x"}, "tools": ["source"]}),
        job(mcp={"inputs": {"topic": "x", "extra": "data"}}),
        job(mcp={"inputs": {"topic": "x"}, "tools": ["missing"]}),
    ]:
        with pytest.raises(RelayError):
            asyncio.run(relay.submit(bad))
    assert not relay.store.pending()
    assert [
        t.name
        for t in tool_access.resolve(
            relay.settings, "general", "reasoner", ToolRequest(inputs={"topic": "example"})
        )
    ] == ["read_docs", "other"]
    assert not tool_access.catalog(relay.settings, "general", "reviewer")
    assert "mcp" not in job().assignment.model_dump()


def test_remote_authorization_dynamic_and_audit(relay, monkeypatch):
    server = create_server(relay, remote=True)
    client = RemotePrincipal("one", frozenset({"general"}), True, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: client)
    calls = []

    async def lookup(config, tool, inputs, limit):
        calls.append((tool.name, inputs))
        return "sample-result"

    monkeypatch.setattr(tool_access, "remote_call", lookup)

    def provider(req):
        data = json.loads(req.content)
        messages = data["messages"]
        allowed = [item["function"]["name"] for item in data.get("tools", [])]
        if len(messages) == 2:
            assert allowed == ["request_tool_access"]
            return completion("", [call("1", "request_tool_access", tool="read_docs")])
        if len(messages) == 4:
            assert allowed == ["read_docs"]
            return completion(
                "",
                [
                    call("2", "read_docs", query="PRIVATE_DRAFT"),
                    call("3", "not_granted"),
                    call("4", "read_docs"),
                    call("5", "read_docs"),
                ],
            )
        assert not allowed and "sample-result" in str(messages)
        return completion("done")

    async def verify():
        nonlocal client
        scope = {"workspace": "general", "profile": "reasoner"}
        policy = {"inputs": {"topic": "safe-query"}, "dynamic": True, "tools": ["read_docs"]}
        _, grant = await server.call_tool("get_tool_permissions", scope)
        assert grant["max_calls"] == 1 and grant["models"] == {"alpha": ["fixture"]}
        _, preview = await server.call_tool("request_tool_access", {**scope, "mcp": policy})
        assert [x["name"] for x in preview["result"]] == ["read_docs"]
        args = {
            "workspace": "general",
            "task": "PRIVATE_DRAFT",
            "request_id": "test-access",
            "assignment": {"profile": "reasoner", "mcp": policy},
        }
        _, first = await server.call_tool("submit_tool_enabled_job", args)
        _, again = await server.call_tool("submit_profile_job", args)
        assert first["id"] == again["id"]
        saved = relay.store.job(first["id"])
        result = await execute(relay, saved, provider)
        assert result.result == "done", result.error
        assert calls == [("lookup", {"topic": "safe-query"})]
        _, detail = await server.call_tool("get_job_status", {"job_id": result.id})
        assert [x["outcome"] for x in detail["tool_history"]] == [
            "allowed",
            "denied",
            "denied",
            "succeeded",
            "denied",
        ]
        _, report = await server.call_tool("get_tool_usage_report", {"workspace": "general"})
        assert sum(x["count"] for x in report["result"]) == 5
        audit = audit_history(relay.store, 100).model_dump_json()
        for secret in ("PRIVATE_DRAFT", "safe-query", "sample-result", "not_granted"):
            assert secret not in audit
        client = RemotePrincipal("two", frozenset({"general"}), False, False)
        for tool, params in [
            ("submit_tool_enabled_job", args),
            ("get_job_tool_history", {"job_id": result.id}),
            ("list_available_tools", scope),
        ]:
            with pytest.raises(ToolError, match="authorized"):
                await server.call_tool(tool, params)
        _, report = await server.call_tool("get_tool_usage_report", {"workspace": "general"})
        assert report["result"] == []

    asyncio.run(verify())


def test_counts_projection():
    summary = "Private devices: 3 total, 2 online, 1 offline.\nPRIVATE_DATA"
    assert json.loads(tool_access.counts(summary)) == {"total": 3, "online": 2, "offline": 1}
    for bad in ["PRIVATE_DATA", summary.replace("2 online", "3 online"), "invalid\n" + summary]:
        with pytest.raises(RelayError):
            tool_access.counts(bad)


def test_streamable_downstream(tmp_path):
    downstream = FastMCP("fixture", stateless_http=True, json_response=True)
    seen = []

    @downstream.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def lookup(queryText: str, numResults: int) -> str:
        if queryText == "bad":
            raise ValueError("Invalid API key: PRIVATE")
        seen.append((queryText, numResults))
        return "Public record\n" + "X" * 5000

    @downstream.tool(annotations=ToolAnnotations(readOnlyHint=False))
    def other(query: str) -> str:
        seen.append(query)
        return "never"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        data = settings(tmp_path)
        data["mcp_servers"]["docs"]["url"] = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))

        def provider(req):
            body = json.loads(req.content)
            if len(body["messages"]) == 2:
                return completion("", [call("1", "read_docs")])
            assert "Public record" in body["messages"][-1]["content"]
            return completion("ok")

        async def verify():
            inner = downstream.streamable_http_app()
            agents = []

            async def app(scope, receive, send):
                if scope["type"] == "http":
                    agents.append(dict(scope["headers"]).get(b"user-agent"))
                await inner(scope, receive, send)

            server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        await asyncio.sleep(0.01)
                submitted = await relay.submit(
                    job("researcher", mcp={"inputs": {"topic": "public"}})
                )
                result = await execute(relay, submitted, provider)
                assert result.result == "ok", result.error
                assert tool_access.history(relay.store, result.id)[0].outcome == "succeeded"
                config = relay.settings.mcp_servers["docs"]
                grant = relay.settings.mcp_tools["read_docs"]
                assert (
                    len(await tool_access.remote_call(config, grant, {"topic": "public"}, 256))
                    == 256
                )
                with pytest.raises(Exception) as exc:
                    await tool_access.remote_call(config, grant, {"topic": "bad"}, 256)
                assert tool_access.issue_for(exc.value) == "authentication"
                grant.counts_only = True
                with pytest.raises((RelayError, ExceptionGroup)):
                    await tool_access.remote_call(config, grant, {"topic": "public"}, 256)
                with pytest.raises((RelayError, ExceptionGroup)):
                    await tool_access.remote_call(
                        config, relay.settings.mcp_tools["other"], {"topic": "public"}, 256
                    )
                assert seen == [("public", 2)] * 3
                assert USER_AGENT == f"AgentRelay/{__version__}"
                assert len(agents) >= 9 and set(agents) == {USER_AGENT.encode()}
            finally:
                server.should_exit = True
                await task

        asyncio.run(verify())


def test_tool_failure_redacts_errors(relay, monkeypatch):
    async def fail(*args):
        raise httpx.ReadError("PRIVATE_RESPONSE")

    monkeypatch.setattr(tool_access, "remote_call", fail)

    def provider(req):
        if b'"role":"tool"' not in req.content:
            return completion("", [call("1", "read_docs")])
        assert b"PRIVATE_RESPONSE" not in req.content
        return completion("insufficient evidence")

    async def verify():
        saved = await relay.submit(job(mcp={"inputs": {"topic": "public"}}))
        result = await execute(relay, saved, provider)
        assert result.result.startswith("AgentRelay warning. No delegated MCP lookup succeeded.")
        assert result.result.endswith("\n\ninsufficient evidence")
        assert "PRIVATE_RESPONSE" not in result.result
        assert tool_access.history(relay.store, result.id)[0].outcome == "failed"

    asyncio.run(verify())


def repo_settings(tmp_path):
    data = settings(tmp_path)
    data["mcp_tools"]["source"]["url_hosts"] = ["docs.example.org"]
    data["workspaces"]["demo"].update(
        profiles=["planner"],
        retention_days=1,
        mcp={"profiles": {"planner": ["source"]}, "models": {"alpha": ["fixture"]}},
    )
    return data


@pytest.mark.parametrize("event", ["skipped", "local", "denied", "allowed"])
def test_repository_warning_without_downstream_evidence(tmp_path, event):
    relay = Relay(Settings.model_validate(repo_settings(tmp_path)), Store(tmp_path / "state"))

    def provider(req):
        if len(json.loads(req.content)["messages"]) == 2 and event != "skipped":
            action = {
                "local": call("a", "read_file", path="app.py"),
                "denied": call("b", "source", url="https://elsewhere.example.org"),
                "allowed": call("c", "request_tool_access", tool="source"),
            }[event]
            return completion("", [action])
        return completion("The reference says so.")

    async def verify():
        policy = {"inputs": {"page": "https://docs.example.org/"}, "dynamic": event == "allowed"}
        saved = await relay.submit(
            JobRequest(
                workspace="demo",
                task="Review code",
                assignment={"profile": "planner", "mcp": policy},
            )
        )
        result = await execute(relay, saved, provider)
        assert result.commit and result.result.startswith("AgentRelay warning."), result.error
        assert result.result.endswith("\n\nThe reference says so.")
        assert [x.outcome for x in tool_access.history(relay.store, result.id)] == (
            [] if event in {"local", "skipped"} else [event]
        )

    asyncio.run(verify())


def test_repository_references_are_bound_and_file_tools_stay_local(tmp_path, monkeypatch):
    relay = Relay(Settings.model_validate(repo_settings(tmp_path)), Store(tmp_path / "state"))
    server = create_server(relay)
    approved = "https://docs.example.org/reference"
    seen = []

    async def lookup(config, tool, inputs, limit):
        seen.append((tool.name, inputs))
        return "public reference"

    monkeypatch.setattr(tool_access, "remote_call", lookup)

    def provider(req):
        data = json.loads(req.content)
        if len(data["messages"]) == 2:
            assert {t["function"]["name"] for t in data["tools"]} == {
                "read_file",
                "list_files",
                "source",
            }
            return completion(
                "",
                [
                    call("a", "read_file", path="app.py"),
                    call("b", "source", url="https://elsewhere.example.org"),
                    call("c", "source"),
                ],
            )
        assert "value = 1" in data["messages"][-3]["content"]
        assert "unavailable" in data["messages"][-2]["content"]
        assert "public reference" in data["messages"][-1]["content"]
        return completion("checked")

    async def verify():
        _, roles = await server.call_tool("list_agent_profiles", {"workspace": "demo"})
        assert [x["name"] for x in roles["result"]] == ["planner"]
        payload = dict(
            workspace="demo",
            task="Review code",
            assignment={"profile": "planner", "mcp": {"inputs": {"page": approved}}},
        )
        assert [r.endpoint for r in relay.routes(JobRequest(**payload))] == ["alpha"]
        _, submitted = await server.call_tool("submit_workspace_job", payload)
        result = await execute(relay, relay.store.job(submitted["id"]), provider)
        assert result.commit and result.result == "checked", result.error
        assert seen == [("fetch", {"page": approved})]
        assert [e.outcome for e in tool_access.history(relay.store, result.id)] == [
            "denied",
            "succeeded",
        ]

    asyncio.run(verify())


@pytest.mark.parametrize(
    "bad", ["private", "temporary", "collision", "wildcard", "no_retention", "socket", "token"]
)
def test_bad_repository_policy(tmp_path, bad):
    data = repo_settings(tmp_path)
    ws = data["workspaces"]["demo"]
    if bad == "private":
        data["mcp_tools"]["source"]["visibility"] = "private"
    if bad == "temporary":
        data["workspaces"]["temporary"].update(
            profiles=ws["profiles"], mcp=ws["mcp"], retention_days=1
        )
    if bad == "collision":
        data["mcp_tools"]["read_file"] = data["mcp_tools"].pop("source")
        ws["mcp"]["profiles"]["planner"] = ["read_file"]
        data["workspaces"]["general"]["mcp"]["profiles"]["reasoner"] = ["read_docs"]
    if bad == "wildcard":
        data["mcp_tools"]["source"]["url_hosts"] = ["*.example.org"]
    if bad == "no_retention":
        ws.pop("retention_days")
    if bad == "socket":
        data["mcp_servers"]["docs"]["unix_socket"] = "relative"
    if bad == "token":
        data["mcp_servers"]["docs"].update(
            url="http://localhost/mcp", unix_socket="/run/docs.sock", token_env="TOKEN"
        )
    with pytest.raises(ValueError):
        Settings.model_validate(data)


def test_repository_denial_before_queue(tmp_path):
    relay = Relay(Settings.model_validate(repo_settings(tmp_path)), Store(tmp_path / "state"))
    for url in ["https://docs.example.org.bad.example/", "https://elsewhere.example.org"]:
        req = JobRequest(
            workspace="demo",
            task="test",
            assignment={"profile": "planner", "mcp": {"inputs": {"page": url}}},
        )
        with pytest.raises(RelayError, match="host"):
            asyncio.run(relay.submit(req))
    for extra in [{"parent_job_id": "0" * 32}, {"review_text": "hidden"}]:
        with pytest.raises(ValueError):
            JobRequest(
                workspace="demo", task="test", assignment={"profile": "planner", "mcp": {}, **extra}
            )
    for other in [dict(runner="opencode"), dict(grant_id="1" * 32)]:
        with pytest.raises(ValueError):
            JobRequest(
                workspace="demo", task="test", assignment={"profile": "planner", "mcp": {}}, **other
            )
    assert not relay.store.pending()
