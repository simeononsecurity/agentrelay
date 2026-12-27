"""Wire-level tests independent of the legacy client SDK."""

import asyncio
import base64
import hashlib
import json
import secrets
import subprocess
import sys

import httpx
import pytest
from test_skill_bundles import PACK
from test_skills import configured

from agentrelay import skill_extension as ext
from agentrelay.config import Settings
from agentrelay.mcp_server import create_server
from agentrelay.remote import audit_history, create_remote_app
from agentrelay.service import Relay
from agentrelay.skill_files import load_skill
from agentrelay.store import Store

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
URI = "skill://opsec-review/SKILL.md"
ENDPOINT = "/mcp/skills"


def request(method, **params):
    return {"jsonrpc": "2.0", "method": method, "id": 1, "params": {"_meta": META, **params}}


def published(root):
    data = configured(root)
    for workspace, name in (("general", "opsec-review"), ("demo", "code-review")):
        data["workspaces"][workspace]["published_skills"] = {name: load_skill(name, None).version}
    return data


def test_discovery_manifest_and_read(tmp_path):
    cfg = Settings.model_validate(published(tmp_path))
    catalog = ext.catalogue(cfg, ["general"])

    def call(method, **params):
        status, payload, _ = ext.dispatch(json.dumps(request(method, **params)).encode(), catalog)
        assert status == 200
        result = payload["result"]
        assert result["resultType"] == "complete"
        assert result["cacheScope"] == "private" and result["ttlMs"] == 0
        return result

    discovery = call("server/discover")
    assert discovery["supportedVersions"] == ["2026-07-28"]
    assert discovery["capabilities"] == {
        "resources": {},
        "extensions": {"io.modelcontextprotocol/skills": {}},
    }
    (skill,) = call("skills/list")["skills"]
    assert skill == call("skills/get", uri=URI)["skill"]
    assert skill["uri"] == URI
    (resource,) = call("resources/list")["resources"]
    assert resource["name"] == "opsec-review" and resource["uri"] == URI
    assert call("resources/templates/list")["resourceTemplates"] == []
    (data,) = call("resources/read", uri=URI)["contents"]
    assert data["uri"] == URI and data["mimeType"] == "text/markdown"
    raw = data["text"].encode()
    assert raw == cfg.skill("opsec-review").raw
    assert skill["resources"] == [
        dict(uri=URI, digest="sha256:" + hashlib.sha256(raw).hexdigest(), size=len(raw))
    ]
    assert "Never reproduce" not in json.dumps(skill)


def test_scope_and_revision(tmp_path):
    data = published(tmp_path)
    ws = data["workspaces"]["general"]
    ws["published_skills"] = {"ungranted": "a" * 64}
    with pytest.raises(ValueError, match="worker grant"):
        Settings.model_validate(data)
    ws["published_skills"] = {"opsec-review": "a" * 64}
    cfg = Settings.model_validate(data)
    assert not ext.catalogue(cfg, ["general"])
    assert cfg.skill("opsec-review").full
    assert list(ext.catalogue(cfg, ["general", "demo"])) == ["skill://code-review/SKILL.md"]


def test_all_examples(tmp_path):
    data = configured(tmp_path)
    names = sorted(p.name for p in PACK.iterdir() if p.is_dir())
    data["skills_dir"] = str(PACK)
    general = data["workspaces"]["general"]
    general["skills"]["reasoner"] = names
    general["published_skills"] = {name: load_skill(name, PACK).version for name in names}
    cfg = Settings.model_validate(data)
    entries = ext.catalogue(cfg, ["general"])
    assert len(entries) == 10
    for uri, item in entries.items():
        assert ext.manifest(uri, item)["frontmatter"] == dict(
            name=item.name, description=item.description
        )


@pytest.mark.parametrize(
    "method,params,error",
    [
        ("skills/get", {}, -32602),
        ("skills/list", dict(cursor="not-issued"), -32602),
        ("resources/read", dict(uri="skill://opsec-review/../code-review/SKILL.md"), -32602),
        ("resources/read", dict(uri="file:///SKILL.md"), -32602),
        ("skills/get", dict(uri="skill://code-review/SKILL.md"), -32602),
        ("resources/directory/read", dict(uri="skill://opsec-review"), -32601),
        ("tools/call", {}, -32601),
        ("skills/list", {"_meta": {}}, -32602),
        ("skills/list", {"_meta": {**META, ext.PREFIX + "protocolVersion": "2025-11-25"}}, -32022),
    ],
)
def test_bad_calls(method, params, error):
    raw = json.dumps(request(method, **params)).encode()
    status, body, _ = ext.dispatch(raw, {URI: load_skill("opsec-review", None)})
    assert status in {400, 404} and body["error"]["code"] == error
    assert "SKILL.md" not in str(body)


def test_stdio_preserves_exact_bytes(tmp_path):
    folder = tmp_path / "source/sample"
    folder.mkdir(parents=True)
    raw = (
        '---\r\nname: sample\r\ndescription: "Check: café"\r\n'
        "license: MIT\r\nattribution: Example Author\r\n---\r\nRead only.\r\n"
    ).encode()
    (folder / "SKILL.md").write_bytes(raw)
    cfg = tmp_path / "relay.toml"
    cfg.write_text(f"""
skills_dir="source"
[endpoints.local]
base_url="https://example.invalid"
models.fixture.tools=false
[profiles.helper]
role="reasoner"
[workspaces.general]
text_only=true
endpoints=["local"]
profiles=["helper"]
skills.helper=["sample"]
published_skills.sample="{hashlib.sha256(raw).hexdigest()}"
""")
    uri = "skill://sample/SKILL.md"
    calls = [request("server/discover"), request("skills/list"), request("resources/read", uri=uri)]
    lines = [b"{", b'{"id":1,"id":2}', *(json.dumps(row).encode() for row in calls)]
    out = subprocess.run(
        [sys.executable, "-m", "agentrelay.cli", "--config", str(cfg), "mcp-skills"],
        input=b"\n".join(lines) + b"\n",
        stdout=subprocess.PIPE,
        timeout=12,
        check=True,
        cwd=tmp_path,
    )
    first, duplicate, discover, listing, read = map(json.loads, out.stdout.splitlines())
    assert first["error"]["code"] == duplicate["error"]["code"] == -32700
    assert "capabilities" in discover["result"]
    (entry,) = listing["result"]["skills"]
    assert entry["frontmatter"] == dict(
        name="sample", description="Check: café", license="MIT", attribution="Example Author"
    )
    assert read["result"]["contents"][0]["text"].encode() == raw
    assert entry["resources"][0]["size"] == len(raw)
    assert not list(tmp_path.rglob("*.sqlite3"))


@pytest.mark.parametrize("enabled", [False, True])
def test_authenticated_http(tmp_path, monkeypatch, enabled):
    data = published(tmp_path)
    tokens = {name: secrets.token_urlsafe(34) for name in ("reader", "other", "submitter")}
    for label, token in tokens.items():
        monkeypatch.setenv("TEST_" + label.upper(), token)
    data["remote"] = {
        "clients": {
            name: dict(
                token_env="TEST_" + name.upper(),
                workspaces=["demo" if name == "other" else "general"],
                can_submit=name == "submitter",
                can_read_skills=enabled and name != "submitter",
            )
            for name in tokens
        }
    }
    cfg = Settings.model_validate(data)
    relay = Relay(cfg, Store(tmp_path / "state"))
    app = create_remote_app(
        create_server(relay, remote=True), cfg.remote, relay.store, settings=cfg
    )

    async def verify():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as http:

            async def post(method="skills/list", client="reader", headers=None, **params):
                h = {
                    "Authorization": "Bearer " + tokens[client],
                    "Mcp-Method": method,
                    "MCP-Protocol-Version": ext.PROTOCOL,
                    "Accept": "application/json, text/event-stream",
                }
                return await http.post(
                    ENDPOINT, headers=h | (headers or {}), json=request(method, **params)
                )

            if not enabled:
                assert (await post()).status_code == 404
                return
            assert (await http.post(ENDPOINT)).status_code == 401
            assert (await post(client="submitter")).status_code == 403
            assert (await post(headers={"Origin": "https://example.invalid"})).status_code == 403
            assert (await post("server/discover")).json()["result"]["capabilities"][
                "extensions"
            ] == {ext.EXTENSION: {}}
            first, other = await asyncio.gather(post(), post(client="other"))
            assert first.json()["result"]["skills"][0]["uri"] == URI
            assert URI not in other.text and "code-review" in other.text
            assert (await post("skills/get", uri=URI, client="other")).json()["error"][
                "code"
            ] == -32602
            assert (await post("skills/get", uri=URI)).json()["result"]["skill"]["uri"] == URI
            read = "resources/read"
            for headers in (
                {},
                {"Mcp-Name": "other"},
                {"Mcp-Name": URI, "Mcp-Method": "skills/list"},
                {"Mcp-Name": URI, "MCP-Protocol-Version": "2020-01-01"},
            ):
                result = await post(read, headers=headers, uri=URI)
                assert result.status_code == 400 and result.json()["error"]["code"] == -32020
            encoded = "=?base64?" + base64.b64encode(URI.encode()).decode() + "?="
            for name in (URI, encoded):
                result = await post(read, headers={"Mcp-Name": name}, uri=URI)
                assert "no-store" in result.headers["cache-control"]
                assert (
                    result.json()["result"]["contents"][0]["text"]
                    == cfg.skill("opsec-review").raw.decode()
                )
            assert (await post(read, client="other", headers={"Mcp-Name": URI}, uri=URI)).json()[
                "error"
            ]["code"] == -32602
            assert (await post("resources/directory/read")).status_code == 404
            audit = audit_history(relay.store)
            assert {entry.outcome for entry in audit.entries} == {"allowed", "denied"}
            assert URI not in str(audit) and "Never reproduce" not in str(audit)
            assert not relay.store.pending()

    asyncio.run(verify())
