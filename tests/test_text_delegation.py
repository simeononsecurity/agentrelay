import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_integration import completion
from test_release_controls import repo, settings_for

from agentrelay.config import Settings, Workspace, load_settings
from agentrelay.delegation import delegation_report, record_skip
from agentrelay.domain import JobRequest, RelayError
from agentrelay.mcp_server import create_server
from agentrelay.remote import audit_history, create_remote_app
from agentrelay.retention import expire_payloads
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker


def setup(tmp_path):
    root = tmp_path / "repo"
    repo(root)
    data = settings_for(root)
    data["workspaces"]["general"] = {
        "text_only": True,
        "endpoints": ["alpha"],
        "retention_days": 1,
        "budget": {"daily_tokens": 50000, "max_concurrent": 1},
    }
    return data


@pytest.mark.parametrize(
    "extra",
    [
        {"path": "."},
        {"include": ["*"]},
        {"writable": True},
        {"opencode": True},
        {"checks": [{"name": "check", "argv": ["make"]}]},
        {"overflow": {"endpoint": "cloud", "models": ["vendor/model"]}},
    ],
)
def test_text_configuration_rejects_repository_features(extra):
    with pytest.raises(ValueError, match="text-only"):
        Workspace(text_only=True, endpoints=["alpha"], **extra)
    with pytest.raises(ValueError):
        Workspace(endpoints=["alpha"])


def test_pathless_workspace_no_tools_or_checkout(tmp_path):
    config = tmp_path / "test.toml"
    config.write_text("""
[endpoints.local]
base_url = "https://example.invalid/v1"
[endpoints.local.models.fixture]
tools = false
[workspaces.general]
text_only = true
endpoints = ["local"]
retention_days = 1
[workspaces.general.budget]
daily_tokens = 50000
""")
    settings = load_settings(config)
    assert settings.workspaces["general"].path is None
    relay = Relay(settings, Store(tmp_path / "state"))
    worker = Worker(relay)
    request = JobRequest(mode="complete", workspace="general", task="Summarize", request_id="retry")
    seen = []

    def provider(req):
        body = json.loads(req.content)
        assert "tools" not in body
        assert body["messages"][-1]["content"] == request.task
        seen.append(body)
        return completion("done")

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            job = await relay.submit(request)
            assert job.commit is None
            worker.tick({"local": client})
            await worker.running[job.id].task
            result = relay.store.job(job.id)
            assert result.result == "done" and result.changed_paths == [] and not result.has_patch
            assert len(seen) == 1
            settings.workspaces["general"].budget.daily_tokens = 1
            blocked = await relay.submit(request.model_copy(update={"request_id": "second"}))
            worker.tick({"local": client})
            await worker.running[blocked.id].task
            assert relay.store.job(blocked.id).failure_kind == "budget" and len(seen) == 1
            assert expire_payloads(relay.store, settings, time.time() + 90000) == 2
            old = await relay.submit(request)
            assert old.id == job.id and old.artifact_expired and old.result is None
            assert delegation_report(relay.store, "general", 1).work_jobs == 2

    asyncio.run(verify())


def test_authenticated_isolation_and_purpose(tmp_path, monkeypatch):
    data = setup(tmp_path)
    data["profiles"] = {"reviewer": {"role": "reviewer"}, "photo": {"role": "vision"}}
    data["profile_sandbox"] = data["sandbox"]
    data["endpoints"]["alpha"]["models"]["fixture"]["vision"] = True
    data["workspaces"]["general"].update(profiles=["reviewer", "photo"], allow_images=True)
    data["workspaces"]["another"] = dict(data["workspaces"]["general"])
    tokens = {}
    clients = {}
    for name, scopes in [
        ("alice", ["general", "demo"]),
        ("bob", ["general", "demo"]),
        ("readonly", ["general"]),
        ("none", ["demo"]),
        ("multi", ["general", "another"]),
    ]:
        key = "TOKEN_" + name.upper()
        tokens[name] = secrets.token_urlsafe(34)
        monkeypatch.setenv(key, tokens[name])
        clients[name] = {
            "token_env": key,
            "workspaces": scopes,
            "can_submit": name != "readonly",
            "can_cancel": True,
        }
    data["remote"] = {"clients": clients}
    settings = Settings.model_validate(data)
    relay = Relay(settings, Store(tmp_path / "state"))
    server = create_server(relay, remote=True)
    app = create_remote_app(server, settings.remote, relay.store)

    @asynccontextmanager
    async def connect(name):
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                headers={"Authorization": "Bearer " + tokens[name]},
            ) as client,
            streamable_http_client("http://127.0.0.1:8765/mcp", http_client=client) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            yield session

    async def call(s, tool, **args):
        r = await s.call_tool(tool, args)
        assert not r.isError, r.content
        return r.structuredContent

    async def denied(s, tool, **args):
        r = await s.call_tool(tool, args)
        assert r.isError and "SANITIZED_SAMPLE" not in str(r.content)

    async def verify():
        async with server.session_manager.run():
            async with connect("alice") as a:
                workspaces = (await call(a, "list_allowed_workspaces"))["result"]
                general = next(w for w in workspaces if w["name"] == "general")
                assert general["text_only"] and general["commit"] is None
                assert not general["writable"] and not general["opencode"]
                await call(a, "list_inference_models")
                args = {"task": "SANITIZED_SAMPLE", "request_id": "fixed"}
                j = await call(a, "submit_text_completion", **args)
                assert j["workspace"] == "general" and j["purpose"] == "work"
                assert (await call(a, "local_complete", workspace="general", **args))["id"] == j[
                    "id"
                ]
                assert (await call(a, "find_submission", workspace="general", request_id="fixed"))[
                    "job_id"
                ] == j["id"]
                await denied(a, "submit_text_completion", task="x", workspace="demo")
                await denied(a, "submit_text_completion", task="x", endpoint="beta")
                await denied(a, "submit_workspace_job", task="x", workspace="general")
                await denied(
                    a,
                    "submit_job_batch",
                    workspace="general",
                    items=[{"task": "x", "mode": "inspect"}] * 2,
                )
                for kwargs in [{"purpose": "test"}, {"request_id": "test-probe"}]:
                    check = await call(a, "submit_text_completion", task="ping", **kwargs)
                    assert check["purpose"] == "test"
                await call(a, "submit_workspace_job", workspace="demo", task="review")
                await call(
                    a,
                    "submit_job_batch",
                    workspace="demo",
                    purpose="test",
                    items=[{"task": "x", "mode": "inspect"}] * 2,
                )
                skip = {
                    "workspace": "general",
                    "reason": "privacy_restriction",
                    "request_id": "opaque-key",
                }
                assert (await call(a, "record_delegation_skip", **skip))["recorded"]
                assert not (await call(a, "record_delegation_skip", **skip))["recorded"]
                await denied(
                    a, "record_delegation_skip", **{**skip, "reason": "workspace_mismatch"}
                )
                await denied(a, "record_delegation_skip", **{**skip, "reason": "freeform"})
                report = await call(a, "get_delegation_report", workspace="general")
                assert report["work_jobs"] == 1 and report["test_jobs"] == 2
                assert report["client_model_lookups"] == report["client_workspace_lookups"] == 1
                assert report["skipped_by_reason"] == {"privacy_restriction": 1}
                assert report["skipped_by_orchestrator"] == {"unclassified": 1}
                for reason in (
                    "pin_unavailable",
                    "capacity_busy",
                    "capability_missing",
                    "connectivity_failure",
                ):
                    params = dict(
                        workspace="general",
                        reason=reason,
                        orchestrator="codex",
                        assignment_id="opaque-key-" + reason,
                        request_id="first-" + reason,
                    )
                    assert (await call(a, "record_delegation_skip", **params))["recorded"]
                    params["request_id"] = "resume-" + reason
                    assert not (await call(a, "record_delegation_skip", **params))["recorded"]
                    await denied(
                        a, "record_delegation_skip", **{**params, "orchestrator": "freeform"}
                    )
                    await denied(
                        a, "record_delegation_skip", **{**params, "assignment_id": "bad id"}
                    )
                report = await call(a, "get_delegation_report", workspace="general")
                assert report["skip_breakdown"]["pin_unavailable"] == {"codex": 1}
                assert report["skipped_by_orchestrator"] == {"unclassified": 1, "codex": 4}
                assert (await call(a, "get_delegation_report", workspace="demo"))["test_jobs"] == 2
                assert len((await call(a, "list_recent_jobs"))["jobs"]) == 6
                profiles = await call(a, "list_agent_profiles", workspace="general")
                assert profiles["result"][0]["role"] == "reviewer"
                profile_args = {
                    "workspace": "general",
                    "task": "review",
                    "purpose": "test",
                    "assignment": {"profile": "reviewer", "review_text": "SANITIZED_SAMPLE"},
                }
                review = await call(a, "submit_profile_job", **profile_args)
                assert review["profile"] == "reviewer" and review["purpose"] == "test"
                by_profile = await call(a, "get_delegation_report", workspace="general")
                assert by_profile["tests_by_profile"] == {"reviewer": 1}
                assert by_profile["work_by_profile"] == {}
                assert profiles["result"][1]["accepts_images"]
                encoded = (
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
                )
                photo_args = {
                    **profile_args,
                    "request_id": "test-image",
                    "assignment": {"profile": "photo", "image_base64": encoded},
                }
                photo = await call(a, "submit_profile_job", **photo_args)
                assert photo["profile"] == "photo" and encoded not in str(photo)
                assert encoded not in str(await call(a, "get_job_status", job_id=photo["id"]))
            async with connect("bob") as b:
                await denied(b, "get_job_status", job_id=photo["id"])
                await denied(b, "get_job_status", job_id=review["id"])
                for tool in (
                    "get_job_status",
                    "get_job_patch",
                    "wait_for_job",
                    "get_job_progress",
                    "cancel_agent_job",
                    "watch_job",
                ):
                    await denied(b, tool, job_id=j["id"])
                await denied(b, "list_recent_jobs", before=j["id"])
                assert (await call(b, "find_submission", workspace="general", request_id="fixed"))[
                    "job_id"
                ] is None
                assert len((await call(b, "list_recent_jobs"))["jobs"]) == 3
                report = await call(b, "get_delegation_report", workspace="general")
                assert not report["work_jobs"] and not report["skipped_by_reason"]
                assert not report["skip_breakdown"] and not report["skipped_by_orchestrator"]
                assert (await call(b, "submit_text_completion", **args))["id"] != j["id"]
            for name in ("none", "readonly", "multi"):
                async with connect(name) as s:
                    await denied(s, "submit_text_completion", task="x")
                    if name != "multi":
                        await denied(s, "record_delegation_skip", **skip)
                        await denied(s, "submit_profile_job", **profile_args)
                        await denied(s, "submit_profile_job", **photo_args)
                    else:
                        assert (
                            await call(s, "submit_text_completion", workspace="another", task="x")
                        )["workspace"] == "another"
            assert relay.store.job(j["id"]).status == "queued"

    asyncio.run(verify())
    audit = audit_history(relay.store, 200).model_dump_json()
    assert "iVBORw0KGgo" not in audit
    assert "opaque-key" not in audit and "SANITIZED_SAMPLE" not in audit and "freeform" not in audit


def test_window_legacy_and_skip_idempotency(tmp_path):
    store = Store(tmp_path / "state")
    request = JobRequest(task="old", workspace="general", mode="complete")
    job = store.submit(request, "old", None, 10)
    with store.connect() as conn:
        conn.execute(
            "UPDATE jobs SET request=? WHERE id=?",
            (request.model_dump_json(exclude={"purpose"}), job),
        )
    assert record_skip(store, "client", "general", "workspace_mismatch", "id").recorded
    assert not record_skip(store, "client", "general", "workspace_mismatch", "id").recorded
    with pytest.raises(RelayError):
        record_skip(store, "client", "general", "privacy_restriction", "id")
    with pytest.raises(RelayError, match="different assignment"):
        record_skip(store, "client", "general", "workspace_mismatch", "id", assignment_id="new")
    report = delegation_report(store, "general", 1)
    assert report.unclassified_jobs == 1 and report.work_jobs == report.test_jobs == 0
    assert report.skipped_by_reason == {"workspace_mismatch": 1}
    with store.connect() as conn:
        conn.execute("UPDATE jobs SET submitted_at=0")
        conn.execute("UPDATE remote_audit SET occurred_at=0")
    report = delegation_report(store, "general", 1)
    assert report.unclassified_jobs == 0 and not report.skipped_by_reason
