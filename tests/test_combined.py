import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentrelay import sandbox
from agentrelay.combined import combine
from agentrelay.config import ProtectedCheck, Sandbox, Workspace
from agentrelay.domain import CheckResult, Patch, RelayError
from agentrelay.workspace import DeleteArgs, Snapshot, WriteArgs, current_commit

BASE = "first\n" + "".join(f"middle {i}\n" for i in range(10)) + "last\n"


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    git(root, "init", "-q")
    (root / "source.txt").write_text(BASE)
    (root / "remove.txt").write_text("original\n")
    (root / "exclude.txt").write_text("not visible\n")
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "Base")
    state = root / ".agentrelay"
    state.mkdir()
    workspace = Workspace(
        path=str(root.resolve()),
        endpoints=["example"],
        include=["*"],
        exclude=["exclude.txt"],
        writable=True,
        opencode=True,
        protected_checks=[
            {"name": "acceptance", "executable": "/opt/agentrelay-checks/check"},
        ],
        checks=[{"name": "repo-test", "argv": ["python", "-m", "unittest"]}],
    )
    return workspace, state


async def make_patch(workspace, commit, n, changes):
    snapshot = await Snapshot.open(workspace, commit, True)
    for path, data in changes.items():
        args = DeleteArgs(path=path) if data is None else WriteArgs(path=path, content=data)
        await snapshot.change(args)
    return Patch(id=f"{n:032x}", commit=commit, patch=await snapshot.patch())


def setup_verification(monkeypatch, fn):
    async def open_docker(_):
        return SimpleNamespace(image_id="sha256:" + "1" * 64)

    monkeypatch.setattr(sandbox.Docker, "open", open_docker)
    monkeypatch.setattr(sandbox, "check_in_container", fn)


def test_combined_disjoint_lines_add_remove_and_verifies_pinned_trees(repo, monkeypatch):
    workspace, state = repo
    root = Path(workspace.path)
    (root / "source.txt").write_text("working copy must stay untouched\n")
    records = []

    async def compare(_docker, tree, entry, check):
        files = {path.name: path.read_text() for path in tree.iterdir()}
        records.append((tree.name, check.name, files))
        assert entry.is_file()
        return CheckResult(name=check.name, outcome="passed", exit_code=0, output="ok")

    setup_verification(monkeypatch, compare)

    async def run():
        commit = await current_commit(workspace)
        left = await make_patch(
            workspace,
            commit,
            1,
            {"source.txt": BASE.replace("first", "start"), "added.txt": ""},
        )
        right = await make_patch(
            workspace,
            commit,
            2,
            {"source.txt": BASE.replace("last", "end"), "remove.txt": None},
        )
        snapshot = await Snapshot.open(workspace, commit, True)
        result = await combine(snapshot, [left, right], Sandbox(image="fake:test"), state)
        assert sorted(snapshot.changes) == ["added.txt", "remove.txt", "source.txt"]
        return result

    result = asyncio.run(run())
    assert result.conflicts == []
    assert "+start" in result.patch and "+end" in result.patch
    assert [item.comparison for item in result.protected_checks] == ["passed_both"]
    assert [item.outcome for item in result.checks] == ["passed"]
    assert records == [
        ("base", "acceptance", {"source.txt": BASE, "remove.txt": "original\n"}),
        (
            "candidate",
            "acceptance",
            {"source.txt": BASE.replace("first", "start").replace("last", "end"), "added.txt": ""},
        ),
        (
            "candidate",
            "repo-test",
            {"source.txt": BASE.replace("first", "start").replace("last", "end"), "added.txt": ""},
        ),
    ]
    assert (root / "source.txt").read_text() == "working copy must stay untouched\n"
    assert (root / "remove.txt").read_text() == "original\n"
    assert not (root / "added.txt").exists()
    assert list(state.iterdir()) == []


@pytest.mark.parametrize(
    ("left", "right", "conflicts"),
    [
        (
            {"source.txt": BASE.replace("first", "A")},
            {"source.txt": BASE.replace("first", "B")},
            ["source.txt"],
        ),
        ({"remove.txt": None}, {"remove.txt": "edited\n"}, ["remove.txt"]),
        ({"new.txt": "a\n"}, {"new.txt": "b\n"}, ["new.txt"]),
        ({"new": "a\n"}, {"new/file": "b\n"}, ["new", "new/file"]),
        ({"Child/a": "a\n"}, {"child/b": "b\n"}, ["Child/a", "child/b"]),
    ],
)
def test_combined_reports_conflicts_before_checks(repo, monkeypatch, left, right, conflicts):
    workspace, state = repo

    async def fail_if_checks_started(_):
        pytest.fail("Docker must not run when source proposals conflict")

    monkeypatch.setattr(sandbox.Docker, "open", fail_if_checks_started)

    async def run():
        commit = await current_commit(workspace)
        a = await make_patch(workspace, commit, 1, left)
        b = await make_patch(workspace, commit, 2, right)
        snapshot = await Snapshot.open(workspace, commit, True)
        result = await combine(snapshot, [a, b], Sandbox(image="fake:test"), state)
        assert snapshot.changes == {}
        return result

    result = asyncio.run(run())
    assert result.conflicts == conflicts
    assert result.patch is None
    assert result.checks == result.protected_checks == []
    assert list(state.iterdir()) == []


def test_identical_edits_produce_one_patch(repo, monkeypatch):
    workspace, state = repo

    async def compare(_docker, _tree, _entry, check):
        return CheckResult(name=check.name, outcome="passed", exit_code=0, output="ok")

    setup_verification(monkeypatch, compare)

    async def run():
        commit = await current_commit(workspace)
        changes = {"source.txt": BASE.replace("first", "same")}
        a = await make_patch(workspace, commit, 1, changes)
        b = await make_patch(workspace, commit, 2, changes)
        snapshot = await Snapshot.open(workspace, commit, True)
        result = await combine(snapshot, [a, b], Sandbox(image="fake:test"), state)
        assert result.patch == a.patch
        assert result.conflicts == []

    asyncio.run(run())


def test_rejects_artifact_that_now_targets_excluded_path(repo):
    workspace, state = repo

    async def run():
        previous_policy = workspace.model_copy(update={"exclude": []})
        commit = await current_commit(workspace)
        invalid = await make_patch(previous_policy, commit, 1, {"exclude.txt": "changed\n"})
        valid = await make_patch(workspace, commit, 2, {"remove.txt": None})
        snapshot = await Snapshot.open(workspace, commit, True)
        with pytest.raises(RelayError, match="excluded path"):
            await combine(snapshot, [invalid, valid], Sandbox(image="fake:test"), state)
        assert snapshot.changes == {}
        assert (Path(workspace.path) / "exclude.txt").read_text() == "not visible\n"

    asyncio.run(run())


def test_rejects_new_executable_mode_in_stored_artifact(repo):
    workspace, state = repo

    async def run():
        commit = await current_commit(workspace)
        invalid = await make_patch(workspace, commit, 1, {"new.txt": "text\n"})
        invalid.patch = invalid.patch.replace("new file mode 100644", "new file mode 100755")
        valid = await make_patch(workspace, commit, 2, {"remove.txt": None})
        snapshot = await Snapshot.open(workspace, commit, True)
        with pytest.raises(RelayError, match="regular non-executable"):
            await combine(snapshot, [invalid, valid], Sandbox(image="fake:test"), state)
        assert not (Path(workspace.path) / "new.txt").exists()

    asyncio.run(run())


def test_combined_real_protected_checker(repo):
    image = os.environ.get("AGENTRELAY_PROTECTED_SMOKE_IMAGE")
    if os.environ.get("AGENTRELAY_DOCKER_SMOKE") != "1" or not image:
        pytest.skip("set the Docker smoke flag and provide the protected-check image")

    workspace, state = repo
    root = Path(workspace.path)
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("value = 1\n")
    git(root, "add", "src/app.py")
    git(root, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "Fixture")
    workspace = workspace.model_copy(
        update={
            "checks": [],
            "protected_checks": [
                ProtectedCheck(
                    name="protected",
                    executable="/opt/agentrelay-checks/verify-value",
                    args=["2"],
                )
            ],
        }
    )

    async def run():
        commit = await current_commit(workspace)
        left = await make_patch(workspace, commit, 1, {"src/app.py": "value = 2\n"})
        right = await make_patch(workspace, commit, 2, {"readme.txt": "additional change\n"})
        snapshot = await Snapshot.open(workspace, commit, True)
        return await combine(snapshot, [left, right], Sandbox(image=image), state)

    result = asyncio.run(run())
    assert result.patch and "+value = 2" in result.patch and "+additional change" in result.patch
    assert [item.comparison for item in result.protected_checks] == ["fixed"]
    assert result.protected_checks[0].base.output.strip() == "value = 1"
    assert result.protected_checks[0].candidate.output.strip() == "value = 2"
    assert result.protected_checks[0].image_id.startswith("sha256:")
    assert (root / "src" / "app.py").read_text() == "value = 1\n"
    assert not (root / "readme.txt").exists()
