import asyncio

import httpx
import pytest
from test_integration import completion
from test_profiles import configuration

from agentrelay.config import Settings
from agentrelay.domain import JobRequest, Usage
from agentrelay.routing import route_health, select_route
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker


def settings(tmp_path):
    cfg = configuration(tmp_path)
    cfg["endpoints"]["alpha"]["priority"] = 10
    cfg["workspaces"]["general"].update(
        endpoints=["alpha", "beta"], provider_backoff={"fallback_endpoints": ["beta"]}
    )
    return cfg


def submit_sample(store, endpoint, err=None, owner="one", workspace="general", purpose="work"):
    req = JobRequest(mode="complete", task="test", purpose=purpose, workspace=workspace)
    id_ = store.submit(req, "previous-deployment", None, 10, owner=owner)
    assert store.claim(id_, endpoint, "fixture", worker_id="test")
    store.finish(
        id_,
        "failed" if err else "succeeded",
        Usage(),
        error=err,
        failure_kind="provider" if err else None,
        worker_id="test",
    )
    return id_


def test_repeated_outages_do_not_trigger_request_replays_or_replace_pins(tmp_path):
    relay = Relay(Settings.model_validate(settings(tmp_path)), Store(tmp_path / "state"))
    worker = Worker(relay)
    hits = []

    def handler(req):
        hits.append(req.url.host)
        if req.url.host == "alpha.example.invalid":
            raise httpx.ReadTimeout("fake")
        return completion("ok")

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

            async def submit(pin=None):
                req = JobRequest(mode="complete", workspace="general", task="check", endpoint=pin)
                item = await relay.submit(req, owner="one")
                worker.tick({"alpha": client, "beta": client})
                await worker.running[item.id].task
                return relay.store.job(item.id)

            for _ in range(3):
                submit_sample(relay.store, "beta")
            for _ in range(3):
                worker.cooldown_until.clear()
                failed = await submit()
                assert failed.error == "endpoint request timed out"
            assert hits == ["alpha.example.invalid"] * 3
            worker.cooldown_until.clear()
            redirected = await submit()
            assert redirected.routing.reason == "provider_backoff"
            assert redirected.model == "fixture" and redirected.endpoint == "beta"
            assert redirected.status == "succeeded" and len(hits) == 4
            assert (await submit("alpha")).endpoint == "alpha"
            assert len(hits) == 5

    asyncio.run(verify())


def exercise_health(store, config):
    policy = config.workspaces["general"].provider_backoff

    def health():
        return route_health(store, "general", "one", policy)

    for _ in range(3):
        submit_sample(store, "alpha", "endpoint request timed out", purpose="test")
    assert not health().stats

    for _ in range(3):
        submit_sample(store, "alpha", "endpoint request timed out", owner="other")
        submit_sample(store, "alpha", "endpoint request timed out", workspace="another")
        submit_sample(store, "alpha", "request byte budget exceeded")
    assert not health().paused
    for _ in range(2):
        submit_sample(store, "alpha", "endpoint request failed or timed out")
        submit_sample(store, "beta")
    assert not health().paused and not health().proven
    submit_sample(
        store, "alpha", "endpoint returned HTTP 502; check configuration or provider logs"
    )
    assert health().paused == {("alpha", "fixture")} and not health().proven
    submit_sample(store, "beta")
    assert health().proven == {("beta", "fixture")}
    relay = Relay(config, store)
    request = JobRequest(mode="complete", workspace="general", task="check")

    def select(occupied, model=None):
        req = request.model_copy(update={"model": model})
        return select_route(req, relay.routes(req), occupied, {}, {}, {}, 0, health=health()).route

    assert select({}).endpoint == "beta"
    assert select({"beta": 1}).endpoint == "alpha"
    assert select({}, "fixture").endpoint == "alpha"
    with store.connect() as conn:
        conn.execute("UPDATE jobs SET finished_at=finished_at-3601 WHERE endpoint='alpha'")
    assert not health().paused
    submit_sample(store, "alpha", "endpoint transport failed")
    assert health().paused
    submit_sample(store, "alpha")
    assert not health().paused


def test_samples_scope_and_recovery(tmp_path):
    exercise_health(Store(tmp_path / "state"), Settings.model_validate(settings(tmp_path)))


@pytest.mark.parametrize("selection", ["explicit", "unknown"])
def test_disallowed_fallback_rejected(tmp_path, selection):
    cfg = settings(tmp_path)
    if selection == "unknown":
        cfg["workspaces"]["general"]["provider_backoff"]["fallback_endpoints"] = ["unknown"]
    else:
        cfg["endpoints"]["beta"]["selection"] = "explicit"
    with pytest.raises(ValueError, match="automatic endpoints"):
        Settings.model_validate(cfg)


def test_catalog_is_caller_scoped_and_pagination_independent(tmp_path, monkeypatch):
    from mcp.server.fastmcp.exceptions import ToolError

    from agentrelay.mcp_server import create_server
    from agentrelay.remote import RemotePrincipal

    store = Store(tmp_path / "state")
    relay = Relay(Settings.model_validate(settings(tmp_path)), store)
    server = create_server(relay, remote=True)
    identity = RemotePrincipal("one", frozenset({"general"}), True, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: identity)
    for _ in range(3):
        submit_sample(store, "alpha", "endpoint request timed out", owner="text:one")
        submit_sample(store, "beta", owner="text:one")

    async def lookup(**kwargs):
        _, data = await server.call_tool("list_inference_models", kwargs)
        return data["result"]

    first, second = asyncio.run(lookup())
    stats = first["workspace_health"]["general"]
    assert stats["advice"] == "avoid" and stats["transient_failures"] == 3
    assert 0 < stats["pause_remaining_s"] <= 3600 and stats["average_run_s"] is not None
    assert second["workspace_health"]["general"]["advice"] == "prefer"
    assert asyncio.run(lookup(endpoint="beta", workspace="general")) == [second]
    assert asyncio.run(lookup(offset=1, limit=1)) == [second]
    with pytest.raises(ToolError, match="authorized"):
        asyncio.run(lookup(workspace="demo"))
    identity = RemotePrincipal("two", frozenset({"general"}), True, False)
    assert all(r["workspace_health"]["general"]["samples"] == 0 for r in asyncio.run(lookup()))


def test_gpu_lease_probe_is_read_only_and_tolerates_stale_records(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from agentrelay.admission import gpu_admission
    from agentrelay.config import GpuAdmission

    monkeypatch.setattr(Path, "is_file", lambda path: True)
    monkeypatch.setattr("agentrelay.admission.start_ticks", lambda pid: 321)
    config = GpuAdmission(directory=str(tmp_path), gpu_ids=[0, 1], runtime_id="dual")
    assert gpu_admission(config) == "unleased"
    lease = tmp_path / "gpu-0.json"
    lease.write_text("{")
    assert gpu_admission(config) == "unknown"
    item = dict(gpu_id=0, owner_pid=50, owner_start_ticks=111, runtime_id="another")
    lease.write_text(json.dumps(item))
    assert gpu_admission(config) == "unleased" and lease.exists()
    item["owner_start_ticks"] = 321
    lease.write_text(json.dumps(item))
    assert gpu_admission(config) == "busy"
    item["runtime_id"] = "dual"
    lease.write_text(json.dumps(item))
    assert gpu_admission(config) == "unknown"
    (tmp_path / "gpu-1.json").write_text(json.dumps(dict(item, gpu_id=1)))
    assert gpu_admission(config) == "resident"


def test_gpu_admission_avoids_a_first_timeout_without_leaking_paths(tmp_path, monkeypatch):
    from agentrelay.mcp_server import create_server

    data = settings(tmp_path)
    data["endpoints"]["alpha"]["gpu_admission"] = {
        "directory": str(tmp_path),
        "gpu_ids": [0, 1],
        "runtime_id": "private-name",
    }
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))

    def busy(config):
        return "busy" if config else "unknown"

    monkeypatch.setattr("agentrelay.routing.gpu_admission", busy)
    monkeypatch.setattr("agentrelay.worker.gpu_admission", busy)
    for _ in range(3):
        submit_sample(relay.store, "beta", owner=None)
    server = create_server(relay)
    _, rows = asyncio.run(server.call_tool("list_inference_models", {"workspace": "general"}))
    assert str(tmp_path) not in str(rows) and "private-name" not in str(rows)
    assert rows["result"][0]["gpu_admission"] == "busy"
    assert rows["result"][0]["workspace_health"]["general"]["advice"] == "avoid"
    assert rows["result"][1]["workspace_health"]["general"]["advice"] == "prefer"

    async def verify():
        worker = Worker(relay)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: completion("ok"))
        ) as client:
            for endpoint in [None, "alpha"]:
                request = JobRequest(
                    mode="complete", workspace="general", task="test", endpoint=endpoint
                )
                submitted = await relay.submit(request)
                worker.tick({"alpha": client, "beta": client})
                await worker.running[submitted.id].task
                job = relay.store.job(submitted.id)
                assert job.endpoint == (endpoint or "beta")
                assert job.routing.reason == ("endpoint_pinned" if endpoint else "gpu_contention")

    asyncio.run(verify())
