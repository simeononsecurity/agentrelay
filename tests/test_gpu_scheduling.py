import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from test_integration import completion
from test_reliability import request

from agentrelay import admission, brokers, dashboard
from agentrelay.config import Settings
from agentrelay.mcp_server import create_server
from agentrelay.planning import recommend
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker


def policy(tmp_path):
    return dict(
        state_dir=str(tmp_path / "state"),
        max_active=3,
        global_max_active=2,
        endpoints={
            k: dict(
                base_url="https://example.invalid/v1",
                local=True,
                models={"base": {}},
                gpu_resources=ids,
            )
            for k, ids in {
                "large": ["board_a", "board_b", "remote"],
                "small": ["board_a", "remote", "cpu"],
                "peer": ["remote"],
                "other": ["other_resource"],
            }.items()
        },
        workspaces={
            "general": dict(
                text_only=True,
                endpoints=["large", "small", "peer", "other"],
                local_recovery=["large", "small", "peer"],
                budget={"max_concurrent": 2},
            )
        },
    )


def configured(tmp_path):
    cfg = policy(tmp_path)
    cfg["endpoints"]["large"].update(
        broker_health_urls={"primary": "https://example.invalid/health"},
        isolated_backend={
            "model": "private/large",
            "resources": ["board_a", "board_b"],
            "broker": "primary",
        },
    )
    cfg["endpoints"]["small"].update(
        isolated_backend={"model": "private/small", "resources": ["cpu"], "only_on_conflict": True}
    )
    cfg["endpoints"]["large"]["priority"] = 1
    cfg["endpoints"]["small"]["priority"] = 2
    return cfg


def make_relay(tmp_path, cfg):
    relay = Relay(Settings.model_validate(cfg), Store(tmp_path / "state"))
    url = "https://example.invalid/health"
    brokers.cache_file(relay.store.directory, url).write_text(json.dumps([time.time(), "ready"]))
    return relay


def test_independent_execution_while_pinned_work_waits(tmp_path):
    relay = make_relay(tmp_path, configured(tmp_path))

    async def verify():
        release = asyncio.Event()
        seen = []

        async def hold(req):
            seen.append(json.loads(req.content)["model"])
            await release.wait()
            return completion("done")

        async with httpx.AsyncClient(transport=httpx.MockTransport(hold)) as client:
            clients = dict.fromkeys(relay.settings.endpoints, client)
            worker = Worker(relay)
            a = await relay.submit(request())
            b = await relay.submit(request(endpoint="small", model="base"))
            c = await relay.submit(request())
            d = await relay.submit(request(endpoint="other"))
            worker.tick(clients)
            await asyncio.sleep(0)
            assert set(worker.running) == {a.id, c.id}
            assert seen == ["private/large", "private/small"]
            assert relay.store.job(b.id).status == relay.store.job(d.id).status == "queued"
            assert relay.store.job(a.id).routing.gpu_placement == "isolated"
            assert relay.store.job(c.id).routing.gpu_placement == "isolated"
            assert relay.store.reserved_resources(relay.settings) == {"board_a", "board_b", "cpu"}
            worker.tick(clients)
            assert len(worker.running) == 2
            report = dashboard.snapshot(relay.settings, None)
            assert all(row["available"] == 0 for row in report["capacity"])
            assert "board_a" not in json.dumps(report) and "private/" not in json.dumps(report)
            release.set()
            await asyncio.gather(*(j.task for j in worker.running.values()))
            worker.tick(clients)
            await asyncio.gather(*(j.task for j in worker.running.values()))
            assert seen[-2:] == ["base", "base"]
            assert relay.store.job(b.id).routing.gpu_placement == "shared"
            assert not relay.store.reserved_resources(relay.settings)

    asyncio.run(verify())


def test_overlapping_resources_do_not_block_unrelated_queue_entries(tmp_path):
    cfg = policy(tmp_path)
    relay = make_relay(tmp_path, cfg)

    async def verify():
        a, b, c = [await relay.submit(request(endpoint=e)) for e in ("large", "peer", "other")]
        worker = Worker(relay)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: completion("done"))
        ) as client:
            clients = dict.fromkeys(cfg["endpoints"], client)
            worker.tick(clients)
            assert set(worker.running) == {a.id, c.id}
            assert relay.store.job(b.id).status == "queued"
            await asyncio.gather(*(j.task for j in worker.running.values()))
            worker.tick(clients)
            await worker.running[b.id].task
            assert relay.store.job(b.id).status == "succeeded"

    asyncio.run(verify())


def test_cancellation_releases_only_after_processing(tmp_path):
    relay = make_relay(tmp_path, policy(tmp_path))

    async def verify():
        start = asyncio.Event()

        async def serve(_):
            start.set()
            await asyncio.Event().wait()

        a, b = [await relay.submit(request(endpoint=e)) for e in ("large", "peer")]
        worker = Worker(relay)
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            clients = dict.fromkeys(relay.settings.endpoints, client)
            worker.tick(clients)
            await asyncio.wait_for(start.wait(), 2)
            relay.store.cancel(a.id)
            worker.tick(clients)
            assert b.id not in worker.running
            await asyncio.gather(worker.running[a.id].task, return_exceptions=True)
            assert relay.store.job(a.id).status == "cancelled"
            assert not relay.store.reserved_resources(relay.settings)
            assert relay.store.job(b.id).status == "queued"

    asyncio.run(verify())


def test_recommendations_and_dashboard_use_same_reservations(tmp_path):
    relay = make_relay(tmp_path, policy(tmp_path))
    a = asyncio.run(relay.submit(request(endpoint="large")))
    assert relay.store.claim(a.id, "large", "base", settings=relay.settings)
    advice = recommend(relay, {"general": None}, "reasoning", None, None, 100, 100)
    assert advice[0].endpoint == "other" and advice[0].gpu_placement == "shared"
    report = dashboard.snapshot(relay.settings, None)
    by_name = {r["endpoint"]: r for r in report["capacity"]}
    assert by_name["peer"]["available"] == 0 and by_name["other"]["available"] == 1
    _, data = asyncio.run(
        create_server(relay).call_tool("list_inference_models", {"workspace": "general"})
    )
    peer = next(x for x in data["result"] if x["endpoint"] == "peer")
    assert peer["gpu_conflict"] and peer["workspace_health"]["general"]["advice"] == "capacity"
    assert (peer["global_active"], peer["global_capacity"]) == (1, 2)


def test_gpu_lease_and_pin_gates(tmp_path, monkeypatch):
    cfg = configured(tmp_path)
    cfg["endpoints"]["large"]["gpu_admission"] = {
        "directory": "/leases",
        "runtime_id": "fixture",
        "gpu_ids": [0, 1],
    }
    settings = Settings.model_validate(cfg)

    def place(lease, held=(), status="ready", **kw):
        monkeypatch.setattr(admission, "gpu_admission", lambda _: lease)
        return admission.placements(
            settings, set(held), {"large": {"primary": status}}, request(**kw)
        )["large"]

    assert place("resident") == "isolated"
    assert place("unleased", ["remote"]) == "isolated"
    assert place("busy") == "blocked"
    assert place("unknown", ["remote"]) == "blocked"
    assert place("resident", ["remote"], "busy") == "blocked"
    assert place("resident", ["remote"], endpoint="large") == "blocked"
    assert place("resident", ["remote"], model="base") == "blocked"
    assert place("resident", ["board_b"]) == "blocked"


@pytest.mark.parametrize(
    "changes",
    [
        {"local": False},
        {"billing": "metered"},
        {"capacity": 2},
        {"gpu_resources": ["remote", "remote"]},
        {"isolated_backend": {"model": "private/new", "resources": ["unknown"]}},
        {
            "isolated_backend": {
                "model": "private/new",
                "resources": ["board_a"],
                "broker": "unknown",
            }
        },
        {"isolated_backend": {"model": "base", "resources": ["board_a"]}},
        {"models": {"base": {"input_micros_per_million": 1}}},
    ],
)
def test_bad_backend_configuration(tmp_path, changes):
    cfg = configured(tmp_path)
    cfg["endpoints"]["large"].update(changes)
    with pytest.raises(ValueError):
        Settings.model_validate(cfg)


def exercise_atomic_limits(first, second, cfg):
    # Different workers act on stale empty snapshots.
    ids = [first.submit(request(), cfg.fingerprint(), None, 10) for _ in range(4)]

    def claim(i, ep):
        return (first if i % 2 == 0 else second).claim(
            ids[i], ep, "base", worker_id=str(i), settings=cfg, endpoint_limit=1
        )

    with ThreadPoolExecutor(2) as threads:
        a, b = threads.submit(claim, 0, "large"), threads.submit(claim, 1, "peer")
        assert sorted([a.result(), b.result()]) == [False, True]
    assert claim(2, "other")
    # An endpoint-free verification job needs only a global slot.
    assert not second.claim(ids[3], None, None, worker_id="3", settings=cfg)
    assert len(first.running_load()) == 2


def test_sqlite_atomic_conflicts(tmp_path):
    db = Store(tmp_path / "state")
    exercise_atomic_limits(db, db, Settings.model_validate(policy(tmp_path)))


def test_queue_age_does_not_consume_gpu_admission_window(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    cfg["endpoints"]["large"]["gpu_admission"] = dict(
        directory="/leases", runtime_id="fixture", gpu_ids=[0]
    )
    relay = make_relay(tmp_path, cfg)
    monkeypatch.setattr(admission, "gpu_admission", lambda _: "busy")
    worker = Worker(relay)
    job = asyncio.run(relay.submit(request(endpoint="large")))
    with relay.store.connect() as conn:
        conn.execute("UPDATE jobs SET submitted_at=submitted_at-1370 WHERE id=?", (job.id,))
    worker.tick({})
    assert relay.store.job(job.id).status == "queued"

    async def verify():
        monkeypatch.setattr(admission, "gpu_admission", lambda _: "resident")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: completion("done"))
        ) as client:
            worker.tick({"large": client})
            await worker.running[job.id].task
        result = relay.store.job(job.id)
        assert result.status == "succeeded" and result.endpoint == "large"

    asyncio.run(verify())


def test_external_busy_lease_expires_without_inference(tmp_path, monkeypatch):
    cfg = policy(tmp_path)
    cfg["endpoints"]["large"]["gpu_admission"] = dict(
        directory="/leases", runtime_id="fixture", gpu_ids=[0]
    )
    relay = make_relay(tmp_path, cfg)
    monkeypatch.setattr(admission, "gpu_admission", lambda _: "busy")
    job = asyncio.run(relay.submit(request(endpoint="large")))
    worker = Worker(relay)
    worker.tick({})
    assert relay.store.job(job.id).status == "queued"
    worker._blocked_since[job.id] -= 601
    worker.tick({})
    failed = relay.store.job(job.id)
    assert failed.status == "failed" and failed.usage.requests == 0
    assert dashboard.snapshot(relay.settings, None)["errors"]["admission"] == 1


def test_endpoint_and_workspace_caps_apply_to_isolated_replicas(tmp_path):
    cfg = configured(tmp_path)
    cfg["workspaces"]["general"]["budget"]["max_concurrent"] = 1
    relay = make_relay(tmp_path, cfg)

    async def verify():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: completion("done"))
        ) as client:
            worker = Worker(relay)
            a, b = [await relay.submit(request()) for _ in range(2)]
            worker.tick(dict.fromkeys(cfg["endpoints"], client))
            assert set(worker.running) == {a.id}
            assert not relay.store.claim(
                b.id,
                "small",
                "base",
                settings=relay.settings,
                workspace="general",
                workspace_limit=1,
            )
            assert not relay.store.claim(
                b.id, "large", "base", settings=relay.settings, endpoint_limit=1
            )
            assert relay.store.job(b.id).status == "queued"
            await worker.running[a.id].task

    asyncio.run(verify())


def test_isolation_requires_approved_scope_and_plain_text(tmp_path):
    settings = Settings.model_validate(configured(tmp_path))
    states = {"large": {"primary": "ready"}}

    def placements(held=(), **kw):
        return admission.placements(settings, set(held), states, request(**kw))

    assert placements()["small"] == "shared"
    assert placements(["board_b"])["small"] == "shared"
    assert placements(["remote"])["small"] == "isolated"
    assert placements(["remote", "cpu"])["small"] == "blocked"
    for extra in ({"mcp": {}}, {"parent_job_id": "a" * 32}, {"image_base64": "a" * 8}):
        assert (
            placements(["remote"], assignment=dict(profile="review", **extra))["large"] == "blocked"
        )
    settings.workspaces["general"].local_recovery.clear()
    assert placements(["remote"])["large"] == "blocked"
