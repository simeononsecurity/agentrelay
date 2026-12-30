import asyncio
import json
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from test_integration import completion
from test_profiles import execute, job
from test_tool_access import settings

from agentrelay import dashboard, tool_access
from agentrelay.config import Settings, Workspace
from agentrelay.domain import JobRequest, RelayError, Usage
from agentrelay.mcp_server import create_server
from agentrelay.planning import performance, recommend, task_class
from agentrelay.remote import RemotePrincipal
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.sync import refresh
from agentrelay.worker import Worker
from agentrelay.workspace import Snapshot


@pytest.fixture
def relay(tmp_path):
    cfg = settings(tmp_path)
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["workspaces"]["general"]["adaptive_min_samples"] = 3
    for ep in cfg["endpoints"].values():
        ep["models"]["fixture"].update(
            input_micros_per_million=1000000,
            output_micros_per_million=2000000,
            reference={"input_micros_per_million": 2000000, "output_micros_per_million": 3000000},
        )
    return Relay(Settings.model_validate(cfg), Store(Path(cfg["state_dir"])))


def test_required_lookup_and_health(relay, monkeypatch):
    server = create_server(relay)
    hits = []
    policy = {"inputs": {"topic": "approved"}, "tools": ["read_docs"], "required": ["read_docs"]}

    async def lookup(config, tool, inputs, limit):
        hits.append((tool.name, inputs))
        if len(hits) > 1:
            raise httpx.HTTPStatusError(
                "hidden",
                request=httpx.Request("GET", "https://example.invalid"),
                response=httpx.Response(429),
            )
        return "returned-evidence"

    monkeypatch.setattr(tool_access, "remote_call", lookup)

    def respond(req):
        assert b"returned-evidence" in req.content
        assert not json.loads(req.content).get("tools")
        return completion("done")

    async def check():
        for invalid in [
            {"dynamic": True},
            {"required": ["source"]},
            {"required": ["read_docs"] * 2},
        ]:
            with pytest.raises(RelayError):
                await relay.submit(job(mcp={**policy, **invalid}))
        a = await execute(relay, await relay.submit(job(mcp=policy)), respond)
        assert a.result == "done" and a.usage.requests == 1
        b = await execute(
            relay, await relay.submit(job(mcp=policy)), lambda r: pytest.fail("inference")
        )
        assert b.status == "failed" and b.usage.requests == 0 and "hidden" not in b.error
        assert hits == [("lookup", policy["inputs"])] * 2
        _, health = await server.call_tool("get_mcp_health", {"workspace": "general"})
        report = next(row for row in health["result"] if row["tool"] == "read_docs")
        assert report["calls"] == 2 and report["succeeded"] == 1 and report["average_ms"] >= 0
        assert report["issues"] == {"rate_limit": 1}
        assert tool_access.history(relay.store, b.id)[0].issue == "rate_limit"
        c = await execute(
            relay,
            await relay.submit(
                job("researcher", mcp={"inputs": policy["inputs"], "tools": ["read_docs"]})
            ),
            lambda r: completion("invented"),
        )
        assert c.status == "failed" and "successful MCP" in c.error
        assert (
            tool_access.issue_for(ExceptionGroup("safe", [tool_access.LookupFailure("quota")]))
            == "quota"
        )

    asyncio.run(check())


def sample(
    relay, ep, *, category="reasoning", succeeded=True, purpose="work", owner=None, runtime=10
):
    req = JobRequest(mode="complete", workspace="general", task="PRIVATE_TASK", purpose=purpose)
    key = relay.store.submit(req, relay.fingerprint, None, 100, owner=owner)
    assert relay.store.claim(key, ep, "fixture")
    relay.store.finish(
        key,
        "succeeded" if succeeded else "failed",
        Usage(requests=1, input_tokens=10, output_tokens=4),
        result="PRIVATE_RESULT",
        error=None if succeeded else "PRIVATE_ERROR",
        failure_kind=None if succeeded else "provider",
    )
    rates = relay.settings.endpoints[ep].models["fixture"].pricing().model_dump()
    with relay.store.connect() as conn:
        conn.execute(
            "UPDATE jobs SET routing=?, started_at=finished_at-?, "
            "submitted_at=finished_at-?-2 WHERE id=?",
            (json.dumps({"task_class": category, "pricing": rates}), runtime, runtime, key),
        )
    return key


def test_wait_uses_current_capacity_after_a_queue_burst(relay):
    ws = relay.settings.workspaces["general"]
    ws.endpoints = ["alpha"]
    ws.budget.max_concurrent = 2
    relay.settings.endpoints["alpha"].capacity = 2
    for _ in range(3):
        sample(relay, "alpha", runtime=17)
    with relay.store.connect() as conn:
        conn.execute("UPDATE jobs SET submitted_at=started_at-784")

    def estimate():
        return recommend(relay, {"general": None}, "reasoning", None, None, 10, 4)[0]

    def enqueue(owner=None):
        return relay.store.submit(job(), relay.fingerprint, None, 100, owner=owner)

    enqueue("another-owner")
    assert estimate().estimated_wait_s == 0
    first = enqueue()
    assert estimate().estimated_wait_s == 0
    assert relay.store.claim(first, "alpha", "fixture")
    enqueue()
    assert estimate().estimated_wait_s == 17
    ws.budget.max_concurrent = 1
    assert estimate().estimated_wait_s == 34


def test_planning_and_worker_agree(relay, monkeypatch):
    for i in range(3):
        sample(relay, "alpha", succeeded=i != 0)
        sample(relay, "beta", runtime=17)
        sample(relay, "beta", purpose="test", succeeded=False)
        sample(relay, "beta", category="tools")
        sample(relay, "beta", owner="other", succeeded=False)
    assert (
        performance(relay.store, "general", None, "tools")["beta", "fixture"].evidence.passed == 0
    )
    assert (
        task_class(relay.settings, job("researcher", source="wikipedia", public_query="x"))
        == "research"
    )
    assert task_class(relay.settings, JobRequest(workspace="demo", task="x")) == "coding"
    local = create_server(relay)
    remote = create_server(relay, remote=True)

    async def check():
        args = {
            "workspace": "general",
            "category": "reasoning",
            "input_tokens": 10,
            "output_tokens": 4,
        }
        _, rec = await local.call_tool("recommend_delegation", args)
        pick = rec["result"][0]
        assert pick["endpoint"] == "beta" and pick["samples"] == 3 and pick["success_rate"] == 1
        assert pick["estimated_completion_s"] == 17 and pick["estimated_wait_s"] == 0
        assert pick["estimated_cost_micros"] == 18 and pick["reference_cost_micros"] == 32
        worker = Worker(relay)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: completion("ok"))
        ) as client:
            for endpoint in [None, "alpha"]:
                request = JobRequest(
                    mode="complete", workspace="general", task="inspect", endpoint=endpoint
                )
                submitted = await relay.submit(request)
                worker.tick({"alpha": client, "beta": client})
                await worker.running[submitted.id].task
                result = relay.store.job(submitted.id)
                assert result.endpoint == (endpoint or "beta")
                assert result.routing.reason == ("endpoint_pinned" if endpoint else "task_success")
        principal = RemotePrincipal("reader", frozenset({"general"}), False, False)
        monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: principal)
        _, resp = await remote.call_tool("recommend_delegation", {"category": "reasoning"})
        assert len(resp["result"]) == 1 and resp["result"][0]["samples"] == 0
        assert resp["result"][0]["estimated_wait_s"] is None
        with pytest.raises(ToolError, match="authorized"):
            await remote.call_tool("recommend_delegation", dict(args, workspace="demo"))
        with pytest.raises(ToolError, match="authorized"):
            await remote.call_tool("get_mcp_health", {"workspace": "demo"})

    asyncio.run(check())


def test_dashboard_is_private_and_read_only(relay):
    key = sample(relay, "alpha")
    sample(relay, "alpha", succeeded=False, purpose="test")
    relay.store.submit(job(), "other", None, 10)
    with dashboard.reader(relay.settings, None) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE jobs SET result=NULL")

    async def check():
        app = dashboard.application(relay.settings, None, 8766)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766"
        ) as client:
            for path in ["/", "/app.css", "/app.js", "/metrics"]:
                res = await client.get(path)
                assert res.status_code == 200 and "no-store" in res.headers["cache-control"]
                assert "frame-ancestors 'none'" in res.headers["content-security-policy"]
                assert "PRIVATE_" not in res.text and key not in res.text
            report = res.json()
            assert report["total"]["jobs"] == 3 and report["total"]["queued"] == 1
            assert report["total"]["tokens"] == 28 and report["errors"] == {"provider": 1}
            assert report["total"]["savings"] == 28 and report["total"]["cost"] == 36
            assert len(report["live"]) == 1
            work = (await client.get("/metrics?days=1&purpose=work&workspace=general")).json()
            assert len(work["series"]) == 24 and work["total"]["jobs"] == 2 and not work["errors"]
            for headers in [
                {"host": "untrusted.invalid"},
                {"origin": "https://untrusted.invalid"},
                {"sec-fetch-site": "cross-site"},
            ]:
                assert (await client.get("/metrics", headers=headers)).status_code == 403
            for param in ["workspace=unknown", "days=999", "purpose=hidden", "days=1&days=7"]:
                assert (await client.get("/metrics?" + param)).status_code == 400
            assert (await client.post("/metrics")).status_code == 405
            assert (await client.get("/mcp")).status_code == 404

    asyncio.run(check())


def test_v5_upgrade_preserves_history_and_dashboard_never_migrates(relay):
    sample(relay, "alpha")
    with relay.store.connect() as conn:
        conn.execute("DROP INDEX audit_skip_assignment")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN skip_assignment")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN orchestrator")
        conn.execute("DROP INDEX audit_target")
        conn.execute("DROP INDEX job_outcome")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN latency_ms")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN issue")
        conn.execute("PRAGMA user_version=5")
    with pytest.raises(RelayError, match="updated worker"):
        dashboard.snapshot(relay.settings, None)
    with relay.store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
    Store(relay.store.directory).close()
    assert dashboard.snapshot(relay.settings, None)["total"]["jobs"] == 1


def test_empty_lookup_stops_research_before_inference(relay, monkeypatch):
    async def empty(*args):
        return '{"results":[]}'

    monkeypatch.setattr(tool_access, "remote_call", empty)

    async def verify():
        req = job(
            "researcher",
            mcp={
                "inputs": {"topic": "approved"},
                "tools": ["read_docs"],
                "required": ["read_docs"],
            },
        )
        res = await execute(relay, await relay.submit(req), lambda _: pytest.fail("inference"))
        assert res.status == "failed" and not res.result and res.usage.requests == 0
        assert tool_access.history(relay.store, res.id)[0].issue == "empty"
        assert res.failure_kind == "empty_evidence"
        assert not performance(relay.store, "general", None, "tools")
        report = dashboard.snapshot(relay.settings, None)
        assert not report["inference"]
        assert report["total"]["enforced"] == 1
        assert report["total"]["evidenced"] == 0
        tools = dashboard.snapshot(relay.settings, None)["tools"]
        assert next(t for t in tools if t["tool"] == "read_docs")["issues"] == {"empty": 1}

    asyncio.run(verify())


def test_busy_gpu_and_minimum_history(relay, monkeypatch):
    for _ in range(2):
        sample(relay, "alpha", succeeded=False)
        sample(relay, "beta")
    server = create_server(relay)

    async def verify():
        args = {"workspace": "general", "category": "reasoning"}
        _, base = await server.call_tool("recommend_delegation", args)
        assert base["result"][0]["endpoint"] == "alpha"
        assert base["result"][0]["success_rate"] is None
        assert base["result"][0]["estimated_wait_s"] is None
        gpu = object()
        relay.settings.endpoints["alpha"].gpu_admission = gpu
        monkeypatch.setattr(
            "agentrelay.planning.gpu_admission", lambda state: "busy" if state is gpu else "unknown"
        )
        _, shifted = await server.call_tool("recommend_delegation", args)
        assert shifted["result"][0]["endpoint"] == "beta"
        assert shifted["result"][0]["reason"] == "gpu_contention"

    asyncio.run(verify())


def test_snapshot_refresh_preserves_provenance_and_exclusions(tmp_path):
    src = tmp_path / "source"
    dest = tmp_path / "target"
    src.mkdir()

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(src),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "-q", "-b", "main")
    cfg = Workspace(path=str(dest), endpoints=["local"], include=["*.py"], exclude=["private*"])
    (src / "private.py").write_text("private")
    (src / "link.py").symlink_to("private.py")

    async def verify():
        for n in range(2):
            (src / "public.py").write_text(str(n))
            git("add", ".")
            git("commit", "-qm", "test")
            (src / "public.py").write_text("uncommitted")
            result = await refresh(cfg, src, "main")
            assert result["source"] == git("rev-parse", "HEAD") and result["updated"]
            snap = await Snapshot.open(cfg, result["snapshot"], False)
            assert list(snap.visible) == ["public.py"]
            assert await snap.original("public.py") == str(n).encode()
            if not n:
                first = result["snapshot"]
        assert not (await refresh(cfg, src, "main"))["updated"]
        assert await (await Snapshot.open(cfg, first, False)).original("public.py") == b"0"
        with pytest.raises(RelayError):
            await refresh(cfg.model_copy(update={"exclude": []}), src, "main")
        with pytest.raises(RelayError):
            await refresh(cfg.model_copy(update={"writable": True}), src, "main")
        (src / "public.py").write_text("-----BEGIN PRIVATE KEY-----")
        git("commit", "-am", "test")
        with pytest.raises(RelayError, match="private key"):
            await refresh(cfg, src, "main")

    asyncio.run(verify())


def test_skip_assignment_scope_and_dashboard(relay):
    from concurrent.futures import ThreadPoolExecutor

    from agentrelay.delegation import delegation_report, record_skip

    def send(i):
        return record_skip(
            relay.store,
            "PRIVATE_client",
            "general",
            "pin_unavailable",
            f"PRIVATE_req{i}",
            assignment_id="PRIVATE_assignment",
            orchestrator="codex",
        )

    with ThreadPoolExecutor(4) as pool:
        assert sum(r.recorded for r in pool.map(send, range(8))) == 1
    assert not send(0).recorded
    with pytest.raises(RelayError, match="orchestrator"):
        record_skip(
            relay.store,
            "PRIVATE_client",
            "general",
            "pin_unavailable",
            "changed",
            assignment_id="PRIVATE_assignment",
            orchestrator="other",
        )
    with pytest.raises(RelayError):
        record_skip(
            relay.store,
            "PRIVATE_client",
            "general",
            "capacity_busy",
            "different",
            assignment_id="PRIVATE_assignment",
            orchestrator="codex",
        )
    for client, workspace in [("second", "general"), ("PRIVATE_client", "outside")]:
        assert record_skip(
            relay.store,
            client,
            workspace,
            "pin_unavailable",
            "PRIVATE_req0",
            assignment_id="PRIVATE_assignment",
            orchestrator="opencode",
        ).recorded
    assert record_skip(relay.store, "second", "general", "service_unavailable", "old").recorded
    report = delegation_report(relay.store, "general", 1, identity="PRIVATE_client")
    assert report.skipped_by_reason == {"pin_unavailable": 1}
    assert report.skipped_by_orchestrator == {"codex": 1}
    assert report.skip_breakdown == {"pin_unavailable": {"codex": 1}}
    for purpose in ("work", "all"):
        data = dashboard.snapshot(relay.settings, None, purpose=purpose, workspace="general")
        assert "PRIVATE_" not in json.dumps(data)
        assert data["total"]["skips"] == 3 and not data["total"]["jobs"]
        assert data["skip_breakdown"] == {
            "pin_unavailable": {"codex": 1, "opencode": 1},
            "service_unavailable": {"unclassified": 1},
        }
    for purpose in ("test", "unknown"):
        assert not dashboard.snapshot(relay.settings, None, purpose=purpose)["skip_breakdown"]
    with relay.store.connect() as conn:
        for row in conn.execute("SELECT target,skip_assignment FROM remote_audit"):
            assert "PRIVATE_" not in str(tuple(row))


def test_v6_skip_upgrade_and_unknown_labels(relay, monkeypatch):
    from agentrelay import store as storage
    from agentrelay.delegation import delegation_report, record_skip

    store = relay.store
    record_skip(store, "client", "general", "no_suitable_model", "existing")
    with store.connect() as conn:
        conn.execute("DROP INDEX audit_skip_assignment")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN skip_assignment")
        conn.execute("ALTER TABLE remote_audit DROP COLUMN orchestrator")
        conn.execute("PRAGMA user_version=6")

    # Fail after both ALTERs but before the version bump. Reopening must be safe.
    with monkeypatch.context() as patch:
        patch.setattr(storage, "SKIP_SCHEMA", (*storage.SKIP_SCHEMA, "INVALID SQL"))
        with pytest.raises(sqlite3.OperationalError, match="syntax error"):
            Store(store.directory)
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        columns = {row[1] for row in conn.execute("PRAGMA table_info(remote_audit)")}
        assert {"skip_assignment", "orchestrator"}.isdisjoint(columns)
    Store(store.directory).close()
    Store(store.directory).close()
    assert not record_skip(
        store, "client", "general", "no_suitable_model", "resume", assignment_id="existing"
    ).recorded
    assert dashboard.snapshot(relay.settings, None)["skip_breakdown"] == {
        "no_suitable_model": {"unclassified": 1}
    }
    with store.connect() as conn:
        conn.execute("UPDATE remote_audit SET action='skip.PRIVATE_note',orchestrator='PRIVATE_x'")
    assert delegation_report(store, "general", 1).skip_breakdown == {"unknown": {"unclassified": 1}}
    assert "PRIVATE" not in json.dumps(dashboard.snapshot(relay.settings, None))
