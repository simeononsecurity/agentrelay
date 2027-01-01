import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest
from test_integration import completion, run_git

from agentrelay.batches import BatchRequest, BatchService
from agentrelay.config import Settings
from agentrelay.controls import budget_status
from agentrelay.delegation import delegation_report, record_skip
from agentrelay.domain import JobRequest, Usage
from agentrelay.mcp_server import create_server
from agentrelay.postgres import postgres_sql
from agentrelay.remote import RemotePrincipal, audit, audit_history
from agentrelay.scorecards import scorecards
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.window import slots
from agentrelay.worker import Worker


@pytest.fixture
def postgres(tmp_path):
    base = os.getenv("AGENTRELAY_TEST_POSTGRES_DSN")
    if not base:
        pytest.skip("requires a PostgreSQL test database")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    schema = f"agentrelay_test_{uuid4().hex}"
    config = conninfo_to_dict(base)
    options = f"{config.get('options', '')} -c search_path={schema}"
    isolated = make_conninfo(base, options=options)
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        first = second = None
        try:
            first = Store(tmp_path / "first", postgres_dsn=isolated)
            second = Store(tmp_path / "second", postgres_dsn=isolated)
            yield first, second
        finally:
            if second:
                second.close()
            if first:
                first.close()
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_json_extraction_ignores_spacing():
    sql = "SELECT json_extract(request,'$.endpoint'), json_extract(routing, '$.retry.model')"
    assert (
        postgres_sql(sql)
        == "SELECT (request::jsonb #>> '{endpoint}'), (routing::jsonb #>> '{retry,model}')"
    )


def test_postgres_operator_metrics(postgres):
    from agentrelay import dashboard, tool_access
    from agentrelay.planning import performance

    a, _ = postgres
    config = Settings.model_validate(
        {
            "endpoints": {"local": {"base_url": "https://example.invalid", "models": {"m": {}}}},
            "workspaces": {
                "general": {"text_only": True, "endpoints": ["local"], "submission_waves": 1}
            },
        }
    )
    req = JobRequest(mode="complete", workspace="general", task="hidden")
    key = a.submit(req, "fixture", None, 10)
    with a.connect() as conn:
        assert slots(conn, config, "general", "local") == 1
    assert a.claim(key, "local", "m", worker_id="test")
    with a.connect() as conn:
        assert slots(conn, config, "general", "local") == 0
    a.finish(key, "succeeded", Usage(input_tokens=42, output_tokens=2), worker_id="test")
    report = dashboard.snapshot(config, a.postgres)
    assert report["total"]["tokens"] == 44
    assert not performance(a, "general", None, "tools")
    with dashboard.reader(config, a.postgres) as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        assert not tool_access.health_rows(conn, "general", 0, 10)


def test_postgres_session_checks_across_workers(postgres):
    from agentrelay.profiles import history

    a, b = postgres
    settings = Settings.model_validate(
        {
            "endpoints": {"local": {"base_url": "https://example.invalid", "models": {"m": {}}}},
            "profiles": {"reasoner": {"role": "reasoner"}},
            "workspaces": {
                "general": {
                    "text_only": True,
                    "endpoints": ["local"],
                    "profiles": ["reasoner"],
                    "session_turns": 1,
                    "retention_days": 1,
                }
            },
        }
    )
    request = JobRequest(
        mode="complete",
        task="first",
        workspace="general",
        assignment={"profile": "reasoner"},
        endpoint="local",
        model="m",
    )
    first = a.submit(request, settings.fingerprint(), None, 10, owner="one")
    assert a.claim(first, "local", "m", worker_id="test")
    a.finish(first, "succeeded", Usage(), result="answer", worker_id="test")
    follow = JobRequest(
        mode="complete",
        task="next",
        workspace="general",
        assignment={"profile": "reasoner", "parent_job_id": first},
        endpoint="local",
        model="m",
    )
    assert history(b, settings, follow, "one")[-1]["content"] == "answer"


def test_postgres_text_reports_and_private_listing(postgres):
    a, b = postgres
    for who in ("one", "two"):
        request = JobRequest(mode="complete", workspace="general", task="summary")
        a.submit(request, "settings", None, 10, owner=who)
    with ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(record_skip, db, "one", "general", "privacy_restriction", "same")
            for db in (a, b)
        ]
    assert sum(f.result().recorded for f in futures) == 1
    page = b.jobs(
        10, None, None, workspaces=frozenset({"general"}), private_owners={"general": "one"}
    )
    assert len(page.jobs) == 1 and page.jobs[0].purpose == "work"
    report = delegation_report(a, "general", 1, identity="one", owner="one")
    assert report.work_jobs == 1 and report.skipped_by_reason == {"privacy_restriction": 1}
    with ThreadPoolExecutor(2) as pool:
        resumed = [
            pool.submit(
                record_skip,
                db,
                "one",
                "general",
                "capacity_busy",
                f"send-{i}",
                assignment_id="stable",
                orchestrator="hermes",
            )
            for i, db in enumerate((a, b))
        ]
    assert sum(f.result().recorded for f in resumed) == 1
    assert delegation_report(b, "general", 1, identity="one").skip_breakdown == {
        "privacy_restriction": {"unclassified": 1},
        "capacity_busy": {"hermes": 1},
    }


def test_postgres_v6_upgrade_preserves_skip_identity(postgres, monkeypatch):
    from agentrelay import store as storage
    from agentrelay.postgres import DatabaseError

    store, other = postgres
    record_skip(store, "one", "general", "privacy_restriction", "assignment")
    with store.connect() as conn:
        conn.execute("ALTER TABLE remote_audit DROP COLUMN skip_assignment")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN orchestrator")
        conn.execute("UPDATE agentrelay_schema_version SET version=6")
    with monkeypatch.context() as patch:
        patch.setattr(storage, "SKIP_SCHEMA", (*storage.SKIP_SCHEMA, "INVALID SQL"))
        with pytest.raises(DatabaseError):
            other.initialize_postgres()
    with store.connect() as conn:
        assert conn.execute("SELECT version FROM agentrelay_schema_version").fetchone()[0] == 6
    other.initialize_postgres()
    other.initialize_postgres()
    assert not record_skip(
        store, "one", "general", "privacy_restriction", "retry", assignment_id="assignment"
    ).recorded
    assert delegation_report(other, "general", 1, identity="one").skip_breakdown == {
        "privacy_restriction": {"unclassified": 1}
    }


def test_postgres_claim_is_atomic_and_expired_worker_is_fenced(postgres):
    first, second = postgres
    request = JobRequest(mode="complete", task="Test the lease.")
    job = first.submit(request, "same", None, 10)
    with ThreadPoolExecutor(2) as workers:
        one = workers.submit(first.claim, job, "fixture", "fixture", worker_id="one")
        two = workers.submit(second.claim, job, "fixture", "fixture", worker_id="two")
    assert sorted((one.result(), two.result())) == [False, True]
    winner, other = ("one", "two") if one.result() else ("two", "one")
    second.finish(job, "succeeded", Usage(), worker_id=other, result="foreign result")
    assert first.job(job).status == "running"
    assert first.heartbeat(winner) == {job}
    with first.connect() as conn:
        conn.execute("UPDATE jobs SET lease_expires = 0 WHERE id = ?", (job,))
    assert not first.heartbeat(winner)
    first.finish(job, "succeeded", Usage(), worker_id=winner, result="stale result")
    second.recover_running()
    result = first.job(job)
    assert result.status == "interrupted" and result.result is None
    assert not first.claim(job, "fixture", "fixture", worker_id=other)


def test_overflow_claim_rechecks_queue_age_and_saturation(postgres):
    first, second = postgres
    request = JobRequest(workspace="demo", task="Review the fixture")
    local, waiting = [first.submit(request, "same", "a" * 40, 10) for _ in range(2)]
    assert first.claim(local, "local", "fixture", worker_id="one")

    def claim(age):
        return second.claim(
            waiting,
            "cloud",
            "vendor/coder",
            worker_id="two",
            saturated=[(("local", "alias"), 1)],
            min_queue_age=age,
        )

    assert not claim(60)
    first.finish(local, "succeeded", Usage(), worker_id="one", result="done")
    assert not claim(0)
    other = first.submit(request, "same", "a" * 40, 10)
    assert first.claim(other, "alias", "fixture", worker_id="one")
    assert claim(0)


def test_submission_lookup_across_postgres_connections(postgres, tmp_path):
    writer, reader = postgres
    settings = Settings(
        endpoints={"local": {"base_url": "https://example.test/v1", "models": {"fixture": {}}}},
        workspaces={"demo": {"path": str(tmp_path), "endpoints": ["local"], "include": ["*.py"]}},
    )
    server = create_server(Relay(settings, reader))
    for key, owner in (("local-job", None), ("owned-job", "alice")):
        request = JobRequest(workspace="demo", request_id=key, task="Read the fixture")
        job_id = writer.submit(request, "fixture", "a" * 40, 10, owner=owner)
        _, lookup = asyncio.run(
            server.call_tool("find_submission", {"workspace": "demo", "request_id": key})
        )
        assert lookup == {"job_id": None if owner else job_id, "batch_id": None}


def test_workers_match_capabilities_and_share_capacity(postgres, tmp_path):
    first, second = postgres
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    (repo / "data.txt").write_text("fixture")
    run_git(repo, "add", "data.txt")
    run_git(
        repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "test"
    )
    settings = Settings(
        endpoints={
            name: {
                "base_url": f"https://{name}.example.test/v1",
                "models": {"fixture": {}},
                "pool": "shared",
            }
            for name in ("left", "right")
        },
        pools={"shared": {"capacity": 1}},
        workspaces={
            "demo": {
                "path": str(repo),
                "endpoints": ["left", "right"],
                "include": ["data.txt"],
                "budget": {"daily_tokens": 100000},
            }
        },
    )
    relay = Relay(settings, first)
    batches = BatchService(relay)

    async def verify():
        left_started, right_started, let_left_finish = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        stop = asyncio.Event()

        async def left(request):
            assert request.url.host == "left.example.test"
            left_started.set()
            await let_left_finish.wait()
            return completion("left verified")

        async def right(request):
            assert request.url.host == "right.example.test"
            right_started.set()
            return completion("right verified")

        # Submit the right job first. The left worker must skip this unsupported job.
        batch = await batches.submit(
            BatchRequest(
                workspace="demo",
                items=[
                    {"task": name, "endpoint": name, "mode": "inspect"}
                    for name in ("right", "left")
                ],
            ),
            owner="alice",
        )
        right_id, left_id = (job.id for job in batch.jobs)
        tasks = [
            asyncio.create_task(
                Worker(
                    Relay(settings.model_copy(update={"worker_endpoints": ["left"]}), first),
                ).run(stop, httpx.MockTransport(left))
            )
        ]
        try:
            await asyncio.wait_for(left_started.wait(), 4)
            tasks.append(
                asyncio.create_task(
                    Worker(
                        Relay(settings.model_copy(update={"worker_endpoints": ["right"]}), second),
                    ).run(stop, httpx.MockTransport(right))
                )
            )
            await asyncio.sleep(0.35)
            assert not right_started.is_set()
            assert second.job(right_id).status == "queued"
            assert second.readiness(20, 300) == {"database": True, "worker": True, "queue": True}
            let_left_finish.set()
            assert (await relay.wait(left_id, 5)).result == "left verified"
            assert (await relay.wait(right_id, 5)).result == "right verified"
        finally:
            stop.set()
            let_left_finish.set()
            await asyncio.gather(*tasks)

        assert batches.status(batch.id).state == "completed"
        assert not first.jobs(10, None, None, workspaces=frozenset({"demo"})).jobs
        assert (
            len(first.jobs(10, None, None, workspaces=frozenset({"demo"}), owner="alice").jobs) == 2
        )
        actual = scorecards(first, workspace="demo", restrict_owner=True, owner="alice")
        assert {route.endpoint for route in actual.routes} == {"left", "right"}
        assert budget_status(first, "demo", settings.workspaces["demo"].budget).accounted_tokens > 0
        audit(first, RemotePrincipal("fixture", frozenset({"demo"}), False, False), "verified")
        assert audit_history(second).entries[0].action == "verified"

    asyncio.run(asyncio.wait_for(verify(), 18))


def test_postgres_backoff_evidence(postgres, tmp_path):
    from test_provider_backoff import exercise_health, settings

    exercise_health(postgres[0], Settings.model_validate(settings(tmp_path)))


def test_recovery_across_workers(postgres, tmp_path):
    from test_reliability import exercise_recovery, setup

    first, second = postgres
    asyncio.run(exercise_recovery(setup(tmp_path, first), observer=second))


def test_postgres_skill_metrics(postgres, tmp_path):
    from test_profiles import execute, job
    from test_skills import configured

    from agentrelay.skills import performance

    store, _ = postgres
    relay = Relay(Settings.model_validate(configured(tmp_path)), store)

    async def verify():
        req = job(skills=["code-review"])
        submitted = await relay.submit(req, owner="one")
        result = await execute(relay, submitted, lambda request: completion("done"))
        assert result.status == "succeeded", result.error

        def report(owner):
            return performance(
                store,
                "general",
                "reasoner",
                7,
                "work",
                owner=owner,
                operator=False,
                allowed={"code-review"},
            )

        assert not report("two")
        (row,) = report("one")
        assert row.samples == row.succeeded == 1
        assert row.average_skill_tokens_estimate > 0
        assert row.skill_versions == result.routing.skill_versions

    asyncio.run(verify())


def test_postgres_matched_skill_scores(postgres, tmp_path):
    from test_skill_bundles import check_scores

    check_scores(tmp_path, postgres[0])


def test_postgres_dependency_pause_across_workers(postgres, tmp_path):
    from test_tool_access import settings

    from agentrelay import dashboard, tool_access

    cfg = settings(tmp_path)
    cfg["mcp_tools"]["read_docs"]["circuit_pause_s"] = 120
    policy = Settings.model_validate(cfg)
    first, second = postgres
    req = JobRequest(
        mode="complete",
        workspace="general",
        task="work",
        assignment={
            "profile": "reasoner",
            "mcp": {"tools": ["read_docs"], "inputs": {"topic": "example"}},
        },
    )
    key = first.submit(req, "fixture", None, 10, owner="one")
    tool_access.JobTools(policy, first, key, req).event(
        "read_docs", "failed", issue="authentication"
    )
    assert tool_access.pause_until(second, policy, "general", "read_docs", "one")
    assert not tool_access.pause_until(second, policy, "general", "read_docs", "two")
    assert any(
        r["circuit_open_until"] for r in dashboard.snapshot(policy, second.postgres)["tools"]
    )


def test_gpu_reservations_across_workers(postgres, tmp_path):
    from test_gpu_scheduling import exercise_atomic_limits, policy

    exercise_atomic_limits(*postgres, Settings.model_validate(policy(tmp_path)))
