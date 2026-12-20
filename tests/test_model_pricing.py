import asyncio
import json

import pytest
from test_overflow import MODEL, config
from test_release_controls import settings_for

from agentrelay.config import ModelConfig, Settings, TokenRates
from agentrelay.domain import JobRequest, Usage
from agentrelay.mcp_server import create_server
from agentrelay.remote import RemotePrincipal
from agentrelay.routing import select_route
from agentrelay.service import Relay
from agentrelay.store import Store

RATES = {"input_micros_per_million": 250000, "output_micros_per_million": 500000}


@pytest.mark.parametrize("bad", [-1, 1_000_000_001, 0.1, True, "0"])
def test_strict_rate_validation(bad):
    for rates in (
        {"input_micros_per_million": bad},
        {"reference": {"output_micros_per_million": bad}},
    ):
        with pytest.raises(ValueError):
            ModelConfig.model_validate(rates)


def test_reference_rates_never_admit_missing_budget_prices(tmp_path):
    data = settings_for(tmp_path, budget={"daily_spend_micros": 200000})
    original = Settings.model_validate(data)
    model = data["endpoints"]["alpha"]["models"]["fixture"]
    model["reference"] = RATES
    settings = Settings.model_validate(data)
    assert original.fingerprint() == settings.fingerprint()
    request = JobRequest(workspace="demo", task="check")
    store = Store(tmp_path / "state")
    assert not Relay(settings, store).routes(request)
    model.update(RATES)
    priced = Settings.model_validate(data)
    assert priced.fingerprint() != settings.fingerprint()
    assert len(Relay(priced, store).routes(request)) == 1


def test_cost_requires_known_rates_and_usage():
    assert TokenRates(**RATES).estimate(None, 20) is None
    assert TokenRates(input_micros_per_million=0).estimate(20, 1) is None
    assert TokenRates(**RATES).estimate(1, 1) == 1
    assert TokenRates(**RATES).estimate(0, 0) == 0


def test_mcp_pricing_is_scoped_before_pagination(tmp_path, monkeypatch):
    data = config(tmp_path)
    data["endpoints"]["beta"]["models"]["fixture"] = RATES
    data["workspaces"]["other"] = settings_for(tmp_path, endpoints=["beta"])["workspaces"]["demo"]
    data["endpoints"]["cloud"]["models"][MODEL] = {**RATES, "reference": RATES}
    settings = Settings.model_validate(data)
    relay = Relay(settings, Store(tmp_path / "state"))
    server = create_server(relay, remote=True)
    principal = RemotePrincipal("review", frozenset({"demo"}), False, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: principal)

    def page(offset):
        _, data = asyncio.run(
            server.call_tool("list_inference_models", {"offset": offset, "limit": 1})
        )
        return data["result"]

    assert page(0)[0]["pricing"]["input_micros_per_million"] == 0
    (route,) = page(1)
    assert route["model"] == MODEL
    assert route["pricing"] == {**RATES, "reference": RATES}
    assert "base_url" not in route and "key_env" not in route
    assert page(2) == []
    principal = RemotePrincipal("other", frozenset({"other"}), False, False)
    assert page(0)[0]["pricing"] == {**RATES, "reference": None}
    assert page(1) == []


def test_mcp_job_estimates_use_persisted_rates_and_preserve_old_jobs(tmp_path):
    data = settings_for(tmp_path)
    data["endpoints"]["beta"]["models"]["fixture"] = {
        **dict.fromkeys(RATES, 0),
        "reference": RATES,
    }
    settings = Settings.model_validate(data)
    store = Store(tmp_path / "state")
    relay = Relay(settings, store)
    server = create_server(relay)
    request = JobRequest(mode="complete", task="answer", endpoint="beta")
    job = asyncio.run(relay.submit(request))
    _, decision, _ = select_route(request, relay.routes(request), {}, {}, {}, {}, 0)
    assert store.claim(job.id, "beta", "fixture", decision)
    store.finish(
        job.id, "succeeded", Usage(input_tokens=20, output_tokens=10, requests=1), result="ok"
    )
    settings.endpoints["beta"].models["fixture"].input_micros_per_million = 1000000
    _, status = asyncio.run(server.call_tool("get_job_status", {"job_id": job.id}))
    assert status["estimated_cost_micros"] == 0
    assert status["reference_cost_micros"] == 10
    assert status["routing"]["pricing"]["reference"] == RATES
    with store.connect() as conn:
        old = decision.model_dump(exclude={"pricing"})
        conn.execute("UPDATE jobs SET routing=? WHERE id=?", (json.dumps(old), job.id))
    assert store.job(job.id).estimated_cost_micros is None
    assert store.job(job.id).reference_cost_micros is None
    assert relay.model_catalog()[0].pricing.input_micros_per_million is None
