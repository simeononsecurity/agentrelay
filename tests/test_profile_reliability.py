import asyncio
import json

import httpx
import pytest
from test_adaptive import REQUIRED, make_relay, truncated
from test_integration import completion
from test_profiles import job
from test_reliability import once, request, setup
from test_tool_access import settings

from agentrelay import dashboard, tool_access
from agentrelay.config import Settings
from agentrelay.domain import RelayError
from agentrelay.mcp_server import create_server
from agentrelay.planning import recommend, routing_history
from agentrelay.worker import Worker


def run(relay, req):
    return asyncio.run(once(relay, req, lambda _: completion("ok")))


def test_profile_beats_task_hint_without_changing_pins_or_plain_work(tmp_path):
    relay = setup(tmp_path)
    relay.settings.endpoints["alpha"].models["fixture"].preferred_for = "simple"
    relay.settings.endpoints["beta"].models["fixture"].preferred_profiles = ["reasoner", "reviewer"]
    relay.settings.endpoints["beta"].priority = 900
    req = job().model_copy(update={"endpoint": None, "model": None, "complexity": "simple"})
    chosen = run(relay, req)
    assert chosen.endpoint == "beta" and chosen.routing.reason == "profile_preference"
    assert run(relay, job()).endpoint == "alpha"
    assert run(relay, req.model_copy(update={"purpose": "test"})).endpoint == "alpha"
    assert run(relay, request(complexity="simple")).endpoint == "alpha"
    advice = recommend(relay, {"general": None}, "reasoning", "reviewer", None, 40, 40, "simple")
    assert advice[0].endpoint == "beta"
    relay.settings.endpoints["beta"].broker_health_urls = {"main": "https://broker.invalid/health"}
    assert run(relay, req).endpoint == "alpha"


def test_profile_estimate_uses_only_comparable_first_attempts(tmp_path):
    relay = setup(tmp_path)
    ep = relay.settings.endpoints["alpha"]
    ep.timeout_s, ep.adaptive_timeout_s, ep.profile_timeout_floor_s = 180, 240, 40
    req = job()
    for _ in range(5):
        result = run(relay, req)
        assert result.routing.timeout_s >= 180
    run(relay, req.model_copy(update={"purpose": "test"}))
    assert run(relay, job("reviewer", review_text="safe")).routing.timeout_s >= 180
    result = run(relay, req)
    assert result.routing.profile_samples == 5 and 40 <= result.routing.timeout_s < 180
    assert not routing_history(relay.store, "general", "other", "reasoning", "reasoner", 5)
    advised = recommend(relay, {"general": None}, "reasoning", "reasoner", None, 10, 10)[0]
    assert 40 <= advised.estimated_timeout_s < 180
    assert advised.sample_profile == "reasoner" and advised.samples == 6
    report = dashboard.snapshot(relay.settings, None)
    assert {r["profile"]: r["first"] for r in report["first_attempts"]} == {
        "reasoner": 6,
        "reviewer": 1,
    }
    assert not dashboard.snapshot(relay.settings, None, purpose="test")["first_attempts"]


def test_reject_invalid_profile_policy(tmp_path):
    cfg = setup(tmp_path).settings.model_dump()
    ep = cfg["endpoints"]["alpha"]
    ep["profile_timeout_floor_s"] = 999
    with pytest.raises(ValueError):
        Settings.model_validate(cfg)
    ep["profile_timeout_floor_s"] = None
    ep["models"]["fixture"]["preferred_profiles"] = ["missing"]
    with pytest.raises(ValueError, match="preferred profile"):
        Settings.model_validate(cfg)


@pytest.mark.parametrize(
    "code,message,cause",
    [
        (500, "admission deadline reached", "admission"),
        (500, "connection refused", "connectivity"),
        (500, "invalid API key, service unavailable", "authentication"),
        (500, "context length: backend overloaded", "http_500"),
        (401, "", "authentication"),
        (403, "", "authentication"),
        (200, "", "output_limit"),
    ],
)
def test_failure_categories_are_redacted_and_test_jobs_do_not_retry(tmp_path, code, message, cause):
    relay = setup(tmp_path)

    def reply(_):
        return (
            httpx.Response(code, text=message + " PRIVATE_KEY")
            if code != 200
            else truncated("PRIVATE_KEY")
        )

    result = asyncio.run(once(relay, request(purpose="test"), reply))
    assert result.status == "failed" and not result.routing.retry
    report = dashboard.snapshot(relay.settings, None)
    assert report["failures"][0]["cause"] == cause
    assert report["errors"] == {cause: 1}
    assert "PRIVATE_KEY" not in result.error + json.dumps(report)


@pytest.mark.parametrize(
    "issue,threshold",
    [
        ("authentication", 1),
        ("quota", 1),
        ("rate_limit", 1),
        ("connectivity", 3),
        ("timeout", 3),
        ("upstream", 3),
    ],
)
def test_dependency_circuit_scope_expiry_and_queued_work(tmp_path, monkeypatch, issue, threshold):
    cfg = settings(tmp_path)
    cfg["mcp_tools"]["read_docs"]["circuit_pause_s"] = 60
    relay = make_relay(cfg, tmp_path)
    req = job(mcp=REQUIRED)
    calls = []

    async def lookup(*args):
        calls.append(1)
        raise tool_access.LookupFailure(issue)

    monkeypatch.setattr(tool_access, "remote_call", lookup)
    for _ in range(threshold - 1):
        assert run(relay, req).failure_kind == "tool"

    async def queued():
        first = await relay.submit(req)
        second = await relay.submit(req)
        worker = Worker(relay)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail())
        ) as client:
            for j in (first, second):
                worker.tick({"alpha": client})
                await worker.running[j.id].task
            assert tool_access.history(relay.store, second.id)[-1].issue == "circuit_open"

    asyncio.run(queued())
    assert len(calls) == threshold
    assert not recommend(relay, {"general": None}, "tools", "reasoner", "read_docs", 10, 10)
    assert recommend(relay, {"general": "other"}, "tools", "reasoner", "read_docs", 10, 10)
    with pytest.raises(RelayError, match="paused"):
        asyncio.run(relay.submit(req))
    _, resp = asyncio.run(
        create_server(relay).call_tool("get_mcp_health", {"workspace": "general"})
    )
    item = next(i for i in resp["result"] if i["tool"] == "read_docs")
    assert item["circuit_open_until"] and not item["empty_pause_until"]
    report = dashboard.snapshot(relay.settings, None)
    assert not report["first_attempts"]
    assert any(i["circuit_open_until"] for i in report["tools"])
    assert "circuit_open" in {r["cause"] for r in report["failures"]}

    async def success(*args):
        return "approved evidence"

    monkeypatch.setattr(tool_access, "remote_call", success)
    assert run(relay, req.model_copy(update={"purpose": "test"})).status == "succeeded"
    assert tool_access.pause_until(relay.store, relay.settings, "general", "read_docs", None)
    with relay.store.connect() as conn:
        conn.execute("UPDATE remote_audit SET occurred_at=occurred_at-61")
    assert run(relay, req).status == "succeeded"
    assert not tool_access.pause_until(relay.store, relay.settings, "general", "read_docs", None)


def test_broker_permission_does_not_weaken_inference_transport(tmp_path):
    cfg = setup(tmp_path).settings.model_dump()
    ep = cfg["endpoints"]["alpha"]
    ep.update(
        allow_insecure_broker_http=True,
        allow_insecure_http=False,
        broker_health_urls={"secondary": "http://backend.invalid/health"},
    )
    Settings.model_validate(cfg)
    ep["base_url"] = "http://inference.invalid/v1"
    with pytest.raises(ValueError, match="outside loopback"):
        Settings.model_validate(cfg)


@pytest.mark.parametrize(
    "message",
    [
        "context_length_exceeded service unavailable",
        "invalid API key, connection refused",
        "quota exhausted, admission deadline reached",
        "unknown",
        "x" * 4096 + "connection refused",
    ],
)
def test_permanent_or_unclassified_500_is_terminal(tmp_path, message):
    relay = setup(tmp_path)
    result = asyncio.run(once(relay, request(), lambda _: httpx.Response(500, text=message)))
    assert result.status == "failed" and result.usage.requests == 1 and not result.routing.retry


def test_local_500_never_retries_outside_recovery_grant(tmp_path):
    relay = setup(tmp_path)
    relay.settings.workspaces["general"].local_recovery = ["beta"]
    result = asyncio.run(
        once(
            relay,
            request(endpoint="alpha"),
            lambda _: httpx.Response(500, text="admission deadline reached"),
        )
    )
    assert result.status == "failed" and not result.routing.retry
    assert dashboard.snapshot(relay.settings, None)["errors"] == {"admission": 1}
