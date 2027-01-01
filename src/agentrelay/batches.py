import json
import sqlite3
from itertools import combinations
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from .config import ModelId, Name, StrictModel
from .domain import (
    CheckResult,
    Comparison,
    FailureKind,
    JobId,
    JobRequest,
    JobSummary,
    Orchestrator,
    ProtectedCheckResult,
    Purpose,
    RelayError,
    RequestId,
    Runner,
    Task,
)
from .workspace import current_commit

if TYPE_CHECKING:
    from .service import Relay

BATCH_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS batches (
        id TEXT PRIMARY KEY,
        request_id TEXT UNIQUE,
        request TEXT NOT NULL,
        request_digest TEXT,
        workspace TEXT NOT NULL,
        commit_sha TEXT NOT NULL,
        submitted_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS batch_jobs (
        batch_id TEXT NOT NULL REFERENCES batches(id),
        job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
        position INTEGER NOT NULL,
        label TEXT,
        PRIMARY KEY (batch_id, position)
    )
    """,
)

MAX_REPORTED_OVERLAPS = 64
BatchId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
CodingMode = Literal["inspect", "propose"]
OverlapKind = Literal["same_file", "case_collision", "file_directory_collision"]
CheckOutcome = Literal["passed", "failed", "timed_out", "unavailable"]


class BatchItem(StrictModel):
    preferred_model: ModelId | None = Field(default=None, exclude_if=lambda v: v is None)
    task: Task
    label: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    mode: CodingMode = "propose"
    runner: Runner = "builtin"
    endpoint: Name | None = None
    model: ModelId | None = None

    def job_request(self, workspace: str) -> JobRequest:
        return JobRequest(
            task=self.task,
            preferred_model=self.preferred_model,
            mode=self.mode,
            runner=self.runner,
            workspace=workspace,
            endpoint=self.endpoint,
            model=self.model,
        )


class BatchRequest(StrictModel):
    orchestrator: Orchestrator | None = Field(default=None, exclude_if=lambda v: v is None)
    purpose: Purpose = "work"
    workspace: Name
    items: list[BatchItem] = Field(min_length=2, max_length=12)
    request_id: RequestId | None = None

    @model_validator(mode="after")
    def validate_tasks(self) -> "BatchRequest":
        for item in self.items:
            item.job_request(self.workspace)
        return self


class BatchCheck(BaseModel):
    name: Name
    outcome: CheckOutcome


class BatchProtectedCheck(BaseModel):
    name: Name
    base_outcome: CheckOutcome
    candidate_outcome: CheckOutcome
    comparison: Comparison


class BatchJob(JobSummary):
    position: int
    label: str | None = None
    runner: Runner
    requested_endpoint: Name | None = None
    requested_model: ModelId | None = None
    failure_kind: FailureKind | None = None
    changed_file_count: int
    checks: list[BatchCheck]
    protected_checks: list[BatchProtectedCheck]


class PatchOverlap(BaseModel):
    kind: OverlapKind
    left_job_id: JobId
    left_path: str
    right_job_id: JobId
    right_path: str


class BatchReport(BaseModel):
    id: BatchId
    workspace: Name
    commit: str
    submitted_at: float
    state: Literal["queued", "in_progress", "completed"]
    jobs: list[BatchJob]
    overlaps: list[PatchOverlap]
    overlap_count: int


def path_overlap(left: str, right: str) -> OverlapKind | None:
    if left == right:
        return "same_file"
    folded_left = left.casefold()
    folded_right = right.casefold()
    if folded_left == folded_right:
        return "case_collision"
    if folded_left.startswith(folded_right + "/") or folded_right.startswith(folded_left + "/"):
        return "file_directory_collision"
    return None


def patch_overlaps(paths: dict[str, list[str]]) -> tuple[list[PatchOverlap], int]:
    overlaps: list[PatchOverlap] = []
    count = 0
    unique_paths = [(job_id, sorted(set(changed))) for job_id, changed in paths.items()]
    for (left_id, left_paths), (right_id, right_paths) in combinations(unique_paths, 2):
        for left in left_paths:
            for right in right_paths:
                kind = path_overlap(left, right)
                if kind is None:
                    continue
                count += 1
                if len(overlaps) < MAX_REPORTED_OVERLAPS:
                    overlaps.append(
                        PatchOverlap(
                            kind=kind,
                            left_job_id=left_id,
                            left_path=left,
                            right_job_id=right_id,
                            right_path=right,
                        )
                    )
    return overlaps, count


class BatchService:
    def __init__(self, relay: "Relay"):
        self.relay = relay
        self.store = relay.store

    @staticmethod
    def _existing(
        conn: sqlite3.Connection,
        request: BatchRequest,
        owner: str | None,
    ) -> str | None:
        if request.request_id is None:
            return None
        from .store import digest_matches

        row = conn.execute(
            "SELECT id, request, request_digest, owner FROM batches WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if row is None:
            return None
        if row["owner"] != owner:
            raise RelayError("request_id already belongs to a different batch")
        saved = row["request_digest"]
        matches = (
            digest_matches(request, saved)
            if saved is not None
            else BatchRequest.model_validate_json(row["request"]) == request
        )
        if not matches:
            raise RelayError("request_id already belongs to a different batch")
        return row["id"]

    async def submit(self, request: BatchRequest, *, owner: str | None = None) -> BatchReport:
        with self.store.connect() as conn:
            existing = self._existing(conn, request, owner)
        if existing is not None:
            return self.status(existing)

        jobs = [item.job_request(request.workspace) for item in request.items]
        for position, job in enumerate(jobs, 1):
            job.purpose = request.purpose
            job.orchestrator = request.orchestrator
            try:
                if not self.relay.routes(job):
                    raise RelayError(
                        "no configured route matches; check model, endpoint and workspace"
                    )
            except RelayError as error:
                raise RelayError(f"batch item {position}: {error}") from error
        commit = await current_commit(self.relay.settings.workspaces[request.workspace])

        batch_id = self.insert(request, jobs, commit, owner=owner)
        return self.status(batch_id)

    def insert(
        self,
        request: BatchRequest,
        jobs: list[JobRequest],
        commit: str,
        *,
        owner: str | None = None,
    ) -> str:
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._existing(conn, request, owner)
            if existing is not None:
                return existing
            queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
            if queued + len(jobs) > self.relay.settings.max_queue:
                raise RelayError("job queue has insufficient room for the entire batch")

            from .window import check_window

            check_window(conn, self.relay.settings, jobs)
            batch_id = uuid4().hex
            conn.execute(
                "INSERT INTO batches(id, request_id, request, workspace, "
                "commit_sha, submitted_at, owner) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    request.request_id,
                    request.model_dump_json(),
                    request.workspace,
                    commit,
                    self.store.database_now(conn),
                    owner,
                ),
            )
            for position, (item, job) in enumerate(zip(request.items, jobs, strict=True), 1):
                job_id = self.store.insert_queued(
                    conn, job, self.relay.fingerprint, commit, owner=owner
                )
                conn.execute(
                    "INSERT INTO batch_jobs(batch_id, job_id, position, label) VALUES (?, ?, ?, ?)",
                    (batch_id, job_id, position, item.label),
                )
            conn.commit()
        return batch_id

    def status(self, batch_id: str) -> BatchReport:
        from .store import SUMMARY_SQL

        with self.store.connect() as conn:
            conn.execute("BEGIN")
            batch = conn.execute(
                'SELECT id, workspace, commit_sha AS "commit", submitted_at FROM batches '
                "WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise RelayError("unknown batch ID")
            rows = conn.execute(
                f"SELECT {SUMMARY_SQL}, position, label, request, changed_paths, checks, "
                "protected_checks, failure_kind "
                "FROM batch_jobs JOIN jobs ON jobs.id = batch_jobs.job_id "
                "WHERE batch_id = ? ORDER BY position",
                (batch_id,),
            ).fetchall()

        jobs: list[BatchJob] = []
        patch_paths: dict[str, list[str]] = {}
        for row in rows:
            data = dict(row)
            request = JobRequest.model_validate_json(data.pop("request"))
            paths = json.loads(data.pop("changed_paths"))
            checks = [
                BatchCheck(name=check.name, outcome=check.outcome)
                for check in map(CheckResult.model_validate, json.loads(data.pop("checks")))
            ]
            protected = [
                BatchProtectedCheck(
                    name=check.name,
                    base_outcome=check.base.outcome,
                    candidate_outcome=check.candidate.outcome,
                    comparison=check.comparison,
                )
                for check in map(
                    ProtectedCheckResult.model_validate, json.loads(data.pop("protected_checks"))
                )
            ]
            job = BatchJob(
                **data,
                runner=request.runner,
                requested_endpoint=request.endpoint,
                requested_model=request.model,
                changed_file_count=len(paths),
                checks=checks,
                protected_checks=protected,
            )
            jobs.append(job)
            if job.has_patch:
                patch_paths[job.id] = paths

        statuses = {job.status for job in jobs}
        if statuses == {"queued"}:
            state = "queued"
        elif statuses.isdisjoint({"queued", "running"}):
            state = "completed"
        else:
            state = "in_progress"
        overlaps, count = patch_overlaps(patch_paths)
        return BatchReport(
            **dict(batch), state=state, jobs=jobs, overlaps=overlaps, overlap_count=count
        )
