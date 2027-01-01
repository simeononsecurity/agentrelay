import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

from test_gpu_scheduling import configured, make_relay
from test_reliability import request

from agentrelay import admission, dashboard
from agentrelay.domain import RelayError
from agentrelay.planning import recommend
from agentrelay.routing import select_route


def test_window_atomic_and_replay(tmp_path):
    cfg = configured(tmp_path)
    cfg["workspaces"]["general"]["submission_waves"] = 1
    relay = make_relay(tmp_path, cfg)

    def submit(i):
        try:
            return asyncio.run(relay.submit(request(request_id=str(i)))).id
        except RelayError as exc:
            assert "window" in str(exc)

    with ThreadPoolExecutor(4) as threads:
        ids = list(threads.map(submit, range(4)))
    assert sum(bool(i) for i in ids) == 2
    i = next(i for i, value in enumerate(ids) if value)
    assert submit(i) == ids[i]
    assert (
        recommend(relay, {"general": None}, "reasoning", None, None, 100, 100)[0].submit_slots == 0
    )
    relay.store.cancel(ids[i])
    assert submit(5)


def test_soft_route_and_pin(tmp_path):
    relay = make_relay(tmp_path, configured(tmp_path))
    req = request(preferred_model="base")
    routes = relay.routes(req)
    for r in routes:
        if r.endpoint == "small":
            r.config.models["alt"] = r.model_config
    req = request(preferred_model="alt")

    def choose(req, counts):
        return select_route(req, relay.routes(req), counts, {}, {}, {}, 0).route

    assert choose(req, {}).model == "alt"
    assert choose(req, {"small": 1}).endpoint == "large"
    assert choose(request(endpoint="large", preferred_model="alt"), {}).endpoint == "large"


def test_replica_never_uses_shared_pool(tmp_path):
    cfg = configured(tmp_path)
    cfg["endpoints"]["large"]["replica_only"] = True
    relay = make_relay(tmp_path, cfg)
    ep = relay.settings.endpoints["large"]
    for state in ("unknown", "busy", "down"):
        assert admission.placement(ep, set(), {"primary": state}, allow_isolated=True) == "blocked"
    assert admission.placement(ep, set(), {"primary": "ready"}, allow_isolated=True) == "isolated"
    assert (
        admission.placement(ep, {"board_a"}, {"primary": "ready"}, allow_isolated=True) == "blocked"
    )
    assert not relay.routes(request(endpoint="large"))


def test_queue_details_exclude_payload(tmp_path):
    relay = make_relay(tmp_path, configured(tmp_path))
    a = asyncio.run(relay.submit(request(endpoint="large")))
    assert relay.store.claim(a.id, "large", "base", settings=relay.settings)
    asyncio.run(relay.submit(request(endpoint="large")))
    data = dashboard.snapshot(relay.settings, None, purpose="work")
    assert data["queue_details"][0]["reason"] == "endpoint_capacity"
    assert "PRIVATE_PAYLOAD" not in json.dumps(data)
    assert not dashboard.snapshot(relay.settings, None, purpose="test")["queue_details"]


def test_residency_tiebreak_and_measured_performance(tmp_path):
    from agentrelay.domain import EvidenceSample
    from agentrelay.planning import Performance

    cfg = configured(tmp_path)
    cfg["endpoints"]["small"]["priority"] = 1
    relay = make_relay(tmp_path, cfg)
    signals = {"large": ("unleased", 25), "small": ("resident", 0)}

    def choose(stats, req=request()):
        return select_route(
            req,
            relay.routes(req),
            {},
            {},
            {},
            {},
            0,
            performance=stats,
            load_signals=signals,
            min_samples=5,
        )

    assert choose({}).decision.reason == "resident_model"
    assert choose({}, request(endpoint="large")).route.endpoint == "large"

    def score(name, n, sec):
        return Performance(EvidenceSample(endpoint=name, model="base", samples=10, passed=n), sec)

    stats = {("large", "base"): score("large", 10, 8), ("small", "base"): score("small", 6, 4)}
    assert choose(stats).route.endpoint == "large"
    signals["small"] = ("unknown", 0)
    stats["small", "base"] = score("small", 10, 20)
    assert choose(stats).route.endpoint == "small"
    assert choose(stats).decision.reason == "estimated_runtime"


def test_circuit_only_for_configured_endpoint(tmp_path):
    from test_provider_backoff import settings, submit_sample

    from agentrelay.config import Settings
    from agentrelay.routing import route_health
    from agentrelay.store import Store

    cfg = settings(tmp_path)
    cfg["endpoints"]["alpha"]["breaker_samples"] = 2
    settings = Settings.model_validate(cfg)
    store = Store(tmp_path / "state")
    for e in ["alpha", "beta"] * 2:
        submit_sample(store, e, "endpoint returned HTTP 502")

    def health(owner):
        return route_health(
            store,
            "general",
            owner,
            settings.workspaces["general"].provider_backoff,
            endpoints=settings.endpoints,
        )

    assert health("one").paused == {("alpha", "fixture")}
    assert not health("other").paused
    submit_sample(store, "alpha")
    assert not health("one").paused


def test_replica_pair_uses_two_verified_backends(tmp_path):
    import httpx
    from test_integration import completion

    from agentrelay.worker import Worker

    cfg = configured(tmp_path)
    cfg["endpoints"]["small"].update(
        replica_only=True,
        broker_health_urls={"secondary": "https://example.invalid/health"},
        isolated_backend={"model": "private/peer", "resources": ["remote"], "broker": "secondary"},
    )
    relay = make_relay(tmp_path, cfg)

    async def verify():
        release = asyncio.Event()
        seen = []

        async def hold(req):
            seen.append(json.loads(req.content)["model"])
            await release.wait()
            return completion("done")

        async with httpx.AsyncClient(transport=httpx.MockTransport(hold)) as client:
            worker = Worker(relay)
            jobs = [await relay.submit(request(preferred_model="base")) for _ in range(3)]
            worker.tick(dict.fromkeys(relay.settings.endpoints, client))
            await asyncio.sleep(0)
            assert seen == ["private/large", "private/peer"]
            assert relay.store.job(jobs[2].id).status == "queued"
            assert relay.store.reserved_resources(relay.settings) == {
                "board_a",
                "board_b",
                "remote",
            }
            assert "private/" not in json.dumps(dashboard.snapshot(relay.settings, None))
            release.set()
            await asyncio.gather(*(j.task for j in worker.running.values()))

    asyncio.run(verify())


def test_replica_rechecks_cache_before_claim(tmp_path):
    import time

    from agentrelay import brokers

    cfg = configured(tmp_path)
    cfg["endpoints"]["large"]["replica_only"] = True
    relay = make_relay(tmp_path, cfg)
    req = request()
    item = asyncio.run(relay.submit(req))
    decision = select_route(
        req, relay.routes(req), {}, {}, {}, {}, 0, placements={"large": "isolated"}
    ).decision
    path = brokers.cache_file(relay.store.directory, "https://example.invalid/health")
    path.write_text(json.dumps([time.time() - 30, "ready"]))
    assert not relay.store.claim(
        item.id, "large", "base", routing=decision, settings=relay.settings
    )
    path.write_text(json.dumps([time.time(), "ready"]))
    path.chmod(0o666)
    assert not relay.store.claim(
        item.id, "large", "base", routing=decision, settings=relay.settings
    )
    path.chmod(0o600)
    assert relay.store.claim(item.id, "large", "base", routing=decision, settings=relay.settings)


def test_soft_hint_excludes_remote_routes(tmp_path):
    cfg = configured(tmp_path)
    cfg["endpoints"]["peer"].update(local=False)
    cfg["endpoints"]["other"].update(billing="subscription")
    relay = make_relay(tmp_path, cfg)
    assert {r.endpoint for r in relay.routes(request(preferred_model="unknown"))} == {
        "large",
        "small",
    }
    assert relay.routes(request(endpoint="peer", model="base"))[0].endpoint == "peer"
