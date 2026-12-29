import asyncio
import json
import time

import httpx
import pytest
from test_integration import completion, response
from test_profiles import job, png_fixture, vision_configuration
from test_reliability import once, request, setup
from test_tool_access import settings

from agentrelay import brokers, dashboard, profile_tools, reliability, tool_access
from agentrelay.config import Settings
from agentrelay.domain import CheckResult, RelayError, Usage
from agentrelay.mcp_server import create_server
from agentrelay.planning import recommend
from agentrelay.service import Relay
from agentrelay.store import Store

REQUIRED = {"tools": ["read_docs"], "required": ["read_docs"], "inputs": {"topic": "subject"}}


def truncated(content, **extra):
    return response(
        {
            "choices": [{"finish_reason": "length", "message": {"content": content, **extra}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 128},
        }
    )


@pytest.mark.parametrize("partial", ["Start ", None])
def test_one_continuation_counts_both_calls(tmp_path, partial):
    relay = setup(tmp_path)
    ep = relay.settings.endpoints["alpha"]
    ep.max_output_tokens = 128
    ep.adaptive_output_tokens = 512
    ep.openai_token_field = "max_completion_tokens"
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            return truncated(partial, reasoning_content="PRIVATE_REASONING")
        return completion("end")

    result = asyncio.run(once(relay, request(endpoint="alpha"), handler))
    assert result.result == (partial or "") + "end"
    assert result.routing.continuations == 1
    assert result.usage.requests == 2
    assert (result.usage.input_tokens, result.usage.output_tokens) == (22, 133)
    assert [c["max_completion_tokens"] for c in calls] == [256, 512]
    assert len(calls[1]["messages"]) == len(calls[0]["messages"]) + (2 if partial else 0)
    assert "PRIVATE_REASONING" not in str(calls) and ep.max_output_tokens == 128


@pytest.mark.parametrize(
    "case", ["twice", "duplicate", "tools", "filter", "turns", "budget", "test", "off", "context"]
)
def test_continuation_guardrails(tmp_path, case):
    relay = setup(tmp_path)
    ep = relay.settings.endpoints["alpha"]
    ep.max_output_tokens = 128
    if case != "off":
        ep.adaptive_output_tokens = 4096
    if case == "turns":
        relay.settings.max_turns = 1
    if case == "budget":
        relay.settings.workspaces["general"].budget.daily_tokens = 1500
    if case == "context":
        ep.models["fixture"].context_tokens = 2048
    calls = []

    def handler(req):
        calls.append(req)
        if case == "tools":
            return truncated("PARTIAL", tool_calls=[{}])
        if case == "context":
            return truncated("PARTIAL" * 1800)
        if case == "duplicate" and len(calls) > 1:
            return completion("PARTIAL")
        if case == "filter":
            return response({"choices": [{"finish_reason": "content_filter"}]})
        return truncated("PARTIAL")

    result = asyncio.run(
        once(relay, request(purpose="test" if case == "test" else "work"), handler)
    )
    assert result.status == "failed" and not result.result and "PARTIAL" not in result.error
    assert len(calls) == (2 if case in ("twice", "duplicate") else 1)
    if case in ("budget", "context"):
        assert result.failure_kind == case


def make_relay(data, tmp_path):
    data["state_dir"] = str(tmp_path / "state")
    data["workspaces"]["general"].update(local_recovery=["alpha"], retry_prepared_inputs=True)
    return Relay(Settings.model_validate(data), Store(tmp_path / "state"))


@pytest.mark.parametrize("vision", [False, True])
def test_prepared_recovery_does_not_repeat_tools_or_images(tmp_path, monkeypatch, vision):
    data = vision_configuration(tmp_path) if vision else settings(tmp_path)
    relay = make_relay(data, tmp_path)
    prepared = []

    async def prepare(*args):
        prepared.append(True)
        return "/9j/AP/Z" if vision else "source text"

    monkeypatch.setattr(tool_access, "remote_call", prepare)
    monkeypatch.setattr(profile_tools, "process_input", prepare)
    req = job("photo", image_base64=png_fixture()) if vision else job(mcp=REQUIRED)
    calls = []

    def handler(req):
        calls.append((req.url, req.content))
        if len(calls) == 1:
            return httpx.Response(503)
        return completion("finished")

    result = asyncio.run(once(relay, req, handler))
    assert result.status == "succeeded" and result.usage.requests == 2
    assert len(prepared) == 1 and len(calls) == 2 and calls[0] == calls[1]
    assert result.routing.retry.endpoint == result.endpoint == "alpha"
    assert result.routing.verified_count == int(not vision)
    assert len(tool_access.history(relay.store, result.id)) == int(not vision)
    report = dashboard.snapshot(relay.settings, None)
    assert report["total"]["inferred"] == report["total"]["inference_jobs"] == 1
    assert report["total"]["recovered"] == 1


def test_vision_load_estimates(tmp_path, monkeypatch):
    relay = setup(tmp_path)
    route = relay.routes(request())[0]
    route.config.timeout_s = 60
    route.config.adaptive_timeout_s = 240
    route.config.vision_load_s = 80
    monkeypatch.setattr(reliability, "gpu_admission", lambda _: "resident")
    warm = reliability.duration(route, 1024, None, image_chars=128)
    larger = reliability.duration(route, 1024, None, image_chars=2000000)
    assert 68 < warm < larger
    monkeypatch.setattr(reliability, "gpu_admission", lambda _: "busy")
    assert reliability.duration(route, 1024, None, image_chars=128) == warm + 80
    assert reliability.duration(route, 1024, 180, image_chars=128) == 240


def test_complexity_routing_and_mcp(tmp_path):
    relay = setup(tmp_path)
    relay.settings.endpoints["alpha"].models["fixture"].preferred_for = "complex"
    relay.settings.endpoints["beta"].models["fixture"].preferred_for = "simple"
    relay.settings.endpoints["beta"].priority = 900
    simple = request().model_copy(update={"task": "Summarize the short passage."})

    def run(req):
        return asyncio.run(once(relay, req, lambda _: completion("done")))

    result = run(simple)
    assert result.endpoint == "beta" and result.routing.reason == "task_complexity"
    assert run(simple.model_copy(update={"endpoint": "alpha"})).endpoint == "alpha"
    assert run(simple.model_copy(update={"task": "Summarize security risks"})).endpoint == "alpha"
    assert run(simple.model_copy(update={"purpose": "test"})).endpoint == "alpha"
    assert run(request(complexity="simple")).endpoint == "beta"
    server = create_server(relay)
    _, data = asyncio.run(
        server.call_tool(
            "recommend_delegation",
            {"workspace": "general", "category": "reasoning", "complexity": "simple"},
        )
    )
    assert data["result"][0]["endpoint"] == "beta"


def test_empty_pauses_scoped_and_expires(tmp_path, monkeypatch):
    data = settings(tmp_path)
    data["mcp_tools"]["read_docs"]["empty_pause_s"] = 60
    relay = make_relay(data, tmp_path)
    hits = []

    async def empty(*args):
        hits.append(1)
        return '{"pages":[]}'

    monkeypatch.setattr(tool_access, "remote_call", empty)
    req = job(mcp=REQUIRED)
    for purpose in ("work", "test", "work", "work"):
        result = asyncio.run(
            once(relay, req.model_copy(update={"purpose": purpose}), lambda _: pytest.fail())
        )
        assert result.failure_kind == "empty_evidence"
        if len(hits) == 3:
            assert not tool_access.pause_until(
                relay.store, relay.settings, "general", "read_docs", None
            )
    assert len(hits) == 4
    with pytest.raises(RelayError, match="paused"):
        asyncio.run(relay.submit(req))
    assert not recommend(relay, {"general": None}, "tools", "reasoner", "read_docs", 10, 10)
    assert recommend(relay, {"general": "other"}, "tools", "reasoner", "read_docs", 10, 10)
    _, health = asyncio.run(
        create_server(relay).call_tool("get_mcp_health", {"workspace": "general"})
    )
    assert next(t for t in health["result"] if t["tool"] == "read_docs")["empty_pause_until"]
    totals = dashboard.snapshot(relay.settings, None, purpose="work")["total"]
    assert totals["retrievals"] == 3 and totals["retrieved"] == totals["inference_jobs"] == 0
    with relay.store.connect() as conn:
        conn.execute("UPDATE remote_audit SET occurred_at=occurred_at-61")
    assert asyncio.run(relay.submit(req)).status == "queued"


def test_verification_rate_excludes_unchecked_answers(tmp_path):
    relay = setup(tmp_path)
    for good in (True, False):
        key = relay.store.submit(request(), relay.fingerprint, None, 100)
        relay.store.claim(key, "alpha", "fixture")
        relay.store.finish(
            key,
            "succeeded" if good else "failed",
            Usage(requests=1),
            checks=[
                CheckResult(
                    name="check",
                    outcome="passed" if good else "failed",
                    exit_code=int(not good),
                    output="PRIVATE_OUTPUT",
                )
            ],
            failure_kind=None if good else "verification",
        )
    asyncio.run(once(relay, request(), lambda _: completion("ok")))
    report = dashboard.snapshot(relay.settings, None, purpose="work")
    assert "PRIVATE_OUTPUT" not in json.dumps(report)
    total = report["total"]
    assert total["inferred"] == total["inference_jobs"] == 3
    assert total["verified"] == 1 and total["checked"] == 2


def test_broker_gates_advice_claim_and_pin(tmp_path):
    relay = setup(tmp_path)
    url = "https://private.invalid/health"
    relay.settings.endpoints["alpha"].broker_health_urls = {"primary": url}

    def update(status, fields):
        def health(req):
            assert "authorization" not in req.headers and req.url == url
            return response(fields) if status == 200 else httpx.Response(status)

        asyncio.run(brokers.refresh(relay.store.directory, url, httpx.MockTransport(health)))

    def plan():
        return recommend(relay, {"general": None}, "reasoning", None, None, 100, 100)[0].endpoint

    assert plan() == "beta"
    update(200, {"status": "idle-ready", "model_loaded": False})
    assert not brokers.unavailable(brokers.snapshot(relay.settings, relay.store.directory))
    update(200, {"upstream_healthy": True, "maintenance": True})
    assert plan() == "beta"
    result = asyncio.run(once(relay, request(), lambda _: completion("done")))
    assert result.endpoint == "beta"
    assert result.routing.candidates[0].state == "broker_unavailable"
    update(200, {"upstream_healthy": True, "request_busy": True})
    assert brokers.read(relay.store.directory, url) == "busy"
    assert all(
        r["available"] == 0 and r["wait"] is None
        for r in dashboard.snapshot(relay.settings, None)["capacity"]
        if r["endpoint"] == "alpha"
    )
    pinned = asyncio.run(once(relay, request(endpoint="alpha"), lambda _: pytest.fail()))
    assert pinned.status == "queued"
    update(302, {})
    assert brokers.read(relay.store.directory, url) == "down"
    update(200, {"upstream_healthy": True})
    assert plan() == "alpha"
    _, catalog = asyncio.run(create_server(relay).call_tool("list_inference_models", {}))
    assert "private.invalid" not in str(catalog)
    assert any(r["broker_health"] == {"primary": "ready"} for r in catalog["result"])
    brokers.cache_file(relay.store.directory, url).write_text(
        json.dumps([time.time() - 16, "ready"])
    )
    assert plan() == "beta"


def test_worker_polls_distinct_backends_before_dispatch(tmp_path):
    from agentrelay.worker import Worker

    relay = setup(tmp_path)
    relay.settings.endpoints["alpha"].broker_health_urls = {
        "first": "https://first.invalid/health",
        "second": "https://second.invalid/health",
    }
    calls = []

    def handler(req):
        calls.append(req.method)
        if req.method == "GET":
            assert "authorization" not in req.headers
            return response(
                {"upstream_healthy": True, "recovery_required": req.url.host == "first.invalid"}
            )
        return completion("done")

    async def run():
        key = (await relay.submit(request(endpoint="alpha"))).id
        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.02).run(stop, httpx.MockTransport(handler))
        )
        try:
            async with asyncio.timeout(3):
                while relay.store.job(key).status != "succeeded":
                    await asyncio.sleep(0.02)
        finally:
            stop.set()
            await worker

    asyncio.run(run())
    assert calls == ["GET", "GET", "POST"]
    row = next(
        row
        for row in dashboard.snapshot(relay.settings, None)["capacity"]
        if row["endpoint"] == "alpha" and row["workspace"] == "general"
    )
    assert row["brokers"] == {"first": "down", "second": "ready"}


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid/health",
        "https://user:pass@example.invalid",
        "https://example.invalid/health?token=hidden",
        "file:///etc/hosts",
    ],
)
def test_health_urls_reject_unsafe_configuration(tmp_path, url):
    cfg = settings(tmp_path)
    cfg["endpoints"]["alpha"]["broker_health_urls"] = {"backend": url}
    with pytest.raises(ValueError):
        Settings.model_validate(cfg)


def test_required_lookup_queued_before_pause_stays_blocked(tmp_path, monkeypatch):
    cfg = settings(tmp_path)
    cfg["mcp_tools"]["read_docs"]["empty_pause_s"] = 60
    relay = make_relay(cfg, tmp_path)
    hits = []

    async def empty(*args):
        hits.append(1)
        return "[]"

    monkeypatch.setattr(tool_access, "remote_call", empty)
    req = job(mcp=REQUIRED)

    async def run():
        from test_profiles import execute

        queued = [await relay.submit(req) for _ in range(4)]
        for submitted in queued:
            result = await execute(relay, submitted, lambda _: pytest.fail())
            assert result.failure_kind == "empty_evidence"
        events = tool_access.history(relay.store, queued[-1].id)
        assert events[0].issue == "empty_pause" and events[0].outcome == "blocked"

    asyncio.run(run())
    assert len(hits) == 3
    assert dashboard.snapshot(relay.settings, None)["total"]["retrievals"] == 3
