import asyncio
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from agentrelay.batches import BatchRequest, BatchService
from agentrelay.config import ModelConfig, Settings, WorkspaceBudget
from agentrelay.controls import BudgetExceeded, BudgetMeter, budget_status
from agentrelay.domain import CheckResult, JobRequest, ProtectedCheckResult, RelayError, Usage
from agentrelay.evidence import evaluation_report, submit_evaluation
from agentrelay.mcp_server import create_server
from agentrelay.remote import audit_history, create_remote_app
from agentrelay.retention import expire_payloads
from agentrelay.routing import select_route
from agentrelay.service import Relay
from agentrelay.store import Store

IMAGE = "sha256:" + "1" * 64


def repo(root):
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    git("init", "-q")
    (root / "app.py").write_text("value = 1\n")
    git("add", "app.py")
    git("-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "Base")
    return git("rev-parse", "HEAD")


def settings_for(root, **extra):
    workspace = {
        "path": str(root),
        "endpoints": ["alpha", "beta"],
        "include": ["app.py"],
        "writable": True,
        "opencode": True,
        "protected_checks": [{"name": "verify", "executable": "/opt/agentrelay-checks/check"}],
    }
    workspace.update(extra)
    return {
        "sandbox": {"image": IMAGE},
        "endpoints": {
            name: {"base_url": f"https://{name}.example.invalid/v1", "models": {"fixture": {}}}
            for name in ("alpha", "beta")
        },
        "workspaces": {"demo": workspace},
    }


def test_paid_budget_reservation_race_and_settlement(tmp_path):
    store = Store(tmp_path / "state")
    config = WorkspaceBudget(daily_tokens=100, daily_spend_micros=100)
    model = ModelConfig(input_micros_per_million=1_000_000, output_micros_per_million=1_000_000)
    meters = [BudgetMeter(store, "demo", config, model) for _ in range(2)]

    def reserve(meter):
        try:
            meter.reserve(40, 35)
        except BudgetExceeded:
            return False
        return True

    with ThreadPoolExecutor(2) as threads:
        admitted = list(threads.map(reserve, meters))
    assert admitted.count(True) == 1
    assert budget_status(store, "demo", config).accounted_tokens == 75
    winner = meters[admitted.index(True)]
    winner.settle((7, 8))
    assert budget_status(store, "demo", config).estimated_spend_micros == 15
    winner.reserve(40, 35)
    winner.settle((None, None))
    assert budget_status(store, "demo", config).accounted_tokens == 90
    with pytest.raises(BudgetExceeded):
        winner.reserve(7, 7)


def test_provider_is_never_called_if_budget_refuses_reservation(tmp_path):
    from agentrelay.providers import Provider

    store = Store(tmp_path / "state")
    settings = Settings.model_validate(settings_for(tmp_path))
    meter = BudgetMeter(store, "demo", WorkspaceBudget(daily_tokens=100), ModelConfig())

    async def verify():
        def unexpected(_):
            pytest.fail("provider got an unreserved request")

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            provider = Provider(client, settings.endpoints["alpha"], meter)
            with pytest.raises(BudgetExceeded):
                await provider.turn("fixture", "system", [{"role": "user", "content": "task"}], [])

    asyncio.run(verify())


def test_retention_pins_queued_dependencies_and_keeps_retry_identity(tmp_path):
    root = tmp_path / "repo"
    commit = repo(root)
    settings = Settings.model_validate(settings_for(root, retention_days=1))
    relay = Relay(settings, Store(tmp_path / "state"))
    book = BatchService(relay)
    original = BatchRequest.model_validate(
        {
            "workspace": "demo",
            "request_id": "original-batch",
            "items": [
                {"task": "private source prompt 1", "runner": "opencode"},
                {"task": "private source prompt 2", "runner": "opencode"},
            ],
        }
    )
    batch = asyncio.run(book.submit(original))
    source_ids = [job.id for job in batch.jobs]
    for source in source_ids:
        assert relay.store.claim(source, "alpha", "fixture")
        relay.store.finish(
            source,
            "succeeded",
            Usage(),
            patch="private patch",
            result="private output",
            checks=[CheckResult(name="check", output="private log", outcome="passed", exit_code=0)],
        )
    combined = relay.submit_combination("demo", source_ids, "combine-key")
    assert combined.commit == commit and combined.source_job_ids == source_ids
    future = time.time() + 2 * 86_400
    assert expire_payloads(relay.store, settings, future) == 0
    relay.store.cancel(combined.id)
    assert expire_payloads(relay.store, settings, future) == 3
    for source in source_ids:
        result = relay.store.job(source)
        assert result.artifact_expired and result.result is None
        assert result.checks[0].output == "" and result.checks[0].outcome == "passed"
        with pytest.raises(RelayError, match="has no patch"):
            relay.store.get_patch(source)
    with relay.store.connect() as conn:
        assert (
            "private source"
            not in conn.execute(
                "SELECT request FROM batches WHERE id = ?",
                (batch.id,),
            ).fetchone()[0]
        )
    assert asyncio.run(book.submit(original)).id == batch.id
    assert relay.submit_combination("demo", source_ids, "combine-key").id == combined.id
    with pytest.raises(RelayError, match="available patches"):
        relay.submit_combination("demo", source_ids)


def test_evidence_routes_only_after_complete_paired_rounds(tmp_path):
    root = tmp_path / "repo"
    fixture_commit = repo(root)
    data = settings_for(
        root,
        evaluations={"repeat": {"task": "Make the fixture pass", "commit": fixture_commit}},
        evidence_routing={"evaluation": "repeat", "min_samples": 2},
    )
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))

    async def results():
        for index in range(3):
            batch = await submit_evaluation(relay, "demo", "repeat")
            for job in batch.jobs:
                endpoint = job.requested_endpoint
                if index == 2 and endpoint == "beta":
                    relay.store.cancel(job.id)
                    continue
                assert relay.store.claim(job.id, endpoint, "fixture")
                comparison = "passed_both" if endpoint == "beta" else "regression"
                base = CheckResult(name="verify", output="", outcome="passed", exit_code=0)
                candidate = base.model_copy(update={"outcome": "failed", "exit_code": 1})
                relay.store.finish(
                    job.id,
                    "succeeded" if endpoint == "beta" else "failed",
                    Usage(),
                    protected_checks=[
                        ProtectedCheckResult(
                            name="verify",
                            base=base,
                            candidate=base if endpoint == "beta" else candidate,
                            comparison=comparison,
                            image_id=IMAGE,
                        )
                    ],
                )
        (root / "app.py").write_text("value = 1\n# later workspace commit\n")
        subprocess.run(["git", "-C", str(root), "add", "app.py"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-qm",
                "Later revision",
            ],
            check=True,
        )
        return await evaluation_report(relay, "demo", "repeat")

    report = asyncio.run(results())
    assert report.commit == fixture_commit
    evidence = {(row.endpoint, row.model): row for row in report.routes}
    assert [row.samples for row in report.routes] == [2, 2]
    request = JobRequest(
        task="Improve fixture", workspace="demo", mode="propose", runner="opencode"
    )
    routes = relay.routes(request)
    without = select_route(request, routes, {}, {}, {}, {}, 1, evidence=evidence, min_samples=3)
    with_evidence = select_route(
        request, routes, {}, {}, {}, {}, 1, evidence=evidence, min_samples=2
    )
    assert without.route.endpoint == "alpha"
    assert with_evidence.route.endpoint == "beta"
    assert with_evidence.decision.reason == "benchmark_pass_rate"


def test_authenticated_mcp_filters_resources_and_aliases(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    commit = repo(root)
    data = settings_for(root, retention_days=1, checks=[{"name": "unit", "argv": ["make"]}])
    data["workspaces"]["other"] = {**data["workspaces"]["demo"], "endpoints": ["beta"]}
    data["workspaces"]["demo"]["endpoints"] = ["alpha"]
    tokens = {name: secrets.token_urlsafe(32) for name in ("ONE", "TWO")}
    for label, token in tokens.items():
        monkeypatch.setenv(f"RELEASE_TOKEN_{label}", token)
    data["remote"] = {
        "clients": {
            "one": {"token_env": "RELEASE_TOKEN_ONE", "workspaces": ["demo"], "can_submit": True},
            "two": {"token_env": "RELEASE_TOKEN_TWO", "workspaces": ["other"]},
        }
    }
    settings = Settings.model_validate(data)
    relay = Relay(settings, Store(tmp_path / "state"))
    private = asyncio.run(relay.submit(JobRequest(task="secret task", workspace="other")))
    private_batch = asyncio.run(
        BatchService(relay).submit(
            BatchRequest.model_validate(
                {
                    "workspace": "other",
                    "items": [
                        {"task": "secret a", "runner": "opencode"},
                        {"task": "secret b", "runner": "opencode"},
                    ],
                }
            )
        )
    )
    expired = asyncio.run(relay.submit(JobRequest(task="old payload", workspace="other")))
    assert relay.store.claim(expired.id, "beta", "fixture")
    relay.store.finish(expired.id, "succeeded", Usage(), result="old payload", patch="old patch")
    with relay.store.connect() as conn:
        conn.execute(
            "UPDATE jobs SET finished_at = ? WHERE id = ?",
            (time.time() - 172_800, expired.id),
        )
    server = create_server(relay, remote=True)
    app = create_remote_app(server, settings.remote, relay.store)

    async def exercise():
        transport = httpx.ASGITransport(app=app)

        async def caller(label):
            async with (
                httpx.AsyncClient(
                    transport=transport,
                    headers={"Authorization": f"Bearer {tokens[label]}"},
                ) as client,
                streamable_http_client("http://127.0.0.1:8765/mcp", http_client=client) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                available = {tool.name for tool in (await session.list_tools()).tools}
                assert {
                    "get_job_status",
                    "job_status",
                    "submit_combined_patch_verification",
                } <= available
                models = await session.call_tool("list_inference_models", {})
                listing = await session.call_tool("list_allowed_workspaces", {})
                (workspace,) = listing.structuredContent["result"]
                assert workspace["name"] == ("demo" if label == "ONE" else "other")
                assert workspace["opencode"] is True
                assert workspace["checks"] == ["unit"]
                assert workspace["protected_checks"] == ["verify"]
                assert workspace["commit"] == commit
                assert str(root) not in str(workspace)
                assert "argv" not in workspace and "executable" not in workspace
                assert [route["endpoint"] for route in models.structuredContent["result"]] == [
                    "alpha" if label == "ONE" else "beta",
                ]
                if label == "TWO":
                    status = await session.call_tool("get_job_status", {"job_id": private.id})
                    assert not status.isError
                    retired = await session.call_tool("get_job_status", {"job_id": expired.id})
                    assert not retired.isError
                    assert retired.structuredContent["artifact_expired"]
                    assert retired.structuredContent["result"] is None
                    assert (
                        await session.call_tool(
                            "submit_workspace_job",
                            {
                                "task": "new",
                                "workspace": "other",
                            },
                        )
                    ).isError
                    return
                for tool, args in (
                    ("job_status", {"job_id": private.id}),
                    ("get_job_progress", {"job_id": private.id}),
                    ("find_submission", {"workspace": "other", "request_id": "not-visible"}),
                    ("get_job_patch", {"job_id": private.id}),
                    ("cancel_agent_job", {"job_id": private.id}),
                    ("wait_for_job", {"job_id": private.id}),
                    ("get_job_batch_status", {"batch_id": private_batch.id}),
                    ("list_recent_jobs", {"before": private.id}),
                    ("get_endpoint_scorecards", {"workspace": "other"}),
                    ("get_endpoint_scorecards", {}),
                    ("check_inference_endpoint", {"endpoint": "beta"}),
                    ("submit_text_completion", {"task": "no workspace"}),
                    (
                        "submit_combined_patch_verification",
                        {
                            "workspace": "other",
                            "job_ids": [job.id for job in private_batch.jobs],
                        },
                    ),
                ):
                    denied = await session.call_tool(tool, args)
                    assert denied.isError
                    assert (
                        "unknown pagination cursor"
                        if tool == "list_recent_jobs"
                        else "client is not authorized"
                    ) in str(denied.content)
                    assert "secret task" not in str(denied.content)
                submitted = await session.call_tool(
                    "submit_workspace_job",
                    {
                        "task": "allowed",
                        "workspace": "demo",
                        "request_id": "fixed-key",
                    },
                )
                assert not submitted.isError
                page = await session.call_tool("list_recent_jobs", {})
                assert len(page.structuredContent["jobs"]) == 1

        async with server.session_manager.run():
            await asyncio.gather(caller("ONE"), caller("TWO"))

    asyncio.run(exercise())
    assert relay.store.job(private.id).status == "queued"
    entries = audit_history(relay.store, 100).entries
    assert {"one", "two"} == {entry.client_id for entry in entries}
    assert any(entry.outcome == "denied" for entry in entries)
    assert not any(token in str(entries) for token in tokens.values())


def test_workspace_discovery_survives_missing_checkout(tmp_path):
    root = tmp_path / "repo"
    commit = repo(root)
    data = settings_for(root)
    data["workspaces"]["missing"] = {**data["workspaces"]["demo"], "path": str(root / "absent")}
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    server = create_server(relay)
    _, listing = asyncio.run(server.call_tool("list_workspaces", {}))
    assert {row["name"]: row["commit"] for row in listing["result"]} == {
        "demo": commit,
        "missing": None,
    }


def test_remote_credentials_cannot_reuse_inference_credentials(tmp_path, monkeypatch):
    from pydantic import ValidationError

    settings = settings_for(tmp_path)
    settings["endpoints"]["alpha"]["key_env"] = "PROVIDER_VALUE"
    settings["remote"] = {
        "clients": {"reader": {"token_env": "PROVIDER_VALUE", "workspaces": ["demo"]}},
    }
    with pytest.raises(ValidationError, match="must be distinct"):
        Settings.model_validate(settings)
    settings["remote"]["clients"]["reader"]["token_env"] = "REMOTE_VALUE"
    shared = secrets.token_urlsafe(32)
    monkeypatch.setenv("PROVIDER_VALUE", shared)
    monkeypatch.setenv("REMOTE_VALUE", shared)
    with pytest.raises(ValidationError, match="must be distinct"):
        Settings.model_validate(settings)


def test_workspace_limit_leaves_other_work_eligible(tmp_path):
    import json

    from agentrelay.worker import Worker

    root = tmp_path / "repo"
    repo(root)
    data = settings_for(root, budget={"max_concurrent": 1})
    data["workspaces"]["other"] = {**data["workspaces"]["demo"], "budget": {}}
    data["endpoints"]["alpha"]["capacity"] = 3
    settings = Settings.model_validate(data)
    relay = Relay(settings, Store(tmp_path / "state"))

    async def verify():
        started = asyncio.Queue()
        release = asyncio.Event()
        stop = asyncio.Event()

        async def handler(request):
            await started.put(json.loads(request.content)["messages"][-1]["content"])
            await release.wait()
            return httpx.Response(200, stream=Body())

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"choices":[{"finish_reason":"stop","message":{"content":"done"}}]}'

        tasks = [("one", "demo"), ("two", "demo"), ("other", "other")]
        jobs = [
            await relay.submit(JobRequest(task=text, workspace=workspace, endpoint="alpha"))
            for text, workspace in tasks
        ]
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            assert {await asyncio.wait_for(started.get(), 3) for _ in range(2)} == {"one", "other"}
            assert relay.store.job(jobs[1].id).status == "queued"
            release.set()
            assert await asyncio.wait_for(started.get(), 3) == "two"
            completed = await asyncio.gather(*(relay.wait(job.id, 4) for job in jobs))
            assert all(job.status == "succeeded" for job in completed)
        finally:
            stop.set()
            await worker

    asyncio.run(verify())


def test_worker_persists_combined_conflicts_without_inference(tmp_path, monkeypatch):
    from agentrelay.combined import CombinedResult
    from agentrelay.worker import Worker

    root = tmp_path / "repo"
    commit = repo(root)
    settings = Settings.model_validate(settings_for(root))
    relay = Relay(settings, Store(tmp_path / "state"))
    source_ids = []
    for label in ("one", "two"):
        job = JobRequest(task=label, workspace="demo", mode="propose", runner="opencode")
        job_id = relay.store.submit(job, relay.fingerprint, commit, settings.max_queue)
        assert relay.store.claim(job_id, "alpha", "fixture")
        relay.store.finish(job_id, "succeeded", Usage(), patch="source diff")
        source_ids.append(job_id)

    async def verify():
        async def fake_combine(snapshot, patches, sandbox, state_dir):
            assert [patch.id for patch in patches] == source_ids
            assert snapshot.writable and state_dir == relay.store.directory
            return CombinedResult(conflicts=["app.py"])

        def unexpected(_):
            pytest.fail("offline combination attempted inference")

        monkeypatch.setattr("agentrelay.worker.combine", fake_combine)
        combined = relay.submit_combination("demo", source_ids)
        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(unexpected),
            )
        )
        try:
            result = await relay.wait(combined.id, 4)
            assert result.status == "failed"
            assert result.failure_kind == "conflict"
            assert result.merge_conflicts == ["app.py"]
            assert result.endpoint is None and result.usage.requests == 0
            assert result.source_job_ids == source_ids
        finally:
            stop.set()
            await worker

    asyncio.run(verify())
