import asyncio
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentrelay.batches import MAX_REPORTED_OVERLAPS, BatchItem, BatchRequest, BatchService
from agentrelay.config import Settings
from agentrelay.domain import CheckResult, JobRequest, ProtectedCheckResult, RelayError, Usage
from agentrelay.service import Relay
from agentrelay.store import Store
from agentrelay.workspace import current_commit


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def commit_file(repo: Path, text: str) -> str:
    (repo / "main.py").write_text(text)
    git(repo, "add", "main.py")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", text)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def relay(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    commit_file(repo, "value = 1\n")
    settings = Settings.model_validate(
        {
            "max_queue": 3,
            "endpoints": {
                "one": {"base_url": "https://one.invalid/v1", "models": {"fixture": {}}},
                "two": {"base_url": "https://two.invalid/v1", "models": {"fixture": {}}},
            },
            "workspaces": {
                "code": {
                    "path": str(repo),
                    "endpoints": ["one", "two"],
                    "include": ["*"],
                    "writable": True,
                },
            },
        }
    )
    return Relay(settings, Store(tmp_path / "state"))


def request(request_id=None):
    return BatchRequest(
        workspace="code",
        items=[
            BatchItem(task="First edit.", label="Option one", endpoint="one"),
            BatchItem(task="Second edit.", label="Option two", endpoint="two"),
        ],
        request_id=request_id,
    )


def test_batch_uses_one_pinned_commit_and_deduplicates_concurrent_retries(relay, monkeypatch):
    service = BatchService(relay)
    repo = Path(relay.settings.workspaces["code"].path)
    base = git(repo, "rev-parse", "HEAD")
    seen = []

    async def case():
        both_preparing = asyncio.Event()

        async def resolve(workspace):
            resolved = await current_commit(workspace)
            seen.append(resolved)
            if len(seen) == 2:
                commit_file(repo, "value = 2\n")
                both_preparing.set()
            await asyncio.wait_for(both_preparing.wait(), timeout=3)
            return resolved

        monkeypatch.setattr("agentrelay.batches.current_commit", resolve)
        one, two = await asyncio.gather(
            service.submit(request("replay")), service.submit(request("replay"))
        )
        assert one.id == two.id
        assert await service.submit(request("replay")) == one
        changed = request("replay")
        changed.items[0].task = "Different edit."
        with pytest.raises(RelayError, match="different batch"):
            await service.submit(changed)
        return one

    batch = asyncio.run(case())
    assert seen == [base, base]
    assert git(repo, "rev-parse", "HEAD") != base
    assert batch.commit == base
    assert batch.state == "queued"
    assert [job.commit for job in batch.jobs] == [base, base]
    assert [job.position for job in batch.jobs] == [1, 2]
    assert [job.requested_endpoint for job in batch.jobs] == ["one", "two"]
    assert len(relay.store.jobs(20, None, None).jobs) == 2


def test_batch_preflight_and_capacity_reject_without_partial_queue_writes(relay):
    service = BatchService(relay)
    invalid_route = request()
    invalid_route.items[1].endpoint = "missing"
    with pytest.raises(RelayError, match="batch item 2: no configured route"):
        asyncio.run(service.submit(invalid_route))
    with pytest.raises(ValidationError, match="nonblank"):
        BatchRequest(workspace="code", items=[BatchItem(task="A"), BatchItem(task=" ")])
    for task in ("Existing A", "Existing B"):
        asyncio.run(relay.submit(JobRequest(task=task, mode="complete")))
    with pytest.raises(RelayError, match="entire batch"):
        asyncio.run(service.submit(request()))
    with pytest.raises(RelayError, match="unknown batch ID"):
        service.status("0" * 32)
    with relay.store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM batch_jobs").fetchone()[0] == 0
    assert len(relay.store.jobs(20, None, None).jobs) == 2


def test_report_flags_overlaps_between_patches_and_references_check_evidence(relay):
    service = BatchService(relay)
    batch = asyncio.run(service.submit(request()))
    left, right = batch.jobs
    relay.store.claim(left.id, "one", "fixture")
    assert service.status(batch.id).state == "in_progress"
    relay.store.finish(
        left.id,
        "succeeded",
        Usage(),
        patch="left patch",
        paths=["shared.py", "Upper.py", "folder", "left.py"],
        checks=[CheckResult(name="check", outcome="passed", exit_code=0, output="detail")],
    )
    relay.store.claim(right.id, "two", "fixture")
    relay.store.finish(
        right.id,
        "failed",
        Usage(),
        patch="failed check still left a patch",
        paths=["shared.py", "upper.py", "Folder/new.py", "right.py"],
        protected_checks=[
            ProtectedCheckResult(
                name="protected",
                base=CheckResult(name="protected", outcome="passed", exit_code=0, output="base"),
                candidate=CheckResult(
                    name="protected", outcome="failed", exit_code=1, output="protected transcript"
                ),
                comparison="regression",
            )
        ],
    )
    report = service.status(batch.id)
    assert report.state == "completed"
    assert report.overlap_count == 3
    assert {overlap.kind for overlap in report.overlaps} == {
        "same_file",
        "case_collision",
        "file_directory_collision",
    }
    assert {overlap.left_job_id for overlap in report.overlaps} == {left.id}
    assert {overlap.right_job_id for overlap in report.overlaps} == {right.id}
    assert report.jobs[0].changed_file_count == 4
    assert report.jobs[0].checks[0].model_dump() == {"name": "check", "outcome": "passed"}
    assert report.jobs[1].protected_checks[0].model_dump() == {
        "name": "protected",
        "base_outcome": "passed",
        "candidate_outcome": "failed",
        "comparison": "regression",
    }
    assert "detail" not in report.model_dump_json()
    assert "protected transcript" not in report.model_dump_json()
    assert "First edit" not in report.model_dump_json()


def test_report_limit_keeps_full_overlap_count(relay):
    service = BatchService(Relay(relay.settings.model_copy(update={"max_queue": 4}), relay.store))
    batch = asyncio.run(
        service.submit(
            BatchRequest(workspace="code", items=[BatchItem(task="Repeat") for _ in range(4)])
        )
    )
    for job in batch.jobs:
        relay.store.claim(job.id, "one", "fixture")
        relay.store.finish(
            job.id,
            "succeeded",
            Usage(),
            patch="patch",
            paths=[f"{index}.py" for index in range(32)],
        )
    report = service.status(batch.id)
    assert report.overlap_count == 192
    assert len(report.overlaps) == MAX_REPORTED_OVERLAPS


def test_batch_rolls_back_after_an_insert_failure(relay, monkeypatch):
    insert = relay.store.insert_queued
    attempted = []

    def fail_second(conn, job, fingerprint, commit, *, owner=None):
        attempted.append(job)
        if len(attempted) == 2:
            raise RelayError("fixture insertion failure")
        return insert(conn, job, fingerprint, commit, owner=owner)

    monkeypatch.setattr(relay.store, "insert_queued", fail_second)
    with pytest.raises(RelayError, match="fixture insertion failure"):
        asyncio.run(BatchService(relay).submit(request()))
    assert len(attempted) == 2
    with relay.store.connect() as conn:
        for table in ("batches", "batch_jobs", "jobs"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_batch_window_all_or_none(relay):
    relay.settings.workspaces["code"].submission_waves = 1
    relay.settings.max_active = 2
    service = BatchService(relay)
    oversized = request("oversized")
    oversized.items[1].endpoint = "one"
    with pytest.raises(RelayError, match="submission window"):
        asyncio.run(service.submit(oversized))
    assert not list(relay.store.pending())
    accepted = asyncio.run(service.submit(request("replayed")))
    assert len(accepted.jobs) == 2
    assert asyncio.run(service.submit(request("replayed"))).id == accepted.id
