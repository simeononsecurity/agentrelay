import asyncio
import json
import time

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from test_integration import completion, response
from test_text_delegation import setup

from agentrelay import embeddings
from agentrelay.config import Settings
from agentrelay.controls import budget_status
from agentrelay.domain import JobRequest, RelayError
from agentrelay.mcp_server import create_server
from agentrelay.providers import ProviderError
from agentrelay.remote import RemotePrincipal, audit_history
from agentrelay.retention import expire_payloads
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker


def config(tmp_path):
    data = setup(tmp_path)
    data["endpoints"]["embed"] = {
        "base_url": "https://embed.invalid/v1",
        "priority": 1,
        "models": {"embed-model": {"embedding_dimensions": 2}},
    }
    data["profiles"] = {name: {"role": name} for name in embeddings.ROLES}
    data["workspaces"]["general"].update(
        endpoints=["alpha", "embed"], embedding_endpoint="embed", profiles=list(embeddings.ROLES)
    )
    return data


@pytest.fixture
def relay(tmp_path):
    return Relay(Settings.model_validate(config(tmp_path)), Store(tmp_path / "store"))


def job(profile=None, **extra):
    return JobRequest(
        workspace="general",
        mode="complete",
        task="sample",
        assignment={"profile": profile, **extra} if profile else None,
    )


def test_routes_fail_closed(relay):
    assert [r.endpoint for r in relay.routes(job())] == ["alpha"]
    assert [r.endpoint for r in relay.routes(job("create_embeddings"))] == ["embed"]
    assert not relay.routes(job().model_copy(update={"endpoint": "embed"}))
    assert not relay.routes(job("create_embeddings").model_copy(update={"endpoint": "alpha"}))
    assert not relay.routes(JobRequest(task="sample", mode="complete", endpoint="embed"))
    assert not relay.settings.endpoints["embed"].models["embed-model"].tools
    for bad in (
        job("create_embeddings", top_k=1),
        job("create_embeddings", texts=[" "]),
        job("semantic_search"),
        job("find_similar_jobs", texts=["x"]),
        job("create_embeddings", parent_job_id="a" * 32),
        job("create_embeddings", image_base64="iVBORw0KGgo="),
    ):
        with pytest.raises(RelayError):
            asyncio.run(relay.submit(bad))
    relay.settings.workspaces["general"].embedding_endpoint = None
    with pytest.raises(RelayError):
        asyncio.run(relay.submit(job("create_embeddings")))
    assert not relay.store.pending()


def test_embedding_grants_and_limits(relay):
    ws = relay.settings.workspaces["general"]
    ws.profiles.remove("find_similar_jobs")
    with pytest.raises(RelayError, match="unavailable"):
        asyncio.run(relay.submit(job("find_similar_jobs")))
    for k in (-1, 0, 9):
        with pytest.raises(ValueError):
            job("semantic_search", texts=["text"], top_k=k)
    with pytest.raises(ValueError):
        job("semantic_search", texts=["text"] * 9)
    with pytest.raises(RelayError, match="batch size"):
        asyncio.run(relay.submit(job("create_embeddings", texts=["text"] * 8)))
    assert embeddings.unit([1e-320, 0]) == [1, 0]
    assert not relay.store.pending()


@pytest.mark.parametrize("bad", ["no_retention", "unknown", "chat", "protocol", "socket", "mixed"])
def test_bad_policy(tmp_path, bad):
    data = config(tmp_path)
    ws = data["workspaces"]["general"]
    ep = data["endpoints"]["embed"]
    if bad == "no_retention":
        del ws["retention_days"]
    if bad == "unknown":
        ws["embedding_endpoint"] = "beta"
    if bad == "chat":
        ws["embedding_endpoint"] = "alpha"
    if bad == "protocol":
        ep["protocol"] = "anthropic"
    if bad == "socket":
        ep["unix_socket"] = "relative"
    if bad == "mixed":
        ep["models"]["other"] = {}
    with pytest.raises(ValueError):
        Settings.model_validate(data)


async def execute(relay, jid, handler):
    worker = Worker(relay)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker.tick({"embed": client, "alpha": client})
        await worker.running[jid].task
    return relay.store.job(jid)


def vectors(*items):
    return response(
        {
            "data": [{"index": i, "embedding": v} for i, v in reversed(list(enumerate(items)))],
            "usage": {"prompt_tokens": 7},
        }
    )


def test_remote_mcp_vectors_and_ranking(relay, monkeypatch):
    client = RemotePrincipal("one", frozenset({"general"}), True, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: client)
    server = create_server(relay, remote=True)
    inputs = ["fixture-alpha", "fixture-beta"]

    def provider(req):
        from agentrelay import USER_AGENT

        assert req.headers["user-agent"] == USER_AGENT
        assert str(req.url) == "https://embed.invalid/v1/embeddings"
        body = json.loads(req.content)
        assert set(body) == {"model", "input", "encoding_format"}
        assert body["model"] == "embed-model" and body["encoding_format"] == "float"
        if body["input"] == inputs:
            return vectors([0, 2], [4, 0])
        assert body["input"] == ["query", *inputs]
        return vectors([1, 0], [0, 2], [4, 0])

    async def verify():
        nonlocal client
        args = {"workspace": "general", "texts": inputs, "request_id": "test-vectors"}
        _, first = await server.call_tool("create_embeddings", args)
        assert first["purpose"] == "test"
        _, second = await server.call_tool("create_embeddings", args)
        assert first["id"] == second["id"]
        result = await execute(relay, first["id"], provider)
        assert json.loads(result.result)["vectors"] == [[0, 2], [4, 0]]
        assert result.usage.input_tokens == 7 and result.usage.output_tokens == 0
        budget = relay.settings.workspaces["general"].budget
        assert budget_status(relay.store, "general", budget).accounted_tokens == 7
        _, ranked = await server.call_tool(
            "semantic_search",
            {"workspace": "general", "query": "query", "texts": inputs, "top_k": 1},
        )
        result = await execute(relay, ranked["id"], provider)
        assert json.loads(result.result)["matches"] == [{"index": 1, "score": 1}]
        assert "fixture-alpha" not in audit_history(relay.store, 100).model_dump_json()
        client = RemotePrincipal("two", frozenset({"general"}), False, False)
        with pytest.raises(ToolError, match="authorized"):
            await server.call_tool("create_embeddings", args)
        with pytest.raises(ToolError, match="authorized"):
            await server.call_tool("get_job_status", {"job_id": first["id"]})
        assert expire_payloads(relay.store, relay.settings, time.time() + 90000) == 2
        assert relay.store.job(first["id"]).result is None

    asyncio.run(verify())


def test_similar_jobs_scope_and_expiry(relay):
    async def verify():
        ids = {}
        for owner, purpose, label in [
            ("one", "work", "eligible"),
            ("two", "work", "other"),
            ("one", "test", "test"),
            ("one", "work", "expired"),
        ]:
            request = job().model_copy(update={"purpose": purpose, "task": label})
            saved = await relay.submit(request, owner=owner)
            ids[label] = saved.id
            assert (
                await execute(relay, saved.id, lambda r: completion("private"))
            ).status == "succeeded"
        with relay.store.connect() as conn:
            conn.execute("UPDATE jobs SET finished_at=1 WHERE id=?", (ids["expired"],))
            conn.commit()

        def rank(req):
            assert json.loads(req.content)["input"] == ["sample", "eligible"]
            return vectors([1, 0], [1, 0])

        saved = await relay.submit(job("find_similar_jobs"), owner="one")
        result = await execute(relay, saved.id, rank)
        assert json.loads(result.result)["matches"] == [{"job_id": ids["eligible"], "score": 1}]
        empty = await relay.submit(job("find_similar_jobs"), owner="three")
        result = await execute(relay, empty.id, lambda r: pytest.fail("empty history"))
        assert not result.usage.requests and not json.loads(result.result)["matches"]

    asyncio.run(verify())


def test_embedding_budget_before_inference(relay):
    relay.settings.workspaces["general"].budget.daily_tokens = 1
    relay.fingerprint = relay.settings.fingerprint()

    async def verify():
        saved = await relay.submit(job("create_embeddings"))
        result = await execute(relay, saved.id, lambda r: pytest.fail("over budget"))
        assert result.failure_kind == "budget" and not result.usage.requests

    asyncio.run(verify())


@pytest.mark.parametrize(
    "vector", [[0, 0], [True, 1], [1, float("inf")], [1, float("nan")], [1], ["x", 0]]
)
def test_malformed_embeddings(vector):
    with pytest.raises(ProviderError):
        embeddings.parse_vectors({"data": [{"index": 0, "embedding": vector}]}, 1, 2)
    with pytest.raises(ProviderError):
        embeddings.parse_vectors({"data": [{"index": 0, "embedding": [1, 2]}] * 2}, 2, 2)
