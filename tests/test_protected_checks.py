import asyncio
import io
import json
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentrelay import sandbox, sandbox_entry
from agentrelay.config import Endpoint, ProtectedCheck, Sandbox, Settings, Workspace
from agentrelay.domain import CheckResult, Usage
from agentrelay.service import Route
from agentrelay.workspace import Snapshot, current_commit


def test_protected_configuration_and_fingerprint():
    configuration = {
        "endpoints": {
            "example": {
                "base_url": "http://127.0.0.1:8080/v1",
                "models": {"example-model": {}},
            }
        },
        "workspaces": {
            "code": {
                "path": "/disposable",
                "endpoints": ["example"],
                "include": ["src/*"],
                "writable": True,
            }
        },
    }
    settings = Settings.model_validate(configuration)
    assert (
        settings.fingerprint() == "ec8d1921fb13e682319cc2757604b0ab33688da167128ced8de422aa7c6072f8"
    )

    workspace = configuration["workspaces"]["code"]
    executable = "/opt/agentrelay-checks/project/check"
    workspace["protected_checks"] = [
        {"name": "acceptance", "executable": executable, "args": ["--strict"]},
    ]
    with pytest.raises(ValidationError, match="requires OpenCode"):
        Settings.model_validate(configuration)
    workspace["opencode"] = True
    configuration["sandbox"] = {"image": "agentrelay-demo:local"}
    updated = Settings.model_validate(configuration)
    assert updated.fingerprint() != settings.fingerprint()
    assert updated.workspaces["code"].protected_checks[0].argv == [executable, "--strict"]
    configuration["endpoints"]["example"]["openai_stream_usage"] = True
    assert Settings.model_validate(configuration).fingerprint() != updated.fingerprint()

    workspace["checks"] = [{"name": "acceptance", "argv": ["make", "test"]}]
    with pytest.raises(ValidationError, match="check names must be unique"):
        Settings.model_validate(configuration)


@pytest.mark.parametrize(
    "path",
    [
        "/workspace/check",
        "/opt/agentrelay-checks-alt/check",
        "/opt/agentrelay-checks/../check",
        "/opt/agentrelay-checks//check",
        "/opt/agentrelay-checks/./check",
        "/opt/agentrelay-checks/check/",
    ],
)
def test_protected_executable_rejects_noncanonical_paths(path):
    with pytest.raises(ValidationError):
        ProtectedCheck(name="acceptance", executable=path)


@pytest.mark.parametrize(
    ("base", "candidate", "comparison"),
    [
        ("passed", "passed", "passed_both"),
        ("passed", "failed", "regression"),
        ("failed", "failed", "fails_on_both"),
        ("failed", "passed", "fixed"),
        ("failed", "timed_out", "inconclusive"),
        ("unavailable", "passed", "inconclusive"),
    ],
)
def test_protected_check_comparisons(base, candidate, comparison):
    def result(outcome):
        return CheckResult(name="acceptance", outcome=outcome, exit_code=None, output="")

    record = sandbox.compare_protected(result(base), result(candidate))
    assert record.comparison == comparison
    assert record.base.outcome == base and record.candidate.outcome == candidate


def test_protected_launcher_rejects_symlink_from_image_directory(tmp_path, monkeypatch):
    destination = tmp_path.resolve() / "outside"
    destination.write_text("outside")
    directory = tmp_path.resolve() / "image-checks"
    directory.mkdir()
    checker = directory / "check"
    checker.symlink_to(destination)
    monkeypatch.setattr(sandbox_entry, "PROTECTED_CHECK_DIRECTORY", directory)

    sink = io.BytesIO()
    sandbox_entry.run_check(
        sandbox_entry.Frames(io.BytesIO(), sink), [str(checker)], 1, protected=True
    )
    frames = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert frames[-1] == {
        "kind": "exit",
        "code": None,
        "timed_out": False,
        "unavailable": True,
    }

    approved = directory / "approved"
    approved.write_text("image check")
    assert sandbox_entry.protected_argv([str(approved), "--strict"]) == [str(approved), "--strict"]


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


@pytest.mark.parametrize("changes", [True, False])
def test_opencode_checks_read_distinct_base_and_candidate_exports(tmp_path, monkeypatch, changes):
    repo = tmp_path.resolve() / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    tracked = repo / "run.sh"
    tracked.write_text("base\n")
    tracked.chmod(0o700)
    repo_check = repo / "test.sh"
    repo_check.write_text("committed checking fixture\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "Base")
    tracked.write_text("uncommitted source\n")

    workspace = Workspace.model_validate(
        {
            "path": str(repo),
            "endpoints": ["example"],
            "include": ["*.sh"],
            "writable": True,
            "opencode": True,
            "checks": [{"name": "repository", "argv": ["python", "-m", "unittest"]}],
            "protected_checks": [
                {"name": "acceptance", "executable": "/opt/agentrelay-checks/check"},
            ],
        }
    )
    endpoint = Endpoint.model_validate(
        {"base_url": "http://127.0.0.1:8080/v1", "models": {"model": {}}}
    )
    route = Route("example", "model", endpoint, endpoint.models["model"])
    records = []

    class MockDocker:
        image_id = "sha256:" + "1" * 64

        @asynccontextmanager
        async def container(self, tree, entry, *, writable, frame_limit):
            assert entry.is_file()
            assert writable is False
            assert not (tree / "agent-empty-directory").exists()
            assert (tree / "run.sh").stat().st_mode & 0o100
            assert (tree / "test.sh").read_text() == "committed checking fixture\n"
            yield SimpleNamespace(tree=tree, wait=wait)

    async def wait():
        return 0

    async def open_docker(_):
        return MockDocker()

    async def generate(_docker, tree, *_args):
        assert (tree / "run.sh").read_text() == "base\n"
        if changes:
            (tree / "run.sh").write_text("candidate\n")
            (tree / "run.sh").chmod(0o600)
            (tree / "agent-empty-directory").mkdir()
        return "review summary"

    async def send(process, request):
        records.append((process.tree.name, (process.tree / "run.sh").read_text(), request))
        process.request = request

    async def receive(process):
        contents = (process.tree / "run.sh").read_text().strip()
        yield {"kind": "output", "text": contents}
        protected = process.request.get("protected", False)
        code = 1 if protected and contents == "candidate" else 0
        yield {"kind": "exit", "code": code}

    monkeypatch.setattr(sandbox.Docker, "open", open_docker)
    monkeypatch.setattr(sandbox, "generate", generate)
    monkeypatch.setattr(sandbox, "send", send)
    monkeypatch.setattr(sandbox, "receive", receive)

    async def run():
        snapshot = await Snapshot.open(workspace, await current_commit(workspace), True)
        return await sandbox.run_opencode(
            Sandbox(image="agentrelay-demo:local"),
            snapshot,
            tmp_path,
            "Propose a change",
            route,
            None,
            Usage(),
            max_turns=4,
            max_runtime_s=20,
        )

    result = asyncio.run(run())
    assert result.text == "review summary"
    assert tracked.read_text() == "uncommitted source\n"
    if not changes:
        assert result.patch is None
        assert records == result.checks == result.protected_checks == []
        return
    assert "+candidate" in result.patch
    assert [(name, value) for name, value, _ in records] == [
        ("base", "base\n"),
        ("candidate", "candidate\n"),
        ("candidate", "candidate\n"),
    ]
    assert [request.get("protected") for _, _, request in records] == [True, True, None]
    assert [record.comparison for record in result.protected_checks] == ["regression"]
    assert result.protected_checks[0].base.output == "base"
    assert result.protected_checks[0].candidate.output == "candidate"
    assert result.checks[0].outcome == "passed"
