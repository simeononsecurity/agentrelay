import asyncio
import json
import os
import time

import httpx
import pytest
from test_integration import completion
from test_operator import sample
from test_profiles import configuration, job
from test_provider_backoff import submit_sample

from agentrelay import dashboard, reliability
from agentrelay.admission import capacity_hint
from agentrelay.config import GpuAdmission, Settings
from agentrelay.domain import JobRequest
from agentrelay.planning import performance, recommend
from agentrelay.routing import route_health
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker


def setup(tmp_path, store=None):
    data = configuration(tmp_path)
    data["state_dir"] = str(tmp_path / "state")
    data["cooldown_s"] = 0
    data["workspaces"]["general"].update(
        endpoints=["alpha", "beta"], local_recovery=["alpha", "beta"]
    )
    return Relay(Settings.model_validate(data), store or Store(tmp_path / "state"))


def request(**kwargs):
    return JobRequest(mode="complete", workspace="general", task="PRIVATE_PAYLOAD", **kwargs)


async def once(relay, req, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker = Worker(relay)
        key = (await relay.submit(req)).id
        worker.tick({"alpha": client, "beta": client})
        if key in worker.running:
            await worker.running[key].task
        return relay.store.job(key)


async def exercise_recovery(relay, code=503, pin=None, repeat=False, observer=None):
    hits = []

    def handler(req):
        hits.append(req.url.host.split(".")[0])
        if len(hits) == 1 or repeat:
            if code == "timeout":
                raise httpx.ReadTimeout("PRIVATE_TIMEOUT")
            return httpx.Response(code, text="temporarily unavailable PRIVATE_PAYLOAD")
        return completion("recovered")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        clients = {"alpha": client, "beta": client}
        worker = Worker(relay)
        req = request(endpoint=pin, request_id="retry-example")
        submitted = await relay.submit(req, owner="PRIVATE_OWNER")
        key = submitted.id
        worker.tick(clients)
        await worker.running[key].task
        first = relay.store.job(key)
        assert first.status == "queued" and first.usage.requests == 1
        assert (await relay.submit(req, owner="PRIVATE_OWNER")).id == key
        # A stale observation of the original queue entry must not reclaim a retry.
        assert not (observer or relay.store).claim(key, "alpha", "fixture", worker_id="stale")
        worker.tick(clients)
        assert len(hits) == 1 and key not in worker.running
        await asyncio.sleep(1.05)
        follow = Worker(Relay(relay.settings, observer)) if observer else worker
        follow.tick(clients)
        await follow.running[key].task
        result = relay.store.job(key)
        assert result.started_at == first.started_at and result.usage.requests == 2
        assert result.routing.retry.endpoint == "alpha"
        assert result.routing.retry.cause == ("timeout" if code == "timeout" else f"http_{code}")
        assert hits == ["alpha", pin or "beta"]
        assert result.status == ("failed" if repeat else "succeeded")
        stats = performance(relay.store, "general", "PRIVATE_OWNER", "reasoning")
        assert stats["alpha", "fixture"].evidence.samples == (2 if pin else 1)
        if not pin:
            assert stats["beta", "fixture"].evidence.passed == int(not repeat)
        report = dashboard.snapshot(relay.settings, relay.store.postgres)
        assert "PRIVATE_" not in json.dumps(report) and key not in json.dumps(report)
        assert report["first_attempts"] == [
            dict(
                workspace="general",
                endpoint="alpha",
                model="fixture",
                profile=None,
                jobs=1,
                first=0,
                recovered=int(not repeat),
                succeeded=int(not repeat),
            )
        ]
        first = performance(relay.store, "general", "PRIVATE_OWNER", "reasoning", first_only=True)
        assert list(first) == [("alpha", "fixture")]
        assert first["alpha", "fixture"].evidence.samples == 1
        assert first["alpha", "fixture"].evidence.passed == 0
        assert report["total"]["first"] == 0
        assert report["total"]["recovered"] == int(not repeat)
        assert report["total"]["timeouts"] == int(code == "timeout")
        assert report["retries"][0]["jobs"] == 1
        assert sum(r["samples"] for r in report["inference"]) == 2
        assert report["total"]["aligned"] == int(bool(pin))
        if repeat:
            assert report["failures"][0]["cause"] == result.routing.retry.cause


@pytest.mark.parametrize(
    "code,pin,repeat",
    [
        (503, None, False),
        (502, "alpha", True),
        ("timeout", None, False),
        (500, None, False),
        (500, "alpha", True),
    ],
)
def test_retry_is_bounded_and_attributed(tmp_path, code, pin, repeat):
    asyncio.run(exercise_recovery(setup(tmp_path), code, pin, repeat))


def test_retry_policy(tmp_path):
    relay = setup(tmp_path)
    for code in (400, 401, 429, 500):
        result = asyncio.run(once(relay, request(), lambda r: httpx.Response(code)))
        assert result.status == "failed" and not result.routing.retry
    test = asyncio.run(once(relay, request(purpose="test"), lambda r: httpx.Response(502)))
    assert test.status == "failed" and not test.routing.retry
    cfg = relay.settings.model_dump()
    cfg["endpoints"]["alpha"]["models"]["fixture"]["input_micros_per_million"] = 1
    with pytest.raises(ValueError, match="unmetered"):
        Settings.model_validate(cfg)


def test_retry_cancellation_and_deadline(tmp_path):
    relay = setup(tmp_path)
    first = asyncio.run(once(relay, request(), lambda r: httpx.Response(502)))
    assert relay.store.cancel(first.id).status == "cancelled"
    second = asyncio.run(once(relay, request(), lambda r: httpx.Response(503)))
    with relay.store.connect() as conn:
        conn.execute("UPDATE jobs SET started_at=started_at-700 WHERE id=?", (second.id,))
    Worker(relay).tick({})
    assert relay.store.job(second.id).failure_kind == "timeout"
    assert not relay.store.pending()


def test_context_fit_and_segment_integrity(tmp_path):
    relay = setup(tmp_path)
    small = relay.settings.endpoints["alpha"]
    small.models["fixture"].context_tokens = 4096
    data = "example evidence " * 820
    req = job("reviewer", review_text=data)
    chosen = asyncio.run(
        once(
            relay,
            req.model_copy(update={"endpoint": None, "model": None}),
            lambda r: completion("ok"),
        )
    )
    assert chosen.endpoint == "beta" and chosen.routing.reason == "context_fit"
    pieces = []

    def handler(req):
        msg = json.loads(req.content)["messages"][-1]["content"]
        if "Synthesize" in msg:
            assert msg.count("segment result") == len(pieces)
            return completion("done")
        pieces.append(json.loads(msg.split("evidence (JSON)\n")[1]))
        return completion("segment result")

    split = asyncio.run(once(relay, req, handler))
    assert split.result == "done" and split.routing.segments == len(pieces) > 1
    assert split.usage.requests == len(pieces) + 1 and "".join(pieces) == data
    relay.settings.max_turns = 2
    blocked = asyncio.run(once(relay, req, lambda r: pytest.fail("unexpected request")))
    assert blocked.failure_kind == "context" and not blocked.usage.requests
    plain = request(endpoint="alpha").model_copy(update={"task": data})
    refused = asyncio.run(once(relay, plain, lambda r: pytest.fail("never split instructions")))
    assert refused.failure_kind == "context" and not refused.usage.requests


def test_breaker_is_scoped_and_recovers(tmp_path):
    relay = setup(tmp_path)
    for _ in range(3):
        submit_sample(relay.store, "alpha", "endpoint request timed out", owner=None)

    def health():
        return route_health(relay.store, "general", None, None)

    assert health().paused == {("alpha", "fixture")}
    assert asyncio.run(once(relay, request(), lambda r: completion("ok"))).endpoint == "beta"
    with relay.store.connect() as conn:
        conn.execute("UPDATE jobs SET finished_at=finished_at-121 WHERE endpoint='alpha'")
    assert health().recovering == {("alpha", "fixture")}
    probe = asyncio.run(once(relay, request(), lambda r: completion("ok")))
    assert probe.routing.reason == "recovery_probe" and not health().recovering


def test_adaptive_default_and_privacy(tmp_path):
    relay = setup(tmp_path)
    for _ in range(5):
        sample(relay, "beta")
        sample(relay, "alpha", purpose="test")
    suggestion = recommend(relay, {"general": None}, "reasoning", None, None, 100, 128)[0]
    assert suggestion.endpoint == "beta"
    assert asyncio.run(once(relay, request(), lambda r: completion("ok"))).endpoint == "beta"
    pinned = asyncio.run(once(relay, request(endpoint="alpha"), lambda r: completion("ok")))
    assert pinned.routing.pin_assessment == "different"
    assert dashboard.snapshot(relay.settings, None)["total"]["different"] == 1


def test_capacity_file_and_timeout(tmp_path, monkeypatch):
    cfg = GpuAdmission(
        directory=str(tmp_path), gpu_ids=[0], runtime_id="a", capacity_file=str(tmp_path / "hint")
    )
    hint = tmp_path / "hint"
    hint.write_text(json.dumps(dict(runtime_id="a", startup_s=90, state="unleased")))
    assert capacity_hint(cfg) == ("unleased", 90)
    relay = setup(tmp_path)
    route = relay.routes(request())[0]
    route.config.gpu_admission = cfg
    route.config.adaptive_timeout_s = 200
    monkeypatch.setattr(reliability, "gpu_admission", lambda c: "unleased")
    assert reliability.duration(route, 1280, None) == 160
    assert reliability.duration(route, 1280, 100) == 200
    os.utime(hint, (time.time() - 30,) * 2)
    assert capacity_hint(cfg) == ("unknown", 0)
    hint.write_text("{}")
    assert capacity_hint(cfg) == ("unknown", 0)


def test_mcp_client_label_and_unknown_cost(tmp_path):
    from mcp.server.fastmcp.exceptions import ToolError

    from agentrelay.mcp_server import create_server

    relay = setup(tmp_path)
    local = create_server(relay)

    async def verify():
        args = {"workspace": "general", "task": "PRIVATE_TASK", "orchestrator": "codex"}
        _, result = await local.call_tool("submit_text_completion", args)
        with pytest.raises(ToolError):
            await local.call_tool(
                "submit_text_completion", dict(args, orchestrator="PRIVATE_OWNER")
            )
        worker = Worker(relay)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: completion("ok"))
        ) as client:
            worker.tick({"alpha": client, "beta": client})
            await worker.running[result["id"]].task
        report = dashboard.snapshot(relay.settings, None)
        assert report["callers"][0]["name"] == "codex"
        assert report["callers"][0]["first"] == 1
        assert report["total"]["priced"] == 0 and "PRIVATE_" not in json.dumps(report)

    asyncio.run(verify())


def test_retry_reserves_budget_before_second_call(tmp_path):
    relay = setup(tmp_path)
    relay.settings.workspaces["general"].budget.daily_tokens = 3000
    hits = []

    def handler(req):
        hits.append(1)
        return httpx.Response(503)

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            clients = {"alpha": client, "beta": client}
            worker = Worker(relay)
            key = (await relay.submit(request())).id
            worker.tick(clients)
            await worker.running[key].task
            await asyncio.sleep(1.05)
            worker.tick(clients)
            await worker.running[key].task
            result = relay.store.job(key)
            assert result.failure_kind == "budget" and len(hits) == 1
            assert result.usage.requests == 1

    asyncio.run(verify())


def test_policy_model_and_no_replay_after_first_turn(tmp_path):
    from test_integration import call, response

    relay = setup(tmp_path)

    def stop(reason):
        return response({"choices": [{"finish_reason": reason, "message": {}}]})

    for code, kind in [("length", "model"), ("content_filter", "policy")]:
        result = asyncio.run(once(relay, request(), lambda r: stop(code)))
        assert result.failure_kind == kind and not result.routing.retry
    relay.settings.workspaces["demo"].local_recovery = ["alpha", "beta"]
    sent = []

    def handler(req):
        sent.append(req)
        if len(sent) == 1:
            return completion("", [call("read", "read_file", path="app.py")])
        return httpx.Response(503)

    result = asyncio.run(once(relay, JobRequest(workspace="demo", task="read"), handler))
    assert result.status == "failed" and len(sent) == 2 and not result.routing.retry


def test_recommendation_matches_profile_and_dispatch_limits(tmp_path):
    from agentrelay.mcp_server import create_server

    relay = setup(tmp_path)
    for endpoint in relay.settings.endpoints.values():
        endpoint.models["fixture"].context_tokens = 4096
    server = create_server(relay)

    async def lookup(**kwargs):
        _, result = await server.call_tool(
            "recommend_delegation", {"workspace": "general", "category": "reasoning", **kwargs}
        )
        return result["result"]

    assert asyncio.run(lookup())[0]["profile"] in ("reasoner", "architect", "planner")
    for profile in ("reviewer", "document", "analyst"):
        assert asyncio.run(lookup(profile=profile))[0]["profile"] == profile
    assert not asyncio.run(lookup(profile="unlisted"))
    assert not asyncio.run(lookup(input_tokens=3000, output_tokens=20))
    assert not asyncio.run(lookup(input_tokens=20, output_tokens=3000))


def test_capacity_hint_rejects_unsafe_files(tmp_path):
    hint = tmp_path / "hint"
    cfg = GpuAdmission(
        directory=str(tmp_path), gpu_ids=[0], runtime_id="a", capacity_file=str(hint)
    )
    target = tmp_path / "target"
    target.write_text(json.dumps(dict(runtime_id="a", startup_s=90, state="busy")))
    hint.symlink_to(target)
    assert capacity_hint(cfg) == ("unknown", 0)
    hint.unlink()
    hint.hardlink_to(target)
    assert capacity_hint(cfg) == ("unknown", 0)
    target.unlink()
    hint.chmod(0o666)
    assert capacity_hint(cfg) == ("unknown", 0)
    hint.chmod(0o600)
    assert capacity_hint(cfg) == ("busy", 90)
