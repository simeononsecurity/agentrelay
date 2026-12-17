import fcntl
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .domain import (
    CheckResult,
    FailureKind,
    JobDetail,
    JobRequest,
    JobsPage,
    JobSummary,
    Patch,
    ProtectedCheckResult,
    RelayError,
    RouteDecision,
    Status,
    Usage,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    request_id TEXT UNIQUE,
    request TEXT NOT NULL,
    mode TEXT NOT NULL,
    workspace TEXT,
    status TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    commit_sha TEXT,
    endpoint TEXT,
    model TEXT,
    submitted_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    usage TEXT NOT NULL DEFAULT '{}',
    changed_paths TEXT NOT NULL DEFAULT '[]',
    checks TEXT NOT NULL DEFAULT '[]',
    protected_checks TEXT NOT NULL DEFAULT '[]',
    routing TEXT,
    failure_kind TEXT,
    request_digest TEXT,
    artifact_expired INTEGER NOT NULL DEFAULT 0,
    merge_conflicts TEXT NOT NULL DEFAULT '[]',
    patch TEXT
);
CREATE INDEX IF NOT EXISTS job_queue ON jobs(status, submitted_at, id);
CREATE INDEX IF NOT EXISTS job_recent ON jobs(submitted_at, id);
"""

ROUTE_INDEX = """
CREATE INDEX IF NOT EXISTS job_route_started ON jobs(started_at, endpoint, model)
WHERE started_at IS NOT NULL
"""

RELEASE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS combine_sources (
        job_id TEXT NOT NULL REFERENCES jobs(id),
        source_id TEXT NOT NULL REFERENCES jobs(id),
        PRIMARY KEY(job_id, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS combine_source_refs ON combine_sources(source_id, job_id)",
    "CREATE INDEX IF NOT EXISTS retention_ready ON jobs(workspace, finished_at) "
    "WHERE artifact_expired = 0",
    """
    CREATE INDEX IF NOT EXISTS evaluation_job_history
    ON jobs(workspace, json_extract(request, '$.evidence_key'), finished_at)
    WHERE finished_at IS NOT NULL
    """,
)


def payload_digest(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()


SUMMARY_SQL = """
id, status, mode, workspace, endpoint, model, commit_sha AS "commit",
submitted_at, started_at, finished_at, cancel_requested, patch IS NOT NULL AS has_patch
"""


class Store:
    def __init__(self, state_dir: Path):
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state_dir.stat().st_uid != os.getuid() or state_dir.stat().st_mode & 0o077:
            raise RelayError("state_dir must be owned by this user with permissions 0700")
        self.directory = state_dir
        self.path = state_dir / "jobs.sqlite3"
        # SQLite's first WAL transition can fail immediately when two processes open a new DB.
        with (state_dir / "schema.lock").open("a") as lock, self.connect() as conn:
            fcntl.flock(lock, fcntl.LOCK_EX)
            conn.execute("PRAGMA journal_mode = WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 4:
                return
            if version not in {0, 1, 2, 3}:
                raise RelayError("job database schema is newer than this version of AgentRelay")
            from .batches import BATCH_SCHEMA
            from .controls import BUDGET_SCHEMA
            from .remote import AUDIT_SCHEMA

            conn.execute("BEGIN IMMEDIATE")
            if version == 0:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        conn.execute(statement)
            elif version < 3:
                if version == 1:
                    conn.execute("ALTER TABLE jobs ADD COLUMN checks TEXT NOT NULL DEFAULT '[]'")
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN protected_checks TEXT NOT NULL DEFAULT '[]'"
                )
                conn.execute("ALTER TABLE jobs ADD COLUMN routing TEXT")
                conn.execute("ALTER TABLE jobs ADD COLUMN failure_kind TEXT")
            conn.execute(ROUTE_INDEX)
            for statement in BATCH_SCHEMA:
                conn.execute(statement)
            if version != 0:
                conn.execute("ALTER TABLE jobs ADD COLUMN request_digest TEXT")
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN artifact_expired INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN merge_conflicts TEXT NOT NULL DEFAULT '[]'"
                )
            if version == 3:
                conn.execute("ALTER TABLE batches ADD COLUMN request_digest TEXT")
            for statement in (*RELEASE_SCHEMA, *BUDGET_SCHEMA, *AUDIT_SCHEMA):
                conn.execute(statement)
            conn.execute("PRAGMA user_version = 4")
            conn.commit()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def worker_lock(self) -> Iterator[None]:
        with (self.directory / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RelayError("a worker already owns this state_dir") from None
            yield

    def _existing(self, conn: sqlite3.Connection, request: JobRequest) -> str | None:
        if request.request_id is None:
            return None
        row = conn.execute(
            "SELECT id, request, request_digest FROM jobs WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if row is None:
            return None
        digest = row["request_digest"]
        matches = (
            payload_digest(request.model_dump_json()) == digest
            if digest is not None
            else JobRequest.model_validate_json(row["request"]) == request
        )
        if not matches:
            raise RelayError("request_id already belongs to a different job")
        return row["id"]

    def existing(self, request: JobRequest) -> str | None:
        with self.connect() as conn:
            return self._existing(conn, request)

    def submit(self, request: JobRequest, fingerprint: str, commit: str | None, limit: int) -> str:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._existing(conn, request)
            if existing is not None:
                return existing
            if (
                conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
                >= limit
            ):
                raise RelayError("job queue is full; wait for jobs to start or cancel queued work")
            if request.source_job_ids:
                if commit is None:
                    raise RelayError("combined verification requires a common base")
                for source in request.source_job_ids:
                    row = conn.execute(
                        "SELECT commit_sha, patch IS NOT NULL FROM jobs "
                        "WHERE id = ? AND workspace = ? "
                        "AND status IN ('succeeded', 'failed')",
                        (source, request.workspace),
                    ).fetchone()
                    if row is None or row[0] != commit or not row[1]:
                        raise RelayError(
                            "source jobs must have available patches for one workspace and base"
                        )
            job_id = self.insert_queued(conn, request, fingerprint, commit)
            conn.executemany(
                "INSERT INTO combine_sources(job_id, source_id) VALUES (?, ?)",
                [(job_id, source) for source in request.source_job_ids],
            )
            conn.commit()
        return job_id

    @staticmethod
    def insert_queued(
        conn: sqlite3.Connection,
        request: JobRequest,
        fingerprint: str,
        commit: str | None,
    ) -> str:
        job_id = uuid4().hex
        conn.execute(
            "INSERT INTO jobs(id, request_id, request, mode, workspace, status, "
            "fingerprint, commit_sha, submitted_at) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
            (
                job_id,
                request.request_id,
                request.model_dump_json(),
                request.mode,
                request.workspace,
                fingerprint,
                commit,
                time.time(),
            ),
        )
        return job_id

    def job(self, job_id: str) -> JobDetail:
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT {SUMMARY_SQL}, request, result, error, usage, changed_paths, checks, "
                "protected_checks, routing, failure_kind, artifact_expired, merge_conflicts "
                "FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise RelayError("unknown job ID")
        values = dict(row)
        request = JobRequest.model_validate_json(values.pop("request"))
        values["usage"] = Usage.model_validate_json(values["usage"])
        values["changed_paths"] = json.loads(values["changed_paths"])
        values["checks"] = json.loads(values["checks"])
        values["merge_conflicts"] = json.loads(values["merge_conflicts"])
        values["protected_checks"] = json.loads(values["protected_checks"])
        if values["routing"] is not None:
            values["routing"] = RouteDecision.model_validate_json(values["routing"])
        return JobDetail(
            **values,
            runner=request.runner,
            source_job_ids=request.source_job_ids,
            evaluation=request.evaluation,
            requested_endpoint=request.endpoint,
            requested_model=request.model,
        )

    def jobs(
        self,
        limit: int,
        before: str | None,
        status: Status | None,
        *,
        workspaces: frozenset[str] | None = None,
    ) -> JobsPage:
        with self.connect() as conn:
            cursor = None
            if before is not None:
                cursor = conn.execute(
                    "SELECT submitted_at, id, workspace FROM jobs WHERE id = ?", (before,)
                ).fetchone()
                if cursor is None or (
                    workspaces is not None and cursor["workspace"] not in workspaces
                ):
                    raise RelayError("unknown pagination cursor")
            if workspaces is not None and not workspaces:
                return JobsPage(jobs=[])
            predicates, params = [], []
            if workspaces is not None:
                predicates.append("workspace IN (" + ", ".join("?" for _ in workspaces) + ")")
                params.extend(sorted(workspaces))
            if cursor is not None:
                predicates.append("(submitted_at, id) < (?, ?)")
                params.extend((cursor["submitted_at"], cursor["id"]))
            if status is not None:
                predicates.append("status = ?")
                params.append(status)
            where = " WHERE " + " AND ".join(predicates) if predicates else ""
            rows = conn.execute(
                f"SELECT {SUMMARY_SQL} FROM jobs{where} "
                "ORDER BY submitted_at DESC, id DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
        return JobsPage(
            jobs=[JobSummary.model_validate(dict(row)) for row in rows[:limit]],
            next_before=rows[limit - 1]["id"] if len(rows) > limit else None,
        )

    def get_patch(self, job_id: str) -> Patch:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT commit_sha, patch, checks, protected_checks FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise RelayError("unknown job ID")
        if row["patch"] is None:
            raise RelayError("job has no patch; check its status and result")
        return Patch(
            id=job_id,
            commit=row["commit_sha"],
            patch=row["patch"],
            checks=json.loads(row["checks"]),
            protected_checks=json.loads(row["protected_checks"]),
        )

    def pending(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT id, request, fingerprint, commit_sha FROM jobs WHERE status = 'queued' "
                "ORDER BY submitted_at, id"
            ).fetchall()

    def claim(
        self,
        job_id: str,
        endpoint: str,
        model: str,
        routing: RouteDecision | None = None,
    ) -> bool:
        with self.connect() as conn:
            change = conn.execute(
                "UPDATE jobs SET status = 'running', endpoint = ?, model = ?, started_at = ?, "
                "routing = ? WHERE id = ? AND status = 'queued'",
                (
                    endpoint,
                    model,
                    time.time(),
                    routing.model_dump_json() if routing else None,
                    job_id,
                ),
            )
            return change.rowcount == 1

    def cancel(self, job_id: str) -> JobDetail:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET cancel_requested = 1, "
                "status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END, "
                "finished_at = CASE WHEN status = 'queued' THEN ? ELSE finished_at END "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (time.time(), job_id),
            )
        return self.job(job_id)

    def cancellation_ids(self) -> set[str]:
        with self.connect() as conn:
            return {
                row[0]
                for row in conn.execute(
                    "SELECT id FROM jobs WHERE status = 'running' AND cancel_requested = 1"
                )
            }

    def recover_running(self) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = CASE WHEN cancel_requested THEN 'cancelled' "
                "ELSE 'interrupted' END, finished_at = ?, "
                "error = CASE WHEN cancel_requested THEN NULL "
                "ELSE 'worker stopped before finishing' END, "
                "failure_kind = CASE WHEN cancel_requested THEN NULL ELSE 'worker' END "
                "WHERE status = 'running'",
                (time.time(),),
            )

    def reject(self, job_id: str, message: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, finished_at = ?, "
                "failure_kind = 'policy' "
                "WHERE id = ? AND status = 'queued'",
                (message, time.time(), job_id),
            )

    def finish(
        self,
        job_id: str,
        status: Status,
        usage: Usage,
        *,
        result: str | None = None,
        error: str | None = None,
        patch: str | None = None,
        paths: list[str] | None = None,
        checks: list[CheckResult] | None = None,
        protected_checks: list[ProtectedCheckResult] | None = None,
        failure_kind: FailureKind | None = None,
        merge_conflicts: list[str] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET finished_at = ?, usage = ?,
                    status = CASE WHEN cancel_requested THEN 'cancelled' ELSE ? END,
                    result = CASE WHEN cancel_requested THEN NULL ELSE ? END,
                    error = CASE WHEN cancel_requested THEN NULL ELSE ? END,
                    patch = CASE WHEN cancel_requested THEN NULL ELSE ? END,
                    changed_paths = CASE WHEN cancel_requested THEN '[]' ELSE ? END,
                    checks = CASE WHEN cancel_requested THEN '[]' ELSE ? END,
                    protected_checks = CASE WHEN cancel_requested THEN '[]' ELSE ? END,
                    failure_kind = CASE WHEN cancel_requested THEN NULL ELSE ? END,
                    merge_conflicts = CASE WHEN cancel_requested THEN '[]' ELSE ? END
                WHERE id = ? AND status = 'running'
                """,
                (
                    time.time(),
                    usage.model_dump_json(),
                    status,
                    result,
                    error,
                    patch,
                    json.dumps(paths or []),
                    json.dumps([check.model_dump() for check in checks or []]),
                    json.dumps([check.model_dump() for check in protected_checks or []]),
                    failure_kind,
                    json.dumps(merge_conflicts or []),
                    job_id,
                ),
            )
