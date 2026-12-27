import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_integration import completion
from test_profiles import execute, job
from test_skills import configured

from agentrelay import cli, dashboard, skill_metrics, skill_sync
from agentrelay.config import Settings, load_settings
from agentrelay.domain import RelayError
from agentrelay.mcp_server import create_server
from agentrelay.remote import RemotePrincipal
from agentrelay.service import Relay
from agentrelay.store import Store

PACK = Path(__file__).resolve().parents[1] / "examples/worker-skills"
TEXT = """---
name: sample
license: MIT
attribution: Example Author
description: Compare two test cases.
---
Check inputs.
<!-- detail -->
Review outputs.
"""


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source/sample/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(TEXT)
    return path


@pytest.fixture
def command(tmp_path, monkeypatch, capsys):
    config = tmp_path / "settings.toml"
    config.write_text("""
skills_dir = "store"
skill_sources.pack.path = "source"
skill_sources.pack.names = ["sample"]
[endpoints.local]
base_url = "https://example.invalid/v1"
[endpoints.local.models.fixture]
tools = false
[profiles.helper]
role = "reasoner"
[workspaces.general]
text_only = true
endpoints = ["local"]
profiles = ["helper"]
skills.helper = ["sample"]
""")

    def run(*args, error=None):
        monkeypatch.setattr(sys, "argv", ["agentrelay", "--config", str(config), *args])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        out, err = capsys.readouterr()
        assert exc.value.code == (2 if error else 0), (out, err)
        if error:
            assert error in err
            assert "Check inputs." not in err
        return out

    return config, run


def test_operator_lifecycle(source, command):
    config, run = command
    run("skill-import", "other", error="configured")
    run("skill-sync", "pack", error="no active")
    original = run("skill-import", "pack").split("Bundle ")[1].split()[0]
    assert not (config.parent / "store").exists()
    apply = ("skill-import", "pack", "--apply", original)
    source.write_text(TEXT + "Changed")
    run(*apply, error="source changed")
    source.write_text(TEXT)
    run(*apply)
    run(*apply, error="already imported")
    old = load_settings(config)
    assert old.skill("sample").attribution == "Example Author"
    assert old.skill("sample").license == "MIT"
    assert old.skill("sample").compact == "Check inputs."
    source.write_text(TEXT + "Changed")
    updated = run("skill-sync", "pack").split("Bundle ")[1].split()[0]
    assert updated != original
    run("skill-sync", "pack", "--apply", updated)
    assert "Changed" in load_settings(config).skill("sample").full
    assert "Changed" not in old.skill("sample").full
    history = run("skill-history", "pack")
    assert original + " saved" in history and updated + " active" in history
    source.unlink()
    run("skill-rollback", "pack", original)
    assert load_settings(config).skill("sample") == old.skill("sample")
    (config.parent / "store/.bundles-pack" / updated).write_text("{}")
    run("skill-rollback", "pack", updated, error="modified")
    run("skill-rollback", "pack", "../outside", error="invalid")
    assert load_settings(config).skill("sample") == old.skill("sample")


@pytest.mark.parametrize(
    "defect",
    ["executable", "script", "resources", "link", "metadata", "command", "oversize", "dependency"],
)
def test_preview_rejects_unsupported_inputs(source, command, defect):
    config, run = command
    if defect == "executable":
        source.chmod(0o700)
    elif defect == "script":
        (source.parent / "scripts").mkdir()
    elif defect == "resources":
        source.write_text(TEXT + "[guide](local.md)")
    elif defect == "link":
        original = source.rename(source.parents[2] / "original")
        source.symlink_to(original)
    elif defect == "metadata":
        source.write_text(TEXT.replace("license:", "allowed-tools:"))
    elif defect == "command":
        source.write_text(TEXT + "pip install fixture")
    elif defect == "dependency":
        source.write_text(TEXT + "requires: local agent")
    else:
        source.write_text(TEXT + "a" * 8192)
    run("skill-import", "pack", error="sample:")
    assert not (config.parent / "store").exists()


def test_pinned_git_source_ignores_worktree(source, command):
    config, run = command

    def git(*args):
        return subprocess.check_output(["git", "-C", str(config.parent), *args], text=True).strip()

    git("init", "-q")
    git("add", "source")
    git("-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "sample")
    sha = git("rev-parse", "HEAD")
    config.write_text(f'skill_sources.pack.revision = "{sha}"\n' + config.read_text())
    source.write_text("uncommitted")
    assert hashlib.sha256(TEXT.encode()).hexdigest() in run("skill-import", "pack")
    config.write_text(config.read_text().replace(sha, "f" * len(sha)))
    run("skill-import", "pack", error="Git revision")


def test_failed_replace_preserves_pointer_and_cleans_up(tmp_path, monkeypatch):
    pointer = tmp_path / "active"
    pointer.write_bytes(b"old")

    def fail(*args):
        raise OSError("replacement failed")

    monkeypatch.setattr(skill_sync.os, "replace", fail)
    with pytest.raises(OSError):
        skill_sync.write_atomic(pointer, b"candidate")
    assert list(tmp_path.iterdir()) == [pointer]
    assert pointer.read_bytes() == b"old"


def test_sample_pack(tmp_path):
    names = sorted(p.name for p in PACK.iterdir() if p.is_dir())
    assert len(names) == 10
    for name in names:
        skill = skill_sync.inspect_markdown(name, skill_sync.from_directory(PACK, name))
        assert skill.compact and len(skill.compact) < len(skill.full)
    data = configured(tmp_path)
    data.update(
        skills_dir=str(tmp_path / "store"),
        skill_sources={k: dict(path=str(PACK), names=names) for k in ("one", "two")},
    )
    with pytest.raises(ValueError, match="duplicate"):
        Settings.model_validate(data)


def test_advice_and_compact_execution(tmp_path, monkeypatch):
    data = configured(tmp_path)
    data["endpoints"]["alpha"]["models"]["fixture"].update(
        preferred_for="simple", input_micros_per_million=1000000, output_micros_per_million=0
    )
    data["profiles"]["planner"]["preset_skill"] = "code-review"
    data["workspaces"]["general"]["skills"]["planner"] = ["code-review"]
    relay = Relay(Settings.model_validate(data), Store(tmp_path / "state"))
    server = create_server(relay, remote=True)
    client = RemotePrincipal("one", frozenset({"general", "demo"}), True, False)
    monkeypatch.setattr("agentrelay.mcp_server.current_client", lambda: client)

    async def verify():
        nonlocal client
        args = dict(
            workspace="general",
            category="reasoning",
            profile="reasoner",
            task="Review code changes for missing tests",
            input_tokens=90,
            output_tokens=30,
        )

        async def advice(**kw):
            _, response = await server.call_tool("recommend_delegation", dict(args, **kw))
            return response["result"]

        (rec,) = await advice()
        choice = rec["suggested_skill"]
        assert choice["name"] == "code-review" and choice["variant"] == "compact"
        assert rec["estimated_cost_micros"] == 90 + choice["estimated_input_tokens"]
        assert not (await advice(task="Review this"))[0].get("suggested_skill")
        assert not await advice(profile="unlisted")
        assert (await advice(workspace="demo", category="coding"))[0]["suggested_skill"] == choice
        assert not await advice(workspace="demo", category="coding", task="unrelated")
        assert not relay.store.pending()
        assert (await advice(profile="planner", task=None))[0]["suggested_skill"] == choice
        client = RemotePrincipal("one", frozenset({"general"}), False, False)
        assert not (await advice(profile="planner"))[0].get("suggested_skill")
        assert not (await advice())[0].get("suggested_skill")
        for variant in (None, "full"):
            req = job(
                skills=[choice["name"]],
                skill_versions={choice["name"]: choice["version"]},
                skill_variant=variant,
            )
            seen = []

            def handler(request):
                seen.append(json.loads(request.content)["messages"][0]["content"])
                return completion("done")

            result = await execute(relay, await relay.submit(req), handler)
            assert result.routing.skill_variant == (variant or "compact")
            assert ("Trace changed data" in seen[0]) == (variant == "full")
            if not variant:
                assert (
                    result.routing.skill_input_tokens_estimate == choice["estimated_input_tokens"]
                )

    asyncio.run(verify())


def check_scores(tmp_path, store):
    data = configured(tmp_path)
    data["state_dir"] = str(store.directory)
    relay = Relay(Settings.model_validate(data), store)

    async def run(skilled, purpose="test", owner="one", task="Example"):
        req = job(skills=["code-review"] if skilled else [])
        req.purpose = purpose
        req.task = task
        result = await execute(
            relay, await relay.submit(req, owner=owner), lambda _: completion("done")
        )
        assert result.status == "succeeded"
        return result.id

    baseline = asyncio.run(run(False))
    candidate = asyncio.run(run(True))
    for other in (
        asyncio.run(run(False, "work")),
        asyncio.run(run(False, owner="two")),
        asyncio.run(run(False, task="Different")),
    ):
        with pytest.raises(RelayError):
            skill_metrics.score_pair(store, other, candidate, 0, 100)
    with pytest.raises(ValueError):
        skill_metrics.score_pair(store, baseline, candidate, 10, 101)
    skill_metrics.score_pair(store, baseline, candidate, 0, 90)
    with pytest.raises(RelayError):
        skill_metrics.score_pair(store, baseline, candidate, 20, 20)

    def report(purpose):
        return dashboard.snapshot(relay.settings, store.postgres, purpose=purpose)["skills"]

    summary = report("test")
    assert summary["counts"]["routed"] == 4
    assert summary["counts"]["skilled"] == summary["counts"]["successful"] == 1
    (group,) = summary["groups"]
    assert group["pairs"] == 1 and group["baseline_score"] == 0 and group["skill_score"] == 90
    assert group["average_tokens"] > 0 and not report("work")["groups"]
    other = dashboard.snapshot(relay.settings, store.postgres, workspace="demo")["skills"]
    assert not other["groups"] and not other["counts"]
    assert "Example" not in str(summary) and "done" not in str(summary)


def test_matched_scores(tmp_path):
    check_scores(tmp_path, Store(tmp_path / "state"))
