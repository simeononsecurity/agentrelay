import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agentrelay.config import Settings
from agentrelay.domain import JobRequest, RelayError, Usage
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker
from agentrelay.workspace import Snapshot


class Body(httpx.AsyncByteStream):
    def __init__(self, value):
        self.data = json.dumps(value).encode()

    async def __aiter__(self):
        yield self.data


def response(payload):
    return httpx.Response(200, stream=Body(payload))


def run_git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("value = 1")
    (root / "src" / "tracked.env").write_text("fixture secret")
    (root / "src" / "link").symlink_to("/etc/hosts")
    (root / "test_old.py").write_text("assert 1\n")
    run_git(root, "add", ".")
    run_git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "Initial",
    )
    (root / "src" / "app.py").write_text("value = 999\n")
    (root / "src" / "untracked.py").write_text("untracked fixture\n")
    return root


def setup(tmp_path, repo=None):
    settings = Settings.model_validate(
        {
            "max_active": 2,
            "max_turns": 6,
            "endpoints": {
                "one": {
                    "base_url": "https://one.invalid/v1",
                    "key_env": "AGENTRELAY_TEST_ONE",
                    "models": {"fixture": {}},
                },
                "two": {
                    "base_url": "https://two.invalid/proxy/v1",
                    "protocol": "anthropic",
                    "key_env": "AGENTRELAY_TEST_TWO",
                    "models": {"fixture": {}},
                },
            },
            "workspaces": {
                "code": {
                    "path": str(repo),
                    "endpoints": ["one"],
                    "include": ["src/*", "test_old.py"],
                    "exclude": ["*.env"],
                    "writable": True,
                }
            }
            if repo
            else {},
        }
    )
    return Relay(settings, Store(tmp_path / "state"))


@pytest.mark.parametrize("endpoint_name", ["one", "two"])
def test_catalog_preserves_exact_and_provider_qualified_ids(tmp_path, monkeypatch, endpoint_name):
    from agentrelay.providers import Provider

    endpoint = setup(tmp_path).settings.endpoints[endpoint_name]
    monkeypatch.setenv(endpoint.key_env, "fixture")
    expected = {"plain", "org/model", "east/shared", "west/shared", "west/org/nested"}
    missing = {"other/shared", "shared-case", "east/east/shared", "east/bad", "owner/plain"}
    endpoint.models = dict.fromkeys(expected | missing, endpoint.models["fixture"])
    entries = [
        {"id": "plain", "owned_by": "owner"},
        {"id": "org/model"},
        {"id": "east/shared", "metadata": {"provider": {"id": "east"}}},
        {"id": "shared", "metadata": {"provider": {"id": "east"}}},
        {"id": "shared", "metadata": {"provider": {"id": "west"}}},
        {"id": "shared", "metadata": {"provider": {"id": "unused"}}},
        {"id": "org/nested", "metadata": {"provider": {"id": "west"}}},
        {"id": "Shared-Case"},
        {"id": "bad", "metadata": {"provider": {"id": ["east"]}}},
        {"id": "bad", "metadata": {"provider": "east"}},
        {"id": "bad", "metadata": None},
    ]

    async def probe():
        transport = httpx.MockTransport(lambda request: response({"data": entries}))
        async with httpx.AsyncClient(transport=transport) as client:
            return await Provider(client, endpoint).models(endpoint_name)

    report = asyncio.run(probe())
    assert report.reachable
    assert report.missing_models == sorted(missing)
    assert report.served_models == sorted(expected | {entry["id"] for entry in entries})


def test_catalog_match_does_not_rewrite_inference(tmp_path, monkeypatch):
    relay = setup(tmp_path)
    endpoint = relay.settings.endpoints["one"]
    monkeypatch.setenv(endpoint.key_env, "fixture")
    endpoint.models = {"west/shared": endpoint.models["fixture"]}
    model = "west/shared"

    def handler(request):
        if request.method == "GET":
            return response({"data": [{"id": "shared", "metadata": {"provider": {"id": "west"}}}]})
        assert json.loads(request.content)["model"] == model
        return completion("verified")

    async def exercise():
        from agentrelay.providers import Provider

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = Provider(client, endpoint)
            assert (await provider.models("one")).missing_models == []
            routes = relay.routes(
                JobRequest(mode="complete", endpoint="one", model=model, task="x")
            )
            assert len(routes) == 1
            assert (await provider.turn(routes[0].model, "test", [], [])).text == "verified"

    asyncio.run(exercise())


def test_large_provider_catalog_keeps_configured_models(tmp_path, monkeypatch):
    from agentrelay.providers import Provider

    endpoint = setup(tmp_path).settings.endpoints["one"]
    monkeypatch.setenv(endpoint.key_env, "fixture")
    endpoint.models["missing"] = endpoint.models["fixture"]
    endpoint.models["west/fixture"] = endpoint.models["fixture"]
    catalog = [{"id": f"extra-{i:03d}"} for i in range(110)] + [{"id": "fixture"}]
    catalog.append({"id": "fixture", "metadata": {"provider": {"id": "west"}}})

    async def probe():
        transport = httpx.MockTransport(lambda request: response({"data": catalog}))
        async with httpx.AsyncClient(transport=transport) as client:
            return await Provider(client, endpoint).models("one")

    report = asyncio.run(probe())
    assert report.reachable
    assert report.missing_models == ["missing"]
    assert len(report.served_models) == 100
    assert set(report.served_models).intersection(endpoint.models) == {"fixture", "west/fixture"}


def completion(text, calls=None):
    return response(
        {
            "choices": [
                {
                    "finish_reason": "tool_calls" if calls else "stop",
                    "message": {"content": text, "tool_calls": calls or []},
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
    )


def call(identifier, name, **arguments):
    return {
        "id": identifier,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def test_two_endpoints_run_concurrently_with_capacity_and_distinct_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTRELAY_TEST_ONE", "fixture-openai")
    monkeypatch.setenv("AGENTRELAY_TEST_TWO", "fixture-anthropic")
    relay = setup(tmp_path)

    async def case():
        started = asyncio.Queue()
        release = asyncio.Event()
        dispatch_order = []

        async def handler(request):
            from agentrelay import USER_AGENT

            assert request.headers["user-agent"] == USER_AGENT
            payload = json.loads(request.content)
            dispatch_order.append(payload["messages"][-1]["content"])
            if request.url.host == "one.invalid":
                assert request.url.path == "/v1/chat/completions"
                assert request.headers["authorization"] == "Bearer fixture-openai"
                assert "x-api-key" not in request.headers
                await started.put("one")
                await release.wait()
                return completion("first")
            assert request.url.path == "/proxy/v1/messages"
            assert request.headers["x-api-key"] == "fixture-anthropic"
            assert "authorization" not in request.headers
            await started.put("two")
            await release.wait()
            return response(
                {
                    "content": [{"type": "text", "text": "second"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 9, "output_tokens": 2, "cache_read_input_tokens": 3},
                }
            )

        jobs = [
            await relay.submit(JobRequest(task=text, mode="complete", endpoint=name))
            for text, name in [("A", "one"), ("B", "one"), ("C", "two")]
        ]
        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            active = {await asyncio.wait_for(started.get(), 2) for _ in range(2)}
            assert active == {"one", "two"}
            assert set(dispatch_order) == {"A", "C"}
            assert relay.store.job(jobs[1].id).status == "queued"
            release.set()
            results = await asyncio.gather(*(relay.wait(job.id, 4) for job in jobs))
            assert [job.result for job in results] == ["first", "first", "second"]
            assert results[2].usage.input_tokens == 12
            assert dispatch_order[-1] == "B"
        finally:
            stop.set()
            await worker

    asyncio.run(case())


def test_workspace_proposal_is_commit_pinned_and_git_applicable(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("AGENTRELAY_TEST_ONE", "fixture")
    relay = setup(tmp_path, repo)

    async def case():
        n = 0

        async def handler(request):
            nonlocal n
            n += 1
            body = json.loads(request.content)
            if n == 1:
                return completion(
                    None,
                    [
                        call("ls", "list_files"),
                        call("read", "read_file", path="src/app.py"),
                        call("bad", "read_file", path="src/link"),
                    ],
                )
            if n == 2:
                outputs = [json.loads(message["content"]) for message in body["messages"][-3:]]
                assert outputs[0]["paths"] == ["src/app.py", "test_old.py"]
                assert outputs[1]["content"] == "value = 1"
                assert "error" in outputs[2]
                return completion(
                    None,
                    [
                        call("edit", "write_file", path="src/app.py", content="value = 2\n"),
                        call("new", "write_file", path="src/new.py", content="new = True\n"),
                        call("delete", "delete_file", path="test_old.py"),
                        call("escape", "write_file", path="src/../escape", content="blocked"),
                    ],
                )
            assert "error" in json.loads(body["messages"][-1]["content"])
            return completion("Proposed three changes.")

        with pytest.raises(RelayError, match="no configured route"):
            await relay.submit(JobRequest(task="Review", workspace="code", endpoint="two"))
        job = await relay.submit(JobRequest(task="Change value", workspace="code", mode="propose"))
        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            job = await relay.wait(job.id, 4)
            assert job.result == "Proposed three changes.", job.model_dump()
            assert job.usage.requests == 3
            assert job.changed_paths == ["src/app.py", "src/new.py", "test_old.py"]
            assert (repo / "src" / "app.py").read_text() == "value = 999\n"
            assert not (repo / "src" / "new.py").exists()
            artifact = relay.store.get_patch(job.id)
            assert artifact.commit == run_git(repo, "rev-parse", "HEAD").strip()
            patch = tmp_path / "proposal.patch"
            patch.write_text(artifact.patch)
            clean = tmp_path / "review"
            subprocess.run(["git", "clone", "-q", str(repo), str(clean)], check=True)
            run_git(clean, "apply", "--check", "-p2", str(patch))
            run_git(clean, "apply", "-p2", str(patch))
            assert (clean / "src" / "app.py").read_text() == "value = 2\n"
            assert (clean / "src" / "new.py").read_text() == "new = True\n"
            assert not (clean / "test_old.py").exists()
            snapshot = await Snapshot.open(
                relay.settings.workspaces["code"], artifact.commit, False
            )
            with pytest.raises(RelayError, match="unavailable"):
                await snapshot.invoke("write_file", {"path": "src/app.py", "content": ""})
        finally:
            stop.set()
            await worker

    asyncio.run(case())


def test_submission_idempotency_cancel_and_recovery(tmp_path):
    relay = setup(tmp_path)
    request = JobRequest(task="Task", mode="complete", request_id="stable")
    job = asyncio.run(relay.submit(request))
    assert asyncio.run(relay.submit(request)).id == job.id
    with pytest.raises(RelayError, match="different job"):
        asyncio.run(relay.submit(request.model_copy(update={"task": "Changed"})))
    other = asyncio.run(relay.submit(JobRequest(task="Other", mode="complete")))
    assert relay.store.claim(job.id, "one", "fixture")
    assert relay.store.cancel(job.id).cancel_requested
    relay.store.finish(job.id, "succeeded", Usage(), result="late result")
    cancelled = relay.store.job(job.id)
    assert cancelled.status == "cancelled" and cancelled.result is None
    assert relay.store.claim(other.id, "two", "fixture")
    with relay.store.worker_lock(), pytest.raises(RelayError, match="already owns"):
        with relay.store.worker_lock():
            pytest.fail("acquired two worker locks")
    relay.store.recover_running()
    assert relay.store.job(other.id).status == "interrupted"
    first_page = relay.store.jobs(1, None, None)
    assert first_page.jobs[0].id == other.id
    assert relay.store.jobs(1, first_page.next_before, None).jobs[0].id == job.id


@pytest.mark.parametrize("compact", [False, True])
def test_mcp_stdio_structured_tool_round_trip(tmp_path, compact):
    config = tmp_path / "agentrelay.toml"
    config.write_text("""
[endpoints.local]
base_url = "http://127.0.0.1:8080/v1"
[endpoints.local.models.fixture]
""")

    async def case():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agentrelay.cli", "--config", str(config), "mcp"]
            + (["--canonical-only"] if compact else []),
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
            await mcp.initialize()
            tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
            assert all(tool.title and tool.outputSchema for tool in tools.values())
            assert {"get_job_progress", "find_submission", "submit_workspace_job"} <= tools.keys()
            assert ("run_agent" in tools) is not compact
            assert tools["get_job_progress"].annotations.readOnlyHint
            if compact:
                assert (await mcp.call_tool("list_models", {})).isError
                assert not (await mcp.call_tool("list_inference_models", {})).isError
                return
            assert tools["job_status"].annotations.readOnlyHint
            route_list = await mcp.call_tool("list_models", {})
            assert not route_list.isError
            assert route_list.structuredContent["result"][0]["model"] == "fixture"
            result = await mcp.call_tool("local_complete", {"task": "Test", "request_id": "mcp-1"})
            assert not result.isError, result.content
            job_id = result.structuredContent["id"]
            assert result.structuredContent["status"] == "queued"
            status = await mcp.call_tool("job_status", {"job_id": job_id})
            assert not status.isError
            assert status.structuredContent["id"] == job_id
            cancelled = await mcp.call_tool("cancel_job", {"job_id": job_id})
            assert cancelled.structuredContent["status"] == "cancelled"
            invalid = await mcp.call_tool("job_status", {"job_id": "bad"})
            assert invalid.isError

    asyncio.run(case())


def test_progress_omits_job_artifacts_and_logs(tmp_path, repo):
    from agentrelay.domain import CheckResult
    from agentrelay.mcp_server import create_server

    relay = setup(tmp_path, repo)
    server = create_server(relay)

    async def case():
        lookup = {"workspace": "code", "request_id": "recover-1"}
        _, issued = await server.call_tool("submit_workspace_job", {**lookup, "task": "PRIVATE"})
        _, found = await server.call_tool("find_submission", lookup)
        assert found == {"job_id": issued["id"], "batch_id": None}
        job = {"job_id": issued["id"]}
        _, pending = await server.call_tool("get_job_progress", job)
        assert pending["queue_position"] == 1
        assert relay.store.claim(issued["id"], "one", "fixture")
        relay.store.finish(
            issued["id"],
            "failed",
            Usage(),
            failure_kind="verification",
            result="PRIVATE",
            error="PRIVATE",
            paths=["PRIVATE"],
            patch="PRIVATE",
            checks=[CheckResult(name="unit", outcome="failed", exit_code=1, output="PRIVATE")],
        )
        content, report = await server.call_tool("get_job_progress", job)
        assert report["failure_kind"] == "verification"
        assert report["has_patch"] and report["queue_position"] is None
        assert report["checks"] == {"unit": "failed"}
        assert "PRIVATE" not in repr((content, report))
        assert len(relay.store.jobs(10, None, None).jobs) == 1

    asyncio.run(case())


def test_shared_pool_and_running_cancellation(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTRELAY_TEST_ONE", "fixture")
    monkeypatch.setenv("AGENTRELAY_TEST_TWO", "fixture")
    base = setup(tmp_path)
    data = base.settings.model_dump()
    data["pools"] = {"shared": {"capacity": 1}}
    for config in data["endpoints"].values():
        config["pool"] = "shared"
    relay = Relay(Settings.model_validate(data), base.store)

    async def case():
        started = asyncio.Queue()

        async def handler(request):
            await started.put(request.url.host)
            if request.url.host == "one.invalid":
                await asyncio.Future()
            return response(
                {
                    "content": [{"type": "text", "text": "B finished"}],
                    "stop_reason": "end_turn",
                }
            )

        a = await relay.submit(JobRequest(task="A", mode="complete", endpoint="one"))
        b = await relay.submit(JobRequest(task="B", mode="complete", endpoint="two"))
        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            assert await asyncio.wait_for(started.get(), 2) == "one.invalid"
            assert relay.store.job(b.id).status == "queued"
            relay.store.cancel(a.id)
            cancelled = await relay.wait(a.id, 2)
            assert cancelled.status == "cancelled"
            assert await asyncio.wait_for(started.get(), 2) == "two.invalid"
            assert (await relay.wait(b.id, 2)).result == "B finished"
        finally:
            stop.set()
            await worker

    asyncio.run(case())


def test_anthropic_tool_results_and_ineligible_route(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("AGENTRELAY_TEST_TWO", "fixture")
    base = setup(tmp_path, repo)
    data = base.settings.model_dump()
    data["workspaces"]["code"]["endpoints"] = ["two"]
    relay = Relay(Settings.model_validate(data), base.store)

    async def case():
        async def handler(request):
            body = json.loads(request.content)
            assert request.headers["anthropic-version"] == "2023-06-01"
            assert {tool["name"] for tool in body["tools"]} == {"list_files", "read_file"}
            if len(body["messages"]) == 1:
                return response(
                    {
                        "stop_reason": "tool_use",
                        "content": [
                            {"type": "text", "text": "Reading the committed file."},
                            {
                                "type": "tool_use",
                                "id": "toolu_fixture",
                                "name": "read_file",
                                "input": {"path": "src/app.py"},
                            },
                        ],
                    }
                )
            result = body["messages"][-1]["content"][0]
            assert result["type"] == "tool_result"
            assert result["tool_use_id"] == "toolu_fixture" and not result["is_error"]
            assert json.loads(result["content"])["content"] == "value = 1"
            return response(
                {
                    "content": [{"type": "text", "text": "Committed value is 1."}],
                    "stop_reason": "end_turn",
                }
            )

        job = await relay.submit(JobRequest(task="What is value?", workspace="code"))
        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            job = await relay.wait(job.id, 3)
            assert job.result == "Committed value is 1." and job.endpoint == "two"
        finally:
            stop.set()
            await worker

    asyncio.run(case())


def test_provider_failure_has_no_replay_and_new_work_uses_another_route(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTRELAY_TEST_ONE", "fixture")
    monkeypatch.setenv("AGENTRELAY_TEST_TWO", "fixture")
    relay = setup(tmp_path)

    async def case():
        destinations = []

        async def handler(request):
            destinations.append(request.url.host)
            if request.url.host == "one.invalid":
                return httpx.Response(503, text="private diagnostic")
            return response(
                {
                    "content": [{"type": "text", "text": "Other route"}],
                    "stop_reason": "end_turn",
                }
            )

        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            first = await relay.submit(JobRequest(task="Start work", mode="complete"))
            failed = await relay.wait(first.id, 3)
            assert failed.status == "failed"
            assert "HTTP 503" in failed.error and "private diagnostic" not in failed.error
            assert failed.failure_kind == "provider"
            assert failed.routing.reason == "stable_order"
            second = await relay.submit(JobRequest(task="New work", mode="complete"))
            done = await relay.wait(second.id, 3)
            assert done.result == "Other route"
            assert done.routing.reason == "only_available"
            assert {item.endpoint: item.state for item in done.routing.candidates} == {
                "one": "cooldown",
                "two": "available",
            }
            assert destinations == ["one.invalid", "two.invalid"]
        finally:
            stop.set()
            await worker

    asyncio.run(case())


def test_opencode_policy_and_failed_check_evidence(tmp_path, repo, monkeypatch):
    from agentrelay.domain import CheckResult
    from agentrelay.sandbox import ContainerResult

    monkeypatch.setenv("AGENTRELAY_TEST_ONE", "fixture")
    relay = setup(tmp_path, repo)

    async def case():
        request = JobRequest(
            task="Change value", workspace="code", mode="propose", runner="opencode"
        )
        with pytest.raises(RelayError, match="OpenCode runner is disabled"):
            await relay.submit(request)
        policy = relay.settings.model_dump()
        policy["sandbox"] = {"image": "agentrelay-demo:local"}
        policy["workspaces"]["code"]["opencode"] = True
        configured = Relay(Settings.model_validate(policy), relay.store)
        with pytest.raises(RelayError, match="at least one configured check"):
            await configured.submit(request)
        policy["workspaces"]["code"]["protected_checks"] = [
            {"name": "acceptance", "executable": "/opt/agentrelay-checks/verify"},
        ]
        configured = Relay(Settings.model_validate(policy), relay.store)
        with pytest.raises(RelayError, match="protected checks require"):
            await configured.submit(request.model_copy(update={"runner": "builtin"}))

        async def agent(config, snapshot, directory, task, route, provider, usage, *limits):
            await snapshot.invoke("write_file", {"path": "src/app.py", "content": "value = 2\n"})
            usage.requests += 1
            return ContainerResult(
                "Agent summary",
                [
                    CheckResult(name="tests", outcome="failed", exit_code=1, output="Test failed"),
                ],
                await snapshot.patch(),
            )

        monkeypatch.setattr("agentrelay.worker.run_opencode", agent)
        job = await configured.submit(request)
        stop = asyncio.Event()
        worker = asyncio.create_task(Worker(configured, interval=0.01).run(stop))
        try:
            result = await configured.wait(job.id, 4)
            assert result.runner == "opencode"
            assert result.status == "failed"
            assert result.error == "verification did not pass: tests"
            assert result.has_patch
            assert result.checks[0].output == "Test failed"
            patch = configured.store.get_patch(job.id)
            assert patch.checks == result.checks
            assert "+value = 2" in patch.patch
        finally:
            stop.set()
            await worker

    asyncio.run(case())


def test_v1_store_migrates_running_and_idempotent_submissions(tmp_path):
    import sqlite3

    from agentrelay.store import SCHEMA

    directory = tmp_path / "old-state"
    directory.mkdir(mode=0o700)
    request = JobRequest(task="Old task", mode="complete", request_id="stable")
    conn = sqlite3.connect(directory / "jobs.sqlite3")
    try:
        legacy = "\n".join(
            line
            for line in SCHEMA.splitlines()
            if not line.strip().startswith(
                (
                    "checks ",
                    "protected_checks ",
                    "routing ",
                    "failure_kind ",
                    "request_digest ",
                    "artifact_expired ",
                    "merge_conflicts ",
                )
            )
        )
        conn.executescript(legacy)
        conn.execute("PRAGMA user_version=1")
        conn.execute(
            "INSERT INTO jobs(id, request_id, request, mode, status, submitted_at, fingerprint) "
            "VALUES (?, ?, ?, 'complete', 'queued', 0, 'original')",
            ("1" * 32, "stable", request.model_dump_json(exclude={"runner"})),
        )
        conn.commit()
    finally:
        conn.close()
    store = Store(directory)
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    assert store.existing(request) == "1" * 32
    assert store.job("1" * 32).runner == "builtin"
    assert store.job("1" * 32).checks == []
    assert store.pending()[0]["fingerprint"] == "original"


def test_sandbox_snapshot_filters_metadata_and_rejects_symlink_outputs(tmp_path, repo):
    from agentrelay.sandbox_workspace import collect_changes, export_snapshot
    from agentrelay.workspace import current_commit

    (repo / "src" / "opencode.json").write_text('{"plugin": ["fixture"]}')
    run_git(repo, "add", "src/opencode.json")
    run_git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "Tracked plugin config",
    )
    relay = setup(tmp_path, repo)

    async def case():
        workspace = relay.settings.workspaces["code"]
        snapshot = await Snapshot.open(workspace, await current_commit(workspace), True)
        directory = tmp_path / "sandbox"
        directory.mkdir()
        original = await export_snapshot(snapshot, directory)
        assert sorted(original) == ["src/app.py", "test_old.py"]
        (directory / "src" / "escaped.py").symlink_to(repo / "src" / "tracked.env")
        with pytest.raises(RelayError, match="unreadable or unsafe"):
            await collect_changes(snapshot, directory, original)

    asyncio.run(case())


def test_mcp_batch_overlap_and_route_history(tmp_path, repo):
    from agentrelay.config import load_settings

    config = tmp_path / "batch.toml"
    config.write_text(f"""
[endpoints.one]
base_url = "https://one.invalid/v1"
[endpoints.one.models.fixture]
[endpoints.two]
base_url = "https://two.invalid/v1"
[endpoints.two.models.fixture]
[workspaces.code]
path = "{repo}"
endpoints = ["one", "two"]
include = ["src/app.py"]
writable = true
""")
    settings = load_settings(config)
    relay = Relay(settings, Store(Path(settings.state_dir)))

    async def case():
        async def handler(request):
            body = json.loads(request.content)
            if body["messages"][-1]["role"] == "user":
                return completion(
                    None,
                    [
                        call("edit", "write_file", path="src/app.py", content="value = 2\n"),
                    ],
                )
            return completion("Proposed an edit.")

        stop = asyncio.Event()
        worker = asyncio.create_task(
            Worker(relay, interval=0.01).run(
                stop,
                httpx.MockTransport(handler),
            )
        )
        try:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "agentrelay.cli", "--config", str(config), "mcp"],
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
                await mcp.initialize()
                discovered = {tool.name for tool in (await mcp.list_tools()).tools}
                assert {"submit_batch", "batch_status", "endpoint_scorecards"} <= discovered
                arguments = {
                    "workspace": "code",
                    "request_id": "compare-editors",
                    "items": [
                        {"label": endpoint, "endpoint": endpoint, "task": "Change the value"}
                        for endpoint in ("one", "two")
                    ],
                }
                issued = await mcp.call_tool("submit_batch", arguments)
                assert not issued.isError, issued.content
                first = issued.structuredContent
                repeated = (await mcp.call_tool("submit_batch", arguments)).structuredContent
                assert first["id"] == repeated["id"]
                assert [job["id"] for job in first["jobs"]] == [
                    job["id"] for job in repeated["jobs"]
                ]
                for summary in first["jobs"]:
                    result = await mcp.call_tool("wait_job", {"job_id": summary["id"]})
                    job = result.structuredContent
                    assert job["status"] == "succeeded"
                    assert job["routing"]["reason"] == "endpoint_pinned"
                    assert job["routing"]["selected_endpoint"] == summary["label"]
                report = await mcp.call_tool("batch_status", {"batch_id": first["id"]})
                assert report.structuredContent["state"] == "completed"
                assert report.structuredContent["overlap_count"] == 1
                assert report.structuredContent["overlaps"][0]["kind"] == "same_file"
                scores = await mcp.call_tool("endpoint_scorecards", {"workspace": "code"})
                routes = scores.structuredContent["routes"]
                assert [route["endpoint"] for route in routes] == ["one", "two"]
                assert [route["input_tokens"] for route in routes] == [20, 20]
                assert [route["protected_checks"]["checked_jobs"] for route in routes] == [0, 0]
        finally:
            stop.set()
            await worker

    asyncio.run(case())
