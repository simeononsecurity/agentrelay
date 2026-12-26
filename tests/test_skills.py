import asyncio
import json
import sys

import pytest
from test_integration import completion
from test_profiles import configuration, execute, job

from agentrelay import cli, skills
from agentrelay.config import Settings, load_settings
from agentrelay.domain import JobRequest, RelayError
from agentrelay.mcp_server import create_server
from agentrelay.remote import RemotePrincipal
from agentrelay.service import Relay
from agentrelay.skill_files import load_skill, scaffold
from agentrelay.store import Store
from agentrelay.worker import Worker


def configured(tmp_path):
    data = configuration(tmp_path)
    ws = data["workspaces"]["general"]
    ws["skills"] = {
        "reasoner": ["opsec-review", "code-review"],
        "document": ["research-verification"],
    }
    ws["skill_endpoints"] = ["alpha"]
    data["workspaces"]["demo"].update(profiles=["reasoner"], skills={"reasoner": ["code-review"]})
    return data


@pytest.fixture
def relay(tmp_path):
    return Relay(Settings.model_validate(configured(tmp_path)), Store(tmp_path / "state"))


def test_discovery_and_isolation(relay, monkeypatch):
    client = RemotePrincipal("one", frozenset({"general"}), True, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: client)
    srv = create_server(relay, remote=True, canonical_only=True)

    async def verify():
        nonlocal client
        scope = {"workspace": "general", "profile": "reasoner"}
        _, listed = await srv.call_tool("list_available_skills", scope)
        assert [x["name"] for x in listed["result"]] == ["opsec-review", "code-review"]
        _, meta = await srv.call_tool("get_skill_details", dict(scope, skill="opsec-review"))
        assert meta["compact_tokens_estimate"] < meta["full_tokens_estimate"]
        assert meta["endpoints"] == ["alpha"]
        assert len(meta["version"]) == 64 and "Never reproduce" not in str(meta)
        _, advice = await srv.call_tool(
            "recommend_skills", dict(scope, task="Check release secrets")
        )
        assert advice["result"][0]["name"] == "opsec-review"
        _, none = await srv.call_tool("recommend_skills", dict(scope, task="potatoes"))
        assert none["result"] == []
        with pytest.raises(Exception, match="unavailable"):
            await srv.call_tool("get_skill_details", dict(scope, skill="research-verification"))
        for tool in ("list_available_skills", "get_skill_performance"):
            with pytest.raises(Exception, match="not authorized"):
                await srv.call_tool(tool, dict(scope, workspace="demo"))
        client = RemotePrincipal("one", frozenset({"general"}), False, False)
        with pytest.raises(Exception, match="not authorized"):
            await srv.call_tool("list_available_skills", scope)

    asyncio.run(verify())


@pytest.mark.parametrize(
    "values",
    [
        dict(skills=["unknown"]),
        dict(skills=["opsec-review"] * 2),
        dict(skills=["research-verification"]),
        dict(skill_variant="compact"),
        dict(skills=["opsec-review"], skill_versions={"opsec-review": "0" * 64}),
        dict(skills=["code-review", "opsec-review"], skill_versions={"opsec-review": "0" * 64}),
        dict(skill_versions={"code-review": "0" * 64}),
    ],
)
def test_bad_selections_never_queue(relay, values):
    with pytest.raises(RelayError):
        asyncio.run(relay.submit(job(**values)))
    assert not relay.store.pending()


def test_shape_and_route_limits(tmp_path):
    data = configured(tmp_path)
    data["workspaces"]["general"]["endpoints"].append("beta")
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    for names in [["../private"], ["1bad"], ["a", "b", "c", "d"]]:
        with pytest.raises(ValueError):
            job(skills=names)
    req = job(skills=["code-review"])
    req.endpoint = "beta"
    assert not relay.routes(req)
    assert relay.routes(job().model_copy(update={"endpoint": "beta"}))
    for override in [dict(runner="opencode"), dict(grant_id="1" * 32)]:
        with pytest.raises(ValueError):
            JobRequest(task="test", workspace="demo", assignment=req.assignment, **override)


def test_preset_explicit_profile_only(tmp_path):
    data = configured(tmp_path)
    data["profiles"]["planner"]["preset_skill"] = "code-review"
    with pytest.raises(ValueError, match="preset"):
        Settings.model_validate(data)
    data["workspaces"]["general"]["skills"]["planner"] = ["code-review"]
    settings = Settings.model_validate(data)
    assert skills.resolve(settings, job("planner")).versions
    assert not skills.resolve(settings, job()).prompt
    with pytest.raises(RelayError):
        skills.resolve(settings, job("planner", skills=["opsec-review"]))


def test_execution_and_metrics(relay, monkeypatch):
    client = RemotePrincipal("one", frozenset({"general"}), True, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: client)
    server = create_server(relay, remote=True)
    scope = dict(workspace="general", profile="reasoner")

    async def verify():
        nonlocal client
        version = relay.settings.skill("opsec-review").version
        for variant in ["full", "compact", None]:
            selection = (
                dict(
                    skills=["opsec-review"],
                    skill_variant=variant,
                    skill_versions={"opsec-review": version},
                )
                if variant
                else {}
            )
            args = dict(
                task="Review sanitized content.",
                assignment=dict(profile="reasoner", **selection),
                endpoint="alpha",
                model="fixture",
                workspace="general",
                request_id=variant or "base",
            )
            _, queued = await server.call_tool("submit_profile_job", args)
            _, duplicate = await server.call_tool("submit_profile_job", args)
            assert queued["id"] == duplicate["id"]

            def handler(request):
                body = json.loads(request.content)
                system = body["messages"][0]["content"]
                assert ("Never reproduce" in system) == bool(variant)
                assert ("release verdict" in system) == (variant == "full")
                assert not body.get("tools")
                return completion("done")

            result = await execute(relay, relay.store.job(queued["id"]), handler)
            assert result.status == "succeeded", result.error
            assert bool(result.routing.skill_input_tokens_estimate) == bool(variant)
            assert result.routing.skill_variant == variant
            assert "Never reproduce" not in result.model_dump_json()
        _, report = await server.call_tool("get_skill_performance", scope)
        assert len(report["result"]) == 3
        assert all(r["succeeded"] == r["samples"] == 1 for r in report["result"])
        _, empty = await server.call_tool("get_skill_performance", dict(scope, purpose="test"))
        assert empty["result"] == []
        client = RemotePrincipal("two", frozenset({"general"}), True, False)
        _, empty = await server.call_tool("get_skill_performance", scope)
        assert empty["result"] == []

    asyncio.run(verify())


def test_repository_without_mcp(relay):
    async def verify():
        req = JobRequest(
            workspace="demo",
            task="review",
            endpoint="alpha",
            assignment=dict(profile="reasoner", skills=["opsec-review"]),
        )
        with pytest.raises(RelayError, match="skill selection"):
            await relay.submit(req)
        req.assignment.skills = ["code-review"]

        def handler(request):
            body = json.loads(request.content)
            assert "Prioritize concrete defects" in body["messages"][0]["content"]
            assert "opsec-review" not in request.content.decode()
            return completion("reviewed")

        result = await execute(relay, await relay.submit(req), handler)
        assert result.status == "succeeded", result.error
        assert result.commit and result.routing.skill_versions

    asyncio.run(verify())


def test_scaffold_version_and_drift(tmp_path):
    data = configured(tmp_path)
    root = tmp_path / "local"
    path = scaffold(root, "check-unit")
    with pytest.raises(FileExistsError):
        scaffold(root, "check-unit")
    data["skills_dir"] = str(root)
    data["workspaces"]["general"]["skills"]["reasoner"] = ["check-unit"]
    first = Settings.model_validate(data)
    store = Store(tmp_path / "state")
    relay = Relay(first, store)
    queued = asyncio.run(relay.submit(job(skills=["check-unit"])))
    path.write_text(path.read_text() + "\nPRIVATE CHANGE")
    second = Settings.model_validate(data)
    assert first.fingerprint() != second.fingerprint()
    assert "PRIVATE CHANGE" not in second.model_dump_json()
    assert "PRIVATE CHANGE" not in first.skill("check-unit").full
    Worker(Relay(second, store)).tick({})
    assert store.job(queued.id).status == "failed"
    assert "configuration changed" in store.job(queued.id).error


@pytest.mark.parametrize(
    "bad", ["name", "path", "file", "size", "empty", "header", "link", "fifo", "bytes", "duplicate"]
)
def test_skill_files_fail_closed(tmp_path, bad):
    import os

    root = tmp_path / "suite"
    file = scaffold(root, "review")
    if bad == "name":
        file.write_text(file.read_text().replace("name: review", "name: other"))
    if bad == "path":
        file.parent.rename(root / "elsewhere")
        (root / "review").symlink_to(root / "elsewhere", target_is_directory=True)
    if bad in ("link", "file", "fifo"):
        copy = file.rename(tmp_path / "other")
        if bad == "link":
            file.hardlink_to(copy)
        elif bad == "file":
            file.symlink_to(copy)
        else:
            os.mkfifo(file)
    if bad == "size":
        file.write_text(file.read_text() + "x" * 9000)
    if bad == "empty":
        file.write_text(file.read_text().split("State the")[0])
    if bad == "header":
        file.write_text(file.read_text().replace("name:", "execute: script\nname:"))
    if bad == "bytes":
        file.write_bytes(b"\xff")
    if bad == "duplicate":
        file.write_text(file.read_text().replace("name:", "name: review\nname:"))
    with pytest.raises(ValueError, match="invalid SKILL.md"):
        load_skill("review", root)


def test_cli_relative_paths(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.toml"
    path.write_text("""skills_dir="library"
[endpoints.alpha]
base_url="https://example.invalid"
models.fixture={}
[profiles.helper]
role="reasoner"
[workspaces.general]
text_only=true
endpoints=["alpha"]
profiles=["helper"]
skills.helper=["verify"]
""")
    monkeypatch.setattr(
        sys,
        "argv",
        ["agentrelay", "skill-init", "verify", "--directory", str(tmp_path / "library")],
    )
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 0
    monkeypatch.setattr(sys, "argv", ["agentrelay", "--config", str(path), "check-skills"])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 0
    assert load_settings(path).skill("verify").version in capsys.readouterr().out
    assert not (tmp_path / ".agentrelay").exists()


def test_expiry_and_failed_calls_keep_cohorts(relay):
    import time

    from agentrelay.retention import expire_payloads

    async def verify():
        def fail(req):
            return completion("")

        req = job(skills=["opsec-review", "code-review"])
        req.purpose = "test"
        submitted = await relay.submit(req)
        result = await execute(relay, submitted, fail)
        assert result.status == "failed"
        expire_payloads(relay.store, relay.settings, now=time.time() + 3 * 86400)
        assert relay.store.job(submitted.id).artifact_expired
        entries = skills.performance(
            relay.store,
            "general",
            "reasoner",
            7,
            "test",
            owner=None,
            operator=True,
            allowed=set(req.assignment.skills),
        )
        assert len(entries) == 1 and entries[0].failed == entries[0].samples == 1
        assert set(entries[0].skill_versions) == set(req.assignment.skills)

    asyncio.run(verify())


@pytest.mark.parametrize("bad", ["duplicate", "missing", "unknown", "endpoint", "repo", "empty"])
def test_invalid_grants(tmp_path, bad):
    data = configured(tmp_path)
    ws = data["workspaces"]["general"]
    if bad == "duplicate":
        ws["skills"]["reasoner"] = ["code-review"] * 2
    if bad == "missing":
        ws["skills"]["reasoner"] = ["not-installed"]
    if bad == "unknown":
        ws["skills"]["unauthorized"] = ["code-review"]
    if bad == "endpoint":
        ws["skill_endpoints"] = ["beta"]
    if bad == "repo":
        data["skills_dir"] = str(tmp_path / "repo" / "private")
    if bad == "empty":
        ws["skills"]["reasoner"] = []
    with pytest.raises(ValueError):
        Settings.model_validate(data)


def test_scaffold_reserved_and_invalid_names(tmp_path):
    for name in ("../outside", "opsec-review", "UPPER", ""):
        with pytest.raises(ValueError):
            scaffold(tmp_path, name)


def test_required_lookup_with_skill(tmp_path, monkeypatch):
    from test_tool_access import settings

    from agentrelay import tool_access

    cfg = settings(tmp_path)
    cfg["workspaces"]["general"]["skills"] = {"researcher": ["research-verification"]}
    relay = Relay(Settings.model_validate(cfg), Store(tmp_path / "state"))
    calls = []

    async def lookup(config, tool, inputs, limit):
        calls.append((tool.name, inputs))
        return "approved evidence"

    monkeypatch.setattr(tool_access, "remote_call", lookup)
    req = job(
        "researcher",
        skills=["research-verification"],
        mcp={"tools": ["read_docs"], "required": ["read_docs"], "inputs": {"topic": "sanitized"}},
    )

    def provider(request):
        body = json.loads(request.content)
        assert "Match each material claim" in body["messages"][0]["content"]
        assert "approved evidence" in body["messages"][-1]["content"]
        return completion("verified")

    async def verify():
        result = await execute(relay, await relay.submit(req), provider)
        assert result.status == "succeeded", result.error
        assert result.routing.verified_count == result.routing.required_count == 1
        assert len(calls) == 1
        assert "research-verification" not in str(calls)
        req.assignment.mcp.tools = ["other"]
        req.assignment.mcp.required = ["other"]
        with pytest.raises(RelayError):
            await relay.submit(req)

    asyncio.run(verify())
