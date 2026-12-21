import asyncio
import base64
import json
import os
import struct
import subprocess
import time
import zlib

import httpx
import pytest
from test_integration import call, completion, response, run_git
from test_text_delegation import setup

from agentrelay import grants, profile_tools, profiles
from agentrelay.config import Settings
from agentrelay.domain import JobRequest, RelayError
from agentrelay.mcp_server import create_server
from agentrelay.remote import RemotePrincipal
from agentrelay.retention import expire_payloads
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.worker import Worker


def configuration(tmp_path):
    data = setup(tmp_path)
    data["profiles"] = {
        key: {"role": key}
        for key in ["reviewer", "researcher", "architect", "document", "analyst", "reasoner"]
    }
    data["profiles"]["planner"] = {"role": "architect", "instructions": "Compare memory use."}
    data["profile_sandbox"] = data["sandbox"]
    data["workspaces"]["general"].update(
        profiles=list(data["profiles"]),
        research_sources=["wikipedia"],
        allow_pdf=True,
        session_turns=2,
        allow_analysis=True,
    )
    data["workspaces"]["temporary"] = {
        "temporary": True,
        "endpoints": ["alpha"],
        "include": ["app.py"],
    }
    return data


@pytest.fixture
def relay(tmp_path):
    return Relay(Settings.model_validate(configuration(tmp_path)), Store(tmp_path / "state"))


def job(profile="reasoner", **values):
    return JobRequest(
        mode="complete",
        workspace="general",
        task="Assess the evidence.",
        endpoint="alpha",
        model="fixture",
        assignment={"profile": profile, **values},
    )


async def execute(relay, submitted, handler):
    worker = Worker(relay)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker.tick({"alpha": client})
        await worker.running[submitted.id].task
    return relay.store.job(submitted.id)


@pytest.mark.parametrize(
    "assignment",
    [
        {"profile": "unlisted"},
        {"profile": "document", "pdf_base64": "abcdefgh", "document_text": "sample"},
        {"profile": "researcher", "public_query": "test", "source": "crossref"},
        {"profile": "reviewer", "public_query": "test", "source": "wikipedia"},
        {"profile": "reviewer"},
        {"profile": "analyst", "review_text": "sample"},
        {"profile": "architect", "values": [5]},
    ],
)
def test_role_does_not_grant_extra_inputs(relay, assignment):
    with pytest.raises(RelayError):
        asyncio.run(relay.submit(job(**assignment)))
    assert not relay.store.pending()


def test_capabilities_require_explicit_grants(tmp_path):
    data = configuration(tmp_path)
    data["profile_sandbox"] = {"image": "tag:latest"}
    with pytest.raises(ValueError, match="pinned"):
        Settings.model_validate(data)
    data["workspaces"]["general"].update(allow_pdf=False, allow_analysis=False, research_sources=[])
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    for request in [
        job("document", pdf_base64="JVBERi0K"),
        job("analyst", values=[5]),
        job("researcher", public_query="test", source="wikipedia"),
    ]:
        with pytest.raises(RelayError):
            asyncio.run(relay.submit(request))
    for changes in [{"writable": True}, {"opencode": True}, {"path": "."}, {"text_only": True}]:
        with pytest.raises(ValueError):
            Settings.model_validate(
                {**data, "workspaces": {"temp": {**data["workspaces"]["temporary"], **changes}}}
            )


def test_durable_session_rechecks_ownership_expiration_and_retention(relay):
    async def verify():
        first = job("reviewer", review_text="PRIVATE_DRAFT")
        first.request_id = "first"
        root = await relay.submit(first, owner="one")

        def critique(req):
            body = json.loads(req.content)
            assert "tools" not in body
            assert "PRIVATE_DRAFT" in body["messages"][-1]["content"]
            assert "critique" in body["messages"][0]["content"]
            return completion("First critique")

        assert (await execute(relay, root, critique)).status == "succeeded"
        reopened = Relay(relay.settings, Store(relay.store.directory))
        follow = job("reviewer", parent_job_id=root.id)
        follow.task = "Explain point one"
        for changes in [
            {"purpose": "test"},
            {"endpoint": "beta", "model": None},
            {"model": "wrong", "endpoint": None},
        ]:
            with pytest.raises(RelayError):
                await reopened.submit(follow.model_copy(update=changes), owner="one")
        for rejected, owner in [(follow, "two"), (job("architect", parent_job_id=root.id), "one")]:
            with pytest.raises(RelayError):
                await reopened.submit(rejected, owner=owner)

        def continuation(req):
            messages = json.loads(req.content)["messages"]
            assert [x["content"] for x in messages[1:]] == [
                first.task,
                "First critique",
                follow.task,
            ]
            assert "PRIVATE_DRAFT" not in str(messages)
            return completion("Next answer")

        follow.request_id = "follow"
        automatic = follow.model_copy(update={"endpoint": None, "model": None})
        with pytest.raises(RelayError):
            await reopened.submit(automatic, owner="two")
        later = await reopened.submit(automatic, owner="one")
        assert later.requested_endpoint == "alpha" and later.requested_model == "fixture"
        for change in ({"endpoint": None}, {"model": None}, {}):
            retry = await reopened.submit(follow.model_copy(update=change), owner="one")
            assert retry.id == later.id
        listed = reopened.store.jobs(1, None, None).jobs[0]
        assert listed.profile == "reviewer" and listed.parent_job_id == root.id
        result = await execute(reopened, later, continuation)
        assert result.parent_job_id == root.id and result.result == "Next answer"
        queued = await reopened.submit(
            automatic.model_copy(update={"request_id": None}), owner="one"
        )
        assert expire_payloads(relay.store, relay.settings, time.time() + 90000) == 2
        assert (await reopened.submit(automatic, owner="one")).id == later.id
        with pytest.raises(RelayError):
            await reopened.submit(automatic.model_copy(update={"request_id": None}), owner="one")
        expired = await execute(reopened, queued, lambda req: pytest.fail("expired session"))
        assert expired.failure_kind == "policy"
        with relay.store.connect() as conn:
            assert all(
                "PRIVATE_DRAFT" not in r[0]
                for r in conn.execute("SELECT request FROM jobs").fetchall()
            )
        assert (await relay.submit(first, owner="one")).id == root.id
        from agentrelay.delegation import delegation_report

        report = delegation_report(relay.store, "general", 1, identity="one", owner="one")
        assert report.work_by_profile == {"reviewer": 3}
        assert report.tests_by_profile == {}

    asyncio.run(verify())


def test_scoped_profile_and_grant_tools(relay, monkeypatch, tmp_path):
    async def verify():
        server = create_server(relay, remote=True)
        client = RemotePrincipal("one", frozenset({"general"}), True, False)
        monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: client)
        _, catalog = await server.call_tool("list_agent_profiles", {"workspace": "general"})
        assert len(catalog["result"]) == 7
        args = {
            "workspace": "general",
            "assignment": {"profile": "planner"},
            "task": "compare",
            "request_id": "same",
        }
        _, first = await server.call_tool("submit_profile_job", args)
        _, second = await server.call_tool("submit_profile_job", args)
        assert first["profile"] == "planner" and first["id"] == second["id"]

        def answer(req):
            assert b"Compare memory use." in req.content
            return completion("plan")

        result = await execute(relay, relay.store.job(first["id"]), answer)
        assert result.result == "plan"
        from mcp.server.fastmcp.exceptions import ToolError

        with pytest.raises(ToolError, match="authorized"):
            await server.call_tool("get_repository_grant", {"workspace": "temporary"})
        client = RemotePrincipal("two", frozenset({"general"}), False, False)
        with pytest.raises(ToolError, match="authorized"):
            await server.call_tool("submit_profile_job", args)
        with pytest.raises(ToolError, match="authorized"):
            await server.call_tool("get_job_status", {"job_id": result.id})
        client = RemotePrincipal("one", frozenset({"temporary"}), True, False)
        await grants.issue(relay, "temporary", tmp_path / "repo", 10)
        _, grant = await server.call_tool("get_repository_grant", {"workspace": "temporary"})
        assert str(tmp_path) not in str(grant)
        _, inspection = await server.call_tool(
            "submit_workspace_job",
            {"workspace": "temporary", "task": "Inspect", "grant_id": grant["grant_id"]},
        )
        assert inspection["commit"] == grant["commit"]
        client = RemotePrincipal("two", frozenset({"temporary"}), True, False)
        with pytest.raises(ToolError, match="authorized"):
            await server.call_tool("get_job_status", {"job_id": inspection["id"]})

    asyncio.run(verify())


def test_temporary_workspace_is_pinned_and_revocable(relay, tmp_path):
    async def verify():
        root = tmp_path / "repo"
        grant = await grants.issue(relay, "temporary", root, 1)
        (root / "app.py").write_text("value = 2")
        run_git(
            root,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.org",
            "commit",
            "-am",
            "later",
        )
        request = JobRequest(workspace="temporary", task="review", grant_id=grant.grant_id)
        with pytest.raises(ValueError):
            JobRequest(workspace="temporary", mode="propose", task="x", grant_id=grant.grant_id)
        with pytest.raises(RelayError):
            await relay.submit(JobRequest(workspace="temporary", task="x"))
        saved = await relay.submit(request)

        def inspect(req):
            body = json.loads(req.content)
            assert {t["function"]["name"] for t in body["tools"]} == {"list_files", "read_file"}
            if len(body["messages"]) == 2:
                return completion("", [call("r", "read_file", path="app.py")])
            assert "value = 1" in body["messages"][-1]["content"]
            grants.revoke(relay, "temporary")
            return completion("must not publish")

        result = await execute(relay, saved, inspect)
        assert result.failure_kind == "policy" and "grant" in result.error and not result.result
        fresh = await grants.issue(relay, "temporary", root, 1)
        with pytest.raises(RelayError):
            await relay.submit(request)
        new = await relay.submit(request.model_copy(update={"grant_id": fresh.grant_id}))
        file = grants.location(relay, "temporary")
        file.write_text(json.dumps({**json.loads(file.read_text()), "expires_at": time.time() - 1}))
        blocked = await execute(relay, new, lambda req: pytest.fail("grant expired"))
        assert blocked.failure_kind == "policy"

    asyncio.run(verify())


@pytest.mark.parametrize("source", ["wikipedia", "crossref"])
def test_public_search_is_bounded_and_cited(relay, monkeypatch, source):
    relay.settings.workspaces["general"].research_sources = [source]
    relay.fingerprint = relay.settings.fingerprint()
    seen = []
    client = httpx.AsyncClient

    def search(req):
        from agentrelay import USER_AGENT

        assert req.headers["user-agent"] == USER_AGENT
        seen.append(str(req.url))
        assert req.url.host in {"en.wikipedia.org", "api.crossref.org"}
        assert "Assess" not in str(req.url) and "oranges" in str(req.url)
        assert "authorization" not in req.headers
        return response(
            {
                "query": {"search": [{"title": "Fruit", "snippet": "An <b>orange</b>."}]},
                "message": {
                    "items": [{"title": ["Fruit"], "DOI": "10.1234/fruit", "abstract": "orange"}]
                },
            }
        )

    def provider(req):
        assert b"orange" in req.content and b"<b>" not in req.content
        assert "[1]" in json.loads(req.content)["messages"][-1]["content"]
        return completion("Fruit [1]")

    async def verify():
        worker = Worker(relay)
        async with client(transport=httpx.MockTransport(provider)) as inference:
            monkeypatch.setattr(
                profile_tools.httpx,
                "AsyncClient",
                lambda **kw: client(transport=httpx.MockTransport(search), **kw),
            )
            submitted = await relay.submit(job("researcher", public_query="oranges", source=source))
            worker.tick({"alpha": inference})
            await worker.running[submitted.id].task
            result = relay.store.job(submitted.id)
            assert "Retrieved sources" in result.result and len(seen) == 1
            evidence = result.result.split("Retrieved sources")[1]
            assert "[1] https://" in evidence and "Fruit" in evidence and "orange" in evidence
            from agentrelay.profiles import history

            follow = job("researcher", parent_job_id=result.id)
            messages = history(relay.store, relay.settings, follow, None)
            assert messages[-1]["content"] == "Fruit [1]"

    asyncio.run(verify())


def test_public_search_rejects_redirects(monkeypatch):
    client = httpx.AsyncClient
    seen = []

    def redirect(req):
        seen.append(req.url.host)
        return httpx.Response(302, headers={"Location": "https://example.invalid/"})

    monkeypatch.setattr(
        profile_tools.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(redirect), **kw),
    )
    with pytest.raises(RelayError):
        asyncio.run(profile_tools.search("wikipedia", "solar"))
    assert seen == ["en.wikipedia.org"]


def pdf_fixture():
    stream = b"BT /F1 14 Tf 50 700 Td (Synthetic invoice total 123) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
    ]
    doc = b"%PDF-1.4\n"
    offsets = []
    for i, element in enumerate(objects, 1):
        offsets.append(len(doc))
        doc += b"%d 0 obj\n%s\nendobj\n" % (i, element)
    xref = len(doc)
    doc += b"xref\n0 6\n0000000000 65535 f \n"
    doc += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    doc += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return base64.b64encode(doc).decode("ascii")


def png_fixture(width=32, height=32, animated=False):
    def chunk(name, value):
        return (
            struct.pack(">I", len(value))
            + name
            + value
            + struct.pack(">I", zlib.crc32(name + value))
        )

    raw = b"\x89PNG\r\n\x1a\n"
    raw += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    raw += chunk(b"tEXt", b"Comment\x00PRIVATE_METADATA")
    if animated:
        raw += chunk(b"acTL", struct.pack(">II", 2, 0))
    raw += chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0" * width) * height))
    return base64.b64encode(raw + chunk(b"IEND", b"")).decode()


def vision_configuration(tmp_path):
    data = configuration(tmp_path)
    data["profiles"]["photo"] = {"role": "vision"}
    general = data["workspaces"]["general"]
    general["profiles"].append("photo")
    general.update(allow_images=True, endpoints=["alpha", "beta"])
    data["endpoints"]["alpha"]["models"]["fixture"] = {"vision": True, "tools": False}
    data["endpoints"]["beta"]["priority"] = 1
    return data


def test_vision_permissions_and_pins(tmp_path):
    data = vision_configuration(tmp_path)
    request = job("photo", image_base64=png_fixture())
    general = data["workspaces"]["general"]
    general.update(allow_analysis=False, allow_pdf=False, session_turns=0)
    with pytest.raises(ValueError, match="pinned"):
        Settings.model_validate({**data, "profile_sandbox": None})
    del general["retention_days"]
    with pytest.raises(ValueError, match="retention"):
        Settings.model_validate(data)
    general["retention_days"] = 1
    for grant, model in [(False, True), (True, False), (True, True)]:
        general["allow_images"] = grant
        data["endpoints"]["alpha"]["models"]["fixture"]["vision"] = model
        relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
        enabled = [p.name for p in profiles.catalog(relay.settings, "general") if p.accepts_images]
        assert enabled == (["photo"] if grant and model else [])
        if not enabled:
            with pytest.raises(RelayError):
                asyncio.run(relay.submit(request))
    assert [r.endpoint for r in relay.model_catalog() if r.vision] == ["alpha"]
    for bad in [
        job("photo"),
        job("reasoner", image_base64=png_fixture()),
        job("photo", image_base64=png_fixture(), review_text="extra"),
        request.model_copy(update={"endpoint": "beta"}),
    ]:
        with pytest.raises(RelayError):
            asyncio.run(relay.submit(bad))
    assert not relay.store.pending()


def test_vision_rejects_bad_envelopes(tmp_path):
    relay = Relay(
        Settings.model_validate(vision_configuration(tmp_path)), Store(tmp_path / "state")
    )
    for value in [
        "https://example.invalid/a.png",
        "/local/path.png",
        "data:image/png;base64," + png_fixture(),
        "________",
        "R0lGODlh",
        base64.b64encode(b"\xff\xd8\xff" + bytes(1_999_998)).decode(),
    ]:
        with pytest.raises(RelayError, match="raw base64") as error:
            asyncio.run(relay.submit(job("photo", image_base64=value)))
        assert value not in str(error.value)
    with pytest.raises(ValueError):
        job("photo", image_base64="A" * 2_666_669)
    assert not relay.store.pending()


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_vision_dispatch_and_session_isolation(tmp_path, monkeypatch, protocol):
    data = vision_configuration(tmp_path)
    data["endpoints"]["alpha"]["protocol"] = protocol
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    original = png_fixture()
    jpeg = "/9j/AP/Z"

    async def process(sandbox, directory, frame):
        assert frame == {"image_base64": original}
        return jpeg

    monkeypatch.setattr(profile_tools, "process_input", process)

    def inspect(req):
        body = json.loads(req.content)
        assert "tools" not in body and original not in str(body)
        image, task = body["messages"][-1]["content"]
        assert task == {"type": "text", "text": "Assess the evidence."}
        if protocol == "anthropic":
            assert image == {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": jpeg},
            }
            return response(
                {
                    "content": [{"type": "text", "text": "red"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 9, "output_tokens": 2},
                }
            )
        assert image == {
            "type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + jpeg},
        }
        return completion("red")

    async def verify():
        request = job("photo", image_base64=original)
        request.endpoint = request.model = None
        request.request_id = "same-image"
        first = await relay.submit(request, owner="one")
        assert (await relay.submit(request, owner="one")).id == first.id
        result = await execute(relay, first, inspect)
        assert result.result == "red" and result.endpoint == "alpha"
        assert original not in result.model_dump_json()
        follow = job("photo", parent_job_id=first.id)
        with pytest.raises(RelayError):
            await relay.submit(follow, owner="two")
        assert profiles.history(relay.store, relay.settings, follow, "one") == [
            {"role": "user", "content": request.task},
            {"role": "assistant", "content": "red"},
        ]
        assert expire_payloads(relay.store, relay.settings, time.time() + 90000) == 1
        with relay.store.connect() as conn:
            assert original not in conn.execute("SELECT request FROM jobs").fetchone()[0]

    asyncio.run(verify())


@pytest.mark.skipif(os.getenv("AGENTRELAY_DOCKER_SMOKE") != "1", reason="requires profiles image")
def test_real_vision_sandbox(tmp_path):
    data = vision_configuration(tmp_path)
    data["profile_sandbox"]["image"] = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", "agentrelay-profiles:local"],
        text=True,
    ).strip()
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    seen = []

    def inspect(req):
        url = json.loads(req.content)["messages"][-1]["content"][0]["image_url"]["url"]
        jpeg = url.removeprefix("data:image/jpeg;base64,")
        raw = base64.b64decode(jpeg, validate=True)
        assert raw.startswith(b"\xff\xd8\xff") and b"PRIVATE_METADATA" not in raw
        assert len(raw) <= 60_000
        seen.append(jpeg)
        return completion("red")

    async def verify():
        for index in range(2):
            encoded = png_fixture() if index == 0 else seen[0]
            submission = await relay.submit(job("photo", image_base64=encoded))
            result = await execute(relay, submission, inspect)
            assert result.result == "red", result.error
        for invalid in [png_fixture(4000, 3001), png_fixture(animated=True), "iVBORw0KGgo="]:
            submission = await relay.submit(job("photo", image_base64=invalid))
            result = await execute(relay, submission, lambda req: pytest.fail("unsafe image"))
            assert result.failure_kind == "sandbox" and invalid not in result.error

    asyncio.run(verify())


@pytest.mark.skipif(os.getenv("AGENTRELAY_DOCKER_SMOKE") != "1", reason="requires profiles image")
def test_real_profile_sandbox(relay):
    sandbox = relay.settings.profile_sandbox
    sandbox.image = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", "agentrelay-profiles:local"],
        text=True,
    ).strip()
    relay.fingerprint = relay.settings.fingerprint()

    async def verify():
        def read_document(req):
            data = json.loads(req.content)
            assert "tools" not in data
            assert b"Synthetic invoice total 123" in req.content and b"JVBER" not in req.content
            return completion("123")

        doc = await relay.submit(job("document", pdf_base64=pdf_fixture()))
        assert (await execute(relay, doc, read_document)).result == "123"
        broken = await relay.submit(job("document", pdf_base64="JVBERi0K"))
        assert (
            await execute(relay, broken, lambda req: pytest.fail("broken PDF"))
        ).failure_kind == "sandbox"
        numbers = await relay.submit(job("analyst", values=[2, 4, 6]))
        answer = await execute(relay, numbers, lambda req: completion("Upward trend"))
        assert answer.status == "succeeded", answer.error
        stats = json.loads(answer.result.split("Python results\n")[-1])
        assert stats["mean"] == 4 and stats["slope_per_index"] == 2

    asyncio.run(verify())


def test_sandbox_reports_exact_outlier_counts():
    from agentrelay.profile_entry import calculate

    sample = calculate([2, 4, 6, 8, 10])
    assert sample["outlier_fences_1_5_iqr"] == [-2, 14]
    assert sample["outlier_count_1_5_iqr"] == 0
    assert calculate([2, 4, 6, 8, 80])["outlier_count_1_5_iqr"] == 1


def test_explicit_parent_needs_both_pins(relay):
    relay.settings.endpoints["alpha"].selection = "explicit"
    relay.fingerprint = relay.settings.fingerprint()

    async def verify():
        first = await relay.submit(job())
        assert (await execute(relay, first, lambda req: completion("ok"))).status == "succeeded"
        follow = job(parent_job_id=first.id)
        for args in ({"endpoint": None}, {"model": None}, {"endpoint": None, "model": None}):
            with pytest.raises(RelayError):
                await relay.submit(follow.model_copy(update=args))
        assert (await relay.submit(follow)).parent_job_id == first.id

    asyncio.run(verify())
