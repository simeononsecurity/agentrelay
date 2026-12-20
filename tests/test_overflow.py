import asyncio
import json
import time
import tomllib
from pathlib import Path

import httpx
import pytest
from test_integration import completion
from test_release_controls import repo, settings_for

from agentrelay.config import Settings
from agentrelay.controls import BudgetMeter, budget_status
from agentrelay.domain import JobRequest, RelayError
from agentrelay.mcp_server import create_server
from agentrelay.providers import Provider, ProviderError
from agentrelay.remote import RemotePrincipal
from agentrelay.routing import select_route
from agentrelay.service import Relay, Route
from agentrelay.store import Store
from agentrelay.worker import Worker

MODEL = "vendor/coder"
KEY = "TEST_OVERFLOW_KEY"
PRICE = {"input_micros_per_million": 1000000, "output_micros_per_million": 2000000}


def test_documented_example_requires_explicit_opt_in():
    root = Path(__file__).resolve().parents[1]
    with (root / "agentrelay.example.toml").open("rb") as stream:
        defaults = Settings.model_validate(tomllib.load(stream))
    assert all(endpoint.selection == "auto" for endpoint in defaults.endpoints.values())
    docs = (root / "docs/service-operations.md").read_text()
    snippet = docs.split("## OpenRouter overflow", 1)[1].split("```toml", 1)[1].split("```", 1)[0]
    settings = Settings.model_validate(tomllib.loads(snippet))
    assert settings.workspaces["demo"].overflow.models == [MODEL]


def test_all_primaries_must_be_full_and_ready(tmp_path, monkeypatch):
    data = config(tmp_path)
    ws = data["workspaces"]["demo"]
    ws["endpoints"].append("beta")
    data["endpoints"]["beta"].update(
        models={"fixture": dict.fromkeys(PRICE, 0)}, key_env="BETA_KEY"
    )
    data["endpoints"]["cloud"]["capacity"] = 2
    ws["overflow"]["models"].append("another/private")
    settings = Settings.model_validate(data)
    relay = Relay(settings, Store(tmp_path / "state"))
    request = JobRequest(workspace="demo", task="read")
    cloud = settings.endpoints["cloud"]
    extra = [Route("cloud", name, cloud, cloud.models[name]) for name in ws["overflow"]["models"]]
    monkeypatch.setenv(KEY, "test-only")
    monkeypatch.delenv("BETA_KEY", raising=False)

    def select(**load):
        return select_route(
            request, relay.routes(request), load, {}, {}, {}, 0, overflow=extra
        ).route

    assert select(alpha=1, beta=1) is None
    monkeypatch.setenv("BETA_KEY", "test-only")
    assert select(alpha=1).endpoint == "beta"
    assert select(alpha=1, beta=1).model == MODEL
    assert select(alpha=1, beta=1, cloud=1).model == "another/private"
    assert select(alpha=1, beta=1, cloud=2) is None
    ws["overflow"]["models"].reverse()
    assert Settings.model_validate(data).fingerprint() != relay.fingerprint


def config(root):
    data = settings_for(
        root,
        endpoints=["alpha"],
        budget={"daily_spend_micros": 500000},
        overflow={"endpoint": "cloud", "models": [MODEL], "after_s": 0},
    )
    data["endpoints"]["alpha"]["models"]["fixture"] = dict.fromkeys(PRICE, 0)
    data["endpoints"]["cloud"] = {
        "selection": "overflow",
        "priority": 0,
        "base_url": "https://openrouter.ai/api/v1",
        "key_env": KEY,
        "models": {MODEL: PRICE, "another/private": PRICE},
    }
    return data


@pytest.mark.parametrize(
    "model",
    [
        "*",
        "vendor/*",
        "openrouter/auto",
        "openrouter/free",
        "vendor/code:online",
        "vendor/../code",
        "bare",
        "a/b/c",
    ],
)
def test_overflow_rejects_nonliteral_models(tmp_path, model):
    data = config(tmp_path)
    data["endpoints"]["cloud"]["models"][model] = PRICE
    with pytest.raises(ValueError, match="exact provider/model"):
        Settings.model_validate(data)


@pytest.mark.parametrize(
    "case",
    [
        "http",
        "key",
        "price",
        "local_price",
        "spend",
        "model",
        "tools",
        "duplicate",
        "primary",
        "no_primary",
    ],
)
def test_overflow_requires_scoped_priced_routes(tmp_path, case):
    data = config(tmp_path)
    ws = data["workspaces"]["demo"]
    cloud = data["endpoints"]["cloud"]
    if case == "http":
        cloud["base_url"] = "http://localhost/v1"
    if case == "key":
        del cloud["key_env"]
    if case == "price":
        cloud["models"][MODEL] = {}
    if case == "local_price":
        data["endpoints"]["alpha"]["models"]["fixture"] = {}
    if case == "spend":
        del ws["budget"]
    if case == "model":
        ws["overflow"]["models"] = ["vendor/unconfigured"]
    if case == "tools":
        cloud["models"][MODEL] = {**PRICE, "tools": False}
    if case == "duplicate":
        ws["overflow"]["models"] = [MODEL, MODEL]
    if case == "primary":
        ws["endpoints"].append("cloud")
    if case == "no_primary":
        data["endpoints"]["alpha"]["selection"] = "explicit"
    with pytest.raises(ValueError, match="overflow"):
        Settings.model_validate(data)


def test_overflow_visibility_and_pins(tmp_path, monkeypatch):
    data = config(tmp_path)
    data["workspaces"]["other"] = settings_for(tmp_path, endpoints=["beta"])["workspaces"]["demo"]
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    server = create_server(relay, remote=True)
    for name in ["demo", "other"]:
        principal = RemotePrincipal(name, frozenset({name}), False, False)
        monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: principal)
        _, catalog = asyncio.run(server.call_tool("list_inference_models", {"endpoint": "cloud"}))
        assert [row["model"] for row in catalog["result"]] == ([MODEL] if name == "demo" else [])
        _, listing = asyncio.run(server.call_tool("list_allowed_workspaces", {}))
        (ws,) = listing["result"]
        assert bool(ws.get("overflow")) == (name == "demo")
    for args in [{"endpoint": "cloud"}, {"model": MODEL}]:
        for request in [
            JobRequest(workspace="demo", task="read", **args),
            JobRequest(mode="complete", task="chat", **args),
        ]:
            with pytest.raises(RelayError, match="no configured route"):
                asyncio.run(relay.submit(request))


@pytest.mark.parametrize(
    "case",
    [
        "busy",
        "pool",
        "budget",
        "delay",
        "worker",
        "concurrency",
        "max_active",
        "model",
        "endpoint",
        "key",
        "cooldown",
        "evaluation",
    ],
)
def test_overflow_requires_live_capacity_pressure(tmp_path, monkeypatch, case):
    root = tmp_path / "repo"
    repo(root)
    data = config(root)
    ws = data["workspaces"]["demo"]
    if case == "pool":
        data["pools"] = {"gpu": {"capacity": 1}}
        data["endpoints"]["alpha"].update(pool="gpu", capacity=2)
    if case == "budget":
        ws["budget"]["daily_spend_micros"] = 1
    if case == "delay":
        ws["overflow"]["after_s"] = 60
    if case == "worker":
        data["worker_endpoints"] = ["alpha"]
    if case == "concurrency":
        ws["budget"]["max_concurrent"] = 1
    if case == "max_active":
        data["max_active"] = 1
    if case == "key":
        monkeypatch.delenv(KEY, raising=False)
    else:
        monkeypatch.setenv(KEY, "test-only")
    settings = Settings.model_validate(data)
    relay = Relay(settings, Store(tmp_path / "state"))
    worker = Worker(relay)
    request = JobRequest(workspace="demo", task="Review app.py")
    sent = []

    async def verify():
        release, started = asyncio.Event(), asyncio.Event()

        async def handler(req):
            body = json.loads(req.content)
            sent.append(body["model"])
            if req.url.host == "alpha.example.invalid":
                assert "authorization" not in req.headers
                started.set()
                await release.wait()
            else:
                assert str(req.url) == "https://openrouter.ai/api/v1/chat/completions"
                assert req.headers["authorization"] == "Bearer test-only"
                assert body["model"] == MODEL and body["provider"]["allow_fallbacks"] is False
            return completion("done")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            clients = dict.fromkeys(data["endpoints"], client)
            first = await relay.submit(request)
            worker.tick(clients)
            await asyncio.wait_for(started.wait(), 3)
            args = {}
            if case == "model":
                args["model"] = "fixture"
            if case == "endpoint":
                args["endpoint"] = "alpha"
            if case == "evaluation":
                args.update(
                    mode="propose", runner="opencode", evaluation="check", evidence_key="a" * 64
                )
            if case == "cooldown":
                worker.cooldown_until["alpha"] = time.monotonic() + 60
            second = await relay.submit(request.model_copy(update=args))
            worker.tick(clients)
            if case in {"busy", "pool", "budget"}:
                await worker.running[second.id].task
                job = relay.store.job(second.id)
                assert job.routing.reason == "capacity_overflow"
                assert job.routing.candidates[0].state == (
                    "shared_pool_capacity" if case == "pool" else "capacity"
                )
                if case == "budget":
                    assert job.failure_kind == "budget" and sent == ["fixture"]
                else:
                    assert job.status == "succeeded" and sent == ["fixture", MODEL]
                    assert job.estimated_cost_micros == 20
                    assert job.reference_cost_micros is None
                    assert (
                        budget_status(
                            relay.store, "demo", settings.workspaces["demo"].budget
                        ).estimated_spend_micros
                        == 20
                    )
            else:
                assert relay.store.job(second.id).status == "queued"
                relay.store.cancel(second.id)
                assert sent == ["fixture"]
            release.set()
            await worker.running[first.id].task
            worker.cooldown_until.clear()
            third = await relay.submit(request)
            worker.tick(clients)
            await worker.running[third.id].task
            assert relay.store.job(third.id).endpoint == "alpha"
            assert sent[-1] == "fixture"

    asyncio.run(verify())


@pytest.mark.parametrize("gateway", [True, False])
def test_overflow_wire_fields_and_budget_binding(tmp_path, monkeypatch, gateway):
    data = config(tmp_path)
    if gateway:
        data["endpoints"]["cloud"]["base_url"] = "https://gateway.example.test/v1"
    settings = Settings.model_validate(data)
    endpoint = settings.endpoints["cloud"]
    monkeypatch.setenv(KEY, "test-only")
    meter = BudgetMeter(
        Store(tmp_path / "state"),
        "demo",
        settings.workspaces["demo"].budget,
        endpoint.models[MODEL],
    )
    seen = []

    async def verify():
        def record(req):
            seen.append(json.loads(req.content))
            return completion("ok")

        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            provider = Provider(client, endpoint, meter)
            body = {
                "model": MODEL,
                "models": ["another/private"],
                "provider": {"order": ["other"]},
                "route": "fallback",
                "plugins": [{}],
                "preset": "bad",
                "parallel_tool_calls": False,
                "max_tokens": 500,
                "max_completion_tokens": 99999,
                "messages": [],
            }
            for overrides in [
                {"model": "another/private"},
                {"n": 2},
                {"max_tokens": 99999},
                {"tools": [{"type": "web_search"}]},
            ]:
                with pytest.raises(ProviderError):
                    await provider.request("POST", "/chat/completions", {**body, **overrides})
            await provider.request("POST", "/chat/completions", body)

    asyncio.run(verify())
    (payload,) = seen
    if not gateway:
        assert payload.pop("provider") == {
            "allow_fallbacks": False,
            "data_collection": "deny",
            "require_parameters": True,
            "max_price": {"prompt": 1, "completion": 2, "request": 0, "image": 0},
        }
    assert payload == {
        "model": MODEL,
        "messages": [],
        "max_tokens": 500,
        "parallel_tool_calls": False,
    }
