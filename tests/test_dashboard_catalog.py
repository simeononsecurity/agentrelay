import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_release_controls import settings_for

from agentrelay import dashboard
from agentrelay.config import Settings
from agentrelay.domain import JobRequest, ProbeInfo, RelayError, Usage
from agentrelay.mcp_server import create_server
from agentrelay.providers import Provider
from agentrelay.service import Relay
from agentrelay.store import Store


def grouped(tmp_path):
    data = settings_for(tmp_path)
    data["state_dir"] = str(tmp_path / "state")
    data["endpoints"]["alpha"].update(provider="Example", local=True)
    data["endpoints"]["beta"].update(
        provider="Shared",
        selection="explicit",
        require_model_pin=True,
        public_only=True,
        billing="metered",
        models={"first": {"guidance": "PRIVATE_NOTE"}, "second": {}},
    )
    data["workspaces"]["other"] = {"text_only": True, "endpoints": ["alpha"]}
    settings = Settings.model_validate(data)
    return Relay(settings, Store(Path(settings.state_dir)))


def test_grouped_pins_and_badges(tmp_path):
    relay = grouped(tmp_path)
    assert len(relay.settings.endpoints) == 2
    req = JobRequest(workspace="demo", task="review")
    assert [r.endpoint for r in relay.routes(req)] == ["alpha"]
    for pins in ({"endpoint": "beta"}, {"model": "second"}, {"endpoint": "beta", "model": "typo"}):
        assert not relay.routes(req.model_copy(update=pins))
    pinned = req.model_copy(update={"endpoint": "beta", "model": "second"})
    assert [r.model for r in relay.routes(pinned)] == ["second"]
    assert not relay.routes(pinned.model_copy(update={"mode": "complete", "workspace": "other"}))
    with pytest.raises(RelayError, match="no configured route"):
        asyncio.run(relay.submit(req.model_copy(update={"endpoint": "beta"})))
    _, listing = asyncio.run(
        create_server(relay).call_tool("list_inference_models", {"endpoint": "beta"})
    )
    assert len(listing["result"]) == 2
    for route in listing["result"]:
        assert route["provider"] == "Shared" and route["public_only"] and route["require_model_pin"]
        assert route["billing"] == "metered" and route["selection"] == "explicit"
    cfg = settings_for(tmp_path)
    cfg["endpoints"]["alpha"]["require_model_pin"] = True
    with pytest.raises(ValidationError, match="explicit"):
        Settings.model_validate(cfg)


def test_inventory_signals_and_redaction(tmp_path, monkeypatch):
    relay = grouped(tmp_path)

    def report(**filters):
        return dashboard.snapshot(relay.settings, None, **filters)

    def record(purpose, status, requests=1):
        req = JobRequest(task="PRIVATE_TASK", workspace="demo", purpose=purpose)
        key = relay.store.submit(req, relay.fingerprint, None, 100)
        assert relay.store.claim(key, "beta", "first")
        relay.store.finish(key, status, Usage(requests=requests), result="PRIVATE_RESULT")
        return relay.store.job(key).finished_at

    initial = report()
    assert initial["endpoints"] == {"configured": 2, "limit": 128}
    assert len(initial["catalog"]) == 3 and not initial["models"]
    assert all(r["jobs"] == 0 and r["checked_at"] is None for r in initial["catalog"])
    assert [r["endpoint"] for r in report(workspace="other")["catalog"]] == ["alpha"]
    record("work", "succeeded", 0)
    assert not any(r.get("inferred_at") for r in report()["catalog"])
    inferred = record("work", "succeeded")
    record("work", "failed")
    tested = record("test", "failed")

    async def probe(self, name):
        return ProbeInfo(
            endpoint=name,
            reachable=True,
            latency_ms=7,
            served_models=["PRIVATE_ID"],
            missing_models=["second"],
        )

    monkeypatch.setattr(Provider, "models", probe)
    asyncio.run(relay.probe("beta"))
    data = report(purpose="work")
    assert "PRIVATE" not in json.dumps(data) and "example.invalid" not in json.dumps(data)
    used, unused = [r for r in data["catalog"] if r["provider"] == "Shared"]
    assert used["jobs"] == 3 and unused["jobs"] == 0
    assert (
        used["inferred_at"] == inferred and used["tested_at"] == tested and not used["test_passed"]
    )
    assert unused["check_outcome"] == "partial" and unused["checked_at"] >= tested
    assert not unused.get("inferred_at") and not unused.get("tested_at")
    assert report(purpose="test")["total"]["jobs"] == 1


def test_endpoint_limits_pagination_and_fingerprint(tmp_path):
    cfg = settings_for(tmp_path)
    original = Settings.model_validate(cfg).fingerprint()
    cfg.update(endpoint_limit=512)
    cfg["endpoints"]["alpha"].update(provider="Local", local=True, billing="subscription")
    assert Settings.model_validate(cfg).fingerprint() == original
    template = cfg["endpoints"]["beta"]
    cfg["endpoints"] = {f"e{i:03d}": template for i in range(512)}
    cfg["worker_endpoints"] = cfg["workspaces"]["demo"]["endpoints"] = list(cfg["endpoints"])
    cfg["pools"] = {f"p{i}": {"capacity": 1} for i in range(128)}
    assert len(Settings.model_validate(cfg).endpoints) == 512
    for invalid in [0, 128, 511, 513]:
        with pytest.raises(ValidationError):
            Settings.model_validate(dict(cfg, endpoint_limit=invalid))
    del cfg["endpoint_limit"]
    cfg["endpoints"] = {
        k: dict(template, models={f"m{i:02d}": {} for i in range(100)})
        for k in list(cfg["endpoints"])[:128]
    }
    cfg["worker_endpoints"] = cfg["workspaces"]["demo"]["endpoints"] = list(cfg["endpoints"])
    settings = Settings.model_validate(cfg)
    assert settings.endpoint_limit == 128 and settings.max_active == 8
    server = create_server(Relay(settings, Store(tmp_path / "state")))
    _, page = asyncio.run(server.call_tool("list_inference_models", {"offset": 12799}))
    assert [(r["endpoint"], r["model"]) for r in page["result"]] == [("e127", "m99")]
    cfg["endpoints"]["e000"]["models"]["extra"] = {}
    with pytest.raises(ValidationError):
        Settings.model_validate(cfg)


def test_grouped_model_failure_does_not_spill_to_other_routes(tmp_path):
    import httpx
    from test_reliability import once

    cfg = settings_for(tmp_path)
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["workspaces"]["public"] = {
        "text_only": True,
        "endpoints": ["alpha", "beta"],
        "local_recovery": ["alpha"],
    }
    cfg["endpoints"]["beta"].update(
        selection="explicit",
        require_model_pin=True,
        billing="metered",
        models={"first": {}, "second": {}},
    )
    relay = Relay(Settings.model_validate(cfg), Store(tmp_path / "state"))
    sent = []

    def handler(req):
        sent.append((req.url.host, json.loads(req.content)["model"]))
        return httpx.Response(503, text="PRIVATE_FAILURE")

    request = JobRequest(
        mode="complete", workspace="public", endpoint="beta", model="second", task="test"
    )
    result = asyncio.run(once(relay, request, handler))
    assert result.status == "failed" and not result.routing.retry
    assert sent == [("beta.example.invalid", "second")]


def test_catalog_grants_filter_before_pagination(tmp_path):
    relay = grouped(tmp_path)
    server = create_server(relay)

    async def check():
        for scope, count in (("other", 1), ("demo", 3)):
            _, rows = await server.call_tool("list_inference_models", {"workspace": scope})
            assert len(rows["result"]) == count
            _, end = await server.call_tool(
                "list_inference_models", {"workspace": scope, "offset": count}
            )
            assert not end["result"]
        _, restricted = await server.call_tool(
            "list_inference_models", {"workspace": "other", "endpoint": "beta"}
        )
        assert not restricted["result"]

    asyncio.run(check())
