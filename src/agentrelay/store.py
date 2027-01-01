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

from . import admission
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
from .postgres import Postgres, PostgresConnection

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

HEARTBEAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_heartbeats (
    id TEXT PRIMARY KEY,
    seen_at DOUBLE PRECISION NOT NULL
)
"""

OWNER_SCHEMA = (
    "ALTER TABLE jobs ADD COLUMN owner TEXT",
    "ALTER TABLE batches ADD COLUMN owner TEXT",
    "CREATE INDEX IF NOT EXISTS job_owner_recent ON jobs(owner, workspace, submitted_at, id)",
)

LEASE_SCHEMA = (
    "ALTER TABLE jobs ADD COLUMN lease_token TEXT",
    "ALTER TABLE jobs ADD COLUMN lease_expires DOUBLE PRECISION",
    "CREATE INDEX IF NOT EXISTS job_lease ON jobs(lease_expires) WHERE status = 'running'",
)
SCHEMA_VERSION = 7
SKIP_SCHEMA = (
    "ALTER TABLE remote_audit ADD COLUMN skip_assignment TEXT",
    "ALTER TABLE remote_audit ADD COLUMN orchestrator TEXT",
    "CREATE INDEX IF NOT EXISTS audit_skip_assignment ON remote_audit(skip_assignment) "
    "WHERE skip_assignment IS NOT NULL",
)
TELEMETRY_SCHEMA = (
    "ALTER TABLE remote_audit ADD COLUMN latency_ms INTEGER",
    "ALTER TABLE remote_audit ADD COLUMN issue TEXT",
    "CREATE INDEX IF NOT EXISTS audit_target ON remote_audit(target,client_id)",
    "CREATE INDEX IF NOT EXISTS job_outcome ON jobs(workspace,owner,finished_at)",
)
LEASE_SECONDS = 30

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


def upgrade_statements(version: int):
    if version == 5:
        yield from TELEMETRY_SCHEMA
    yield from SKIP_SCHEMA


def payload_digest(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()


def digest_matches(request, saved: str) -> bool:
    # Expired requests from older versions lack the purpose field.
    return payload_digest(request.model_dump_json()) == saved or (
        request.purpose == "work"
        and payload_digest(request.model_dump_json(exclude={"purpose"})) == saved
    )


SUMMARY_SQL = """
id, status, mode, workspace, endpoint, model, commit_sha AS "commit",
json_extract(request, '$.purpose') AS purpose,
json_extract(request, '$.assignment.profile') AS profile,
json_extract(request, '$.assignment.parent_job_id') AS parent_job_id,
submitted_at, started_at, finished_at, cancel_requested, patch IS NOT NULL AS has_patch
"""


class Store:
    def __init__(self, state_dir: Path, *, postgres_dsn: str | None = None):
        self.postgres = Postgres(postgres_dsn) if postgres_dsn is not None else None
        self.distributed = self.postgres is not None
        self.directory = state_dir
        self.path = state_dir / "jobs.sqlite3"
        if self.postgres is not None:
            try:
                self.initialize_postgres()
            except BaseException:
                self.close()
                raise
            return
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state_dir.stat().st_uid != os.getuid() or state_dir.stat().st_mode & 0o077:
            raise RelayError("state_dir must be owned by this user with permissions 0700")
        # SQLite's first WAL transition can fail immediately when two processes open a new DB.
        with (state_dir / "schema.lock").open("a") as lock, self.connect() as conn:
            fcntl.flock(lock, fcntl.LOCK_EX)
            conn.execute("PRAGMA journal_mode = WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if version not in {0, 1, 2, 3, 4, 5, 6}:
                raise RelayError("job database schema is newer than this version of AgentRelay")
            from .batches import BATCH_SCHEMA
            from .controls import BUDGET_SCHEMA
            from .remote import AUDIT_SCHEMA

            conn.execute("BEGIN IMMEDIATE")
            if version == 0:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        conn.execute(statement)
            elif version in (5, 6):
                for statement in upgrade_statements(version):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.commit()
                return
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
            if version in {1, 2, 3}:
                conn.execute("ALTER TABLE jobs ADD COLUMN request_digest TEXT")
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN artifact_expired INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN merge_conflicts TEXT NOT NULL DEFAULT '[]'"
                )
            if version == 3:
                conn.execute("ALTER TABLE batches ADD COLUMN request_digest TEXT")
            for statement in (*RELEASE_SCHEMA, *BUDGET_SCHEMA, *AUDIT_SCHEMA, HEARTBEAT_SCHEMA):
                conn.execute(statement)
            for statement in (*OWNER_SCHEMA, *LEASE_SCHEMA, *TELEMETRY_SCHEMA, *SKIP_SCHEMA):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

    def initialize_postgres(self) -> None:
        from .batches import BATCH_SCHEMA
        from .controls import BUDGET_SCHEMA
        from .remote import AUDIT_SCHEMA

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS agentrelay_schema_version "
                "(singleton INTEGER PRIMARY KEY CHECK (singleton = 1), version INTEGER NOT NULL)"
            )
            previous = conn.execute(
                "SELECT version FROM agentrelay_schema_version WHERE singleton = 1"
            ).fetchone()
            if previous is not None:
                if previous[0] in (5, 6):
                    for statement in upgrade_statements(previous[0]):
                        conn.execute(statement)
                    conn.execute(
                        "UPDATE agentrelay_schema_version SET version=? WHERE singleton=1",
                        (SCHEMA_VERSION,),
                    )
                    conn.commit()
                    return
                if previous[0] != SCHEMA_VERSION:
                    raise RelayError("unsupported AgentRelay PostgreSQL schema version")
                return
            statements = (
                *SCHEMA.split(";"),
                ROUTE_INDEX,
                *BATCH_SCHEMA,
                *RELEASE_SCHEMA,
                *BUDGET_SCHEMA,
                *AUDIT_SCHEMA,
                HEARTBEAT_SCHEMA,
                *OWNER_SCHEMA,
                *LEASE_SCHEMA,
                *TELEMETRY_SCHEMA,
                *SKIP_SCHEMA,
            )
            for statement in statements:
                if statement.strip():
                    conn.execute(statement)
            conn.execute(
                "INSERT INTO agentrelay_schema_version(singleton, version) VALUES (1, ?)",
                (SCHEMA_VERSION,),
            )
            conn.commit()

    def close(self) -> None:
        if self.postgres is not None:
            self.postgres.close()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection | PostgresConnection]:
        if self.postgres is not None:
            with self.postgres.connect() as conn:
                yield conn
            return
        conn = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def worker_lock(self) -> Iterator[None]:
        if self.distributed:
            yield
            return
        with (self.directory / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RelayError("a worker already owns this state_dir") from None
            yield

    @staticmethod
    def database_now(conn) -> float:
        if isinstance(conn, PostgresConnection):
            return float(conn.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp())").fetchone()[0])
        return time.time()

    def heartbeat(self, worker_id: str) -> set[str]:
        with self.connect() as conn:
            now = self.database_now(conn)
            conn.execute(
                "INSERT INTO worker_heartbeats(id, seen_at) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET seen_at = excluded.seen_at",
                (worker_id, now),
            )
            conn.execute("DELETE FROM worker_heartbeats WHERE seen_at < ?", (now - 3600,))
            if not self.distributed:
                return set()
            return {
                row[0]
                for row in conn.execute(
                    "UPDATE jobs SET lease_expires = ? WHERE lease_token = ? "
                    "AND status = 'running' "
                    "AND lease_expires > EXTRACT(EPOCH FROM clock_timestamp()) "
                    "RETURNING id",
                    (now + LEASE_SECONDS, worker_id),
                )
            }

    def forget_worker(self, worker_id: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM worker_heartbeats WHERE id = ?", (worker_id,))

    def readiness(self, worker_timeout_s: float, queue_age_s: float) -> dict[str, bool]:
        with self.connect() as conn:
            now = self.database_now(conn)
            heartbeat = conn.execute("SELECT MAX(seen_at) FROM worker_heartbeats").fetchone()[0]
            queued = conn.execute(
                "SELECT MIN(submitted_at) FROM jobs WHERE status = 'queued'"
            ).fetchone()[0]
        return {
            "database": True,
            "worker": heartbeat is not None and now - heartbeat <= worker_timeout_s,
            "queue": queued is None or now - queued <= queue_age_s,
        }

    def queue_position(self, job: JobDetail, *, scoped: bool, owner: str | None) -> int:
        owner_filter = "AND owner IS NOT DISTINCT FROM ?" if scoped else ""
        owner_args = (owner,) if scoped else ()
        with self.connect() as conn:
            return (
                1
                + conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status = 'queued' "
                    f"AND workspace IS NOT DISTINCT FROM ? {owner_filter} "
                    "AND (submitted_at, id) < (?, ?)",
                    (job.workspace, *owner_args, job.submitted_at, job.id),
                ).fetchone()[0]
            )

    def _existing(
        self,
        conn: sqlite3.Connection,
        request: JobRequest,
        owner: str | None,
    ) -> str | None:
        if request.request_id is None:
            return None
        row = conn.execute(
            "SELECT id, request, request_digest, owner FROM jobs WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if row is None:
            return None
        if row["owner"] != owner:
            raise RelayError("request_id already belongs to a different job")
        digest = row["request_digest"]
        matches = (
            digest_matches(request, digest)
            if digest is not None
            else JobRequest.model_validate_json(row["request"]) == request
        )
        if not matches:
            raise RelayError("request_id already belongs to a different job")
        return row["id"]

    def existing(self, request: JobRequest, *, owner: str | None = None) -> str | None:
        with self.connect() as conn:
            return self._existing(conn, request, owner)

    def submit(
        self,
        request: JobRequest,
        fingerprint: str,
        commit: str | None,
        limit: int,
        *,
        settings=None,
        owner: str | None = None,
    ) -> str:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._existing(conn, request, owner)
            if existing is not None:
                return existing
            if (
                conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
                >= limit
            ):
                raise RelayError("job queue is full; wait for jobs to start or cancel queued work")
            if settings:
                from .window import check_window

                check_window(conn, settings, [request])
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
            job_id = self.insert_queued(conn, request, fingerprint, commit, owner=owner)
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
        *,
        owner: str | None = None,
    ) -> str:
        job_id = uuid4().hex
        conn.execute(
            "INSERT INTO jobs(id, request_id, request, mode, workspace, status, "
            "fingerprint, commit_sha, submitted_at, owner) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
            (
                job_id,
                request.request_id,
                request.model_dump_json(),
                request.mode,
                request.workspace,
                fingerprint,
                commit,
                Store.database_now(conn),
                owner,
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
            grant_id=request.grant_id,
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
        owner: str | None = None,
        private_owners: dict[str, str] | None = None,
    ) -> JobsPage:
        private_owners = private_owners or {}
        with self.connect() as conn:
            cursor = None
            if before is not None:
                cursor = conn.execute(
                    "SELECT submitted_at, id, workspace, owner FROM jobs WHERE id = ?", (before,)
                ).fetchone()
                if cursor is None or (
                    workspaces is not None
                    and (
                        cursor["workspace"] not in workspaces
                        or cursor["owner"] != private_owners.get(cursor["workspace"], owner)
                    )
                ):
                    raise RelayError("unknown pagination cursor")
            if workspaces is not None and not workspaces:
                return JobsPage(jobs=[])
            predicates, params = [], []
            if workspaces is not None:
                groups: dict[str | None, list[str]] = {}
                for name in sorted(workspaces):
                    groups.setdefault(private_owners.get(name, owner), []).append(name)
                scopes = []
                for identity, names in groups.items():
                    slots = ", ".join("?" for _ in names)
                    scopes.append(f"(workspace IN ({slots}) AND owner IS NOT DISTINCT FROM ?)")
                    params.extend([*names, identity])
                predicates.append("(" + " OR ".join(scopes) + ")")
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
                "SELECT id, request, fingerprint, commit_sha, submitted_at, owner, "
                "routing, started_at "
                "FROM jobs WHERE status = 'queued' "
                "ORDER BY submitted_at, id"
            ).fetchall()

    def running_load(self) -> list[tuple[str | None, str | None]]:
        with self.connect() as conn:
            return [
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT endpoint, workspace FROM jobs WHERE status = 'running'"
                )
            ]

    def reserved_resources(self, settings):
        with self.connect() as conn:
            return admission.reserved(conn, settings)

    def claim(
        self,
        job_id: str,
        endpoint: str,
        model: str,
        routing: RouteDecision | None = None,
        *,
        worker_id: str | None = None,
        endpoint_limit: int | None = None,
        pool_endpoints: tuple[str, ...] = (),
        pool_limit: int | None = None,
        workspace: str | None = None,
        workspace_limit: int | None = None,
        saturated: list[tuple[tuple[str, ...], int]] | None = None,
        min_queue_age: int = 0,
        prior_routing: str | None = None,
        settings=None,
    ) -> bool:
        with self.connect() as conn:
            cfg = settings.endpoints.get(endpoint) if settings else None
            global_limit = settings.global_max_active if settings else None
            locked = bool(
                self.distributed or saturated or global_limit or (cfg and cfg.gpu_resources)
            )
            if locked:
                conn.execute("BEGIN IMMEDIATE")
            if (
                global_limit
                and conn.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
                >= global_limit
            ):
                return False
            if cfg and cfg.replica_only:
                from . import brokers

                target = cfg.isolated_backend
                if (
                    not routing
                    or routing.gpu_placement != "isolated"
                    or brokers.read(self.directory, cfg.broker_health_urls[target.broker])
                    != "ready"
                ):
                    return False
            if cfg and cfg.gpu_resources:
                needed = admission.resources(cfg, routing.gpu_placement if routing else None)
                if not admission.reserved(conn, settings).isdisjoint(needed):
                    return False
            # Recheck the load under the claim lock. Another worker may have finished
            # after this worker took its scheduling snapshot.
            if saturated:
                for names, minimum in set(saturated):
                    placeholders = ", ".join("?" for _ in names)
                    suffix = " FOR UPDATE" if self.distributed else ""
                    active = conn.execute(
                        "SELECT id FROM jobs WHERE status = 'running' "
                        f"AND endpoint IN ({placeholders}) ORDER BY id" + suffix,
                        names,
                    ).fetchall()
                    if len(active) < minimum:
                        return False
            if locked:
                if self.distributed and worker_id is None:
                    raise RelayError("a distributed claim requires a worker identity")
                limits = [
                    ("endpoint = ?", (endpoint,), endpoint_limit),
                    ("workspace = ?", (workspace,), workspace_limit),
                ]
                if pool_endpoints:
                    placeholders = ", ".join("?" for _ in pool_endpoints)
                    limits.append((f"endpoint IN ({placeholders})", pool_endpoints, pool_limit))
                for predicate, args, limit in limits:
                    if (
                        limit is not None
                        and conn.execute(
                            f"SELECT COUNT(*) FROM jobs WHERE status = 'running' AND {predicate}",
                            args,
                        ).fetchone()[0]
                        >= limit
                    ):
                        return False
            now = self.database_now(conn)
            if routing and routing.retry:
                routing.retry_started_at = now
            change = conn.execute(
                "UPDATE jobs SET status = 'running', endpoint = ?, model = ?, "
                "started_at = COALESCE(started_at, ?), "
                "routing = ?, lease_token = ?, lease_expires = ? "
                "WHERE id = ? AND status = 'queued' AND (? = 0 OR submitted_at <= ?) "
                "AND routing IS NOT DISTINCT FROM ?",
                (
                    endpoint,
                    model,
                    now,
                    routing.model_dump_json() if routing else None,
                    worker_id if self.distributed else None,
                    now + LEASE_SECONDS if self.distributed else None,
                    job_id,
                    min_queue_age,
                    now - min_queue_age,
                    prior_routing,
                ),
            )
            if locked:
                conn.commit()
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

    def recover_running(self, worker_id: str | None = None) -> None:
        with self.connect() as conn:
            now = self.database_now(conn)
            condition, args = "", ()
            if self.distributed:
                if worker_id is None:
                    condition, args = " AND lease_expires <= ?", (now,)
                else:
                    condition, args = " AND lease_token = ?", (worker_id,)
            conn.execute(
                "UPDATE jobs SET status = CASE WHEN cancel_requested <> 0 THEN 'cancelled' "
                "ELSE 'interrupted' END, finished_at = ?, "
                "error = CASE WHEN cancel_requested <> 0 THEN NULL "
                "ELSE 'worker stopped before finishing' END, "
                "failure_kind = CASE WHEN cancel_requested <> 0 THEN NULL ELSE 'worker' END, "
                "lease_token = NULL, lease_expires = NULL WHERE status = 'running'" + condition,
                (now, *args),
            )

    def reject(self, job_id: str, message: str, *, kind: FailureKind = "policy") -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, finished_at = ?, "
                "failure_kind = ? "
                "WHERE id = ? AND status = 'queued'",
                (message, time.time(), kind, job_id),
            )

    def retry(self, job_id: str, worker_id: str, routing: RouteDecision, usage: Usage) -> bool:
        # Keep the original deadline, owner, request digest and immutable snapshot.
        with self.connect() as conn:
            guard = (
                " AND lease_token=? AND lease_expires > EXTRACT(EPOCH FROM clock_timestamp())"
                if self.distributed
                else ""
            )
            routing.retry.failed_at = self.database_now(conn)
            routing.latency_ms = []
            changed = conn.execute(
                "UPDATE jobs SET status='queued',routing=?,usage=?,lease_token=NULL,"
                "lease_expires=NULL "
                "WHERE id=? AND status='running' AND cancel_requested=0 "
                "AND json_extract(routing, '$.retry.endpoint') IS NULL" + guard,
                (
                    routing.model_dump_json(),
                    usage.model_dump_json(),
                    job_id,
                    *((worker_id,) if self.distributed else ()),
                ),
            )
            return changed.rowcount == 1

    def finish(
        self,
        job_id: str,
        status: Status,
        usage: Usage,
        *,
        routing: RouteDecision | None = None,
        result: str | None = None,
        error: str | None = None,
        patch: str | None = None,
        paths: list[str] | None = None,
        checks: list[CheckResult] | None = None,
        protected_checks: list[ProtectedCheckResult] | None = None,
        failure_kind: FailureKind | None = None,
        merge_conflicts: list[str] | None = None,
        worker_id: str | None = None,
    ) -> None:
        with self.connect() as conn:
            now = self.database_now(conn)
            condition = (
                " AND lease_token = ? AND lease_expires > EXTRACT(EPOCH FROM clock_timestamp())"
                if self.distributed
                else ""
            )
            lease = (worker_id,) if self.distributed else ()
            conn.execute(
                """
                UPDATE jobs SET finished_at = ?, usage = ?, routing=COALESCE(?,routing),
                    status = CASE WHEN cancel_requested <> 0 THEN 'cancelled' ELSE ? END,
                    result = CASE WHEN cancel_requested <> 0 THEN NULL ELSE ? END,
                    error = CASE WHEN cancel_requested <> 0 THEN NULL ELSE ? END,
                    patch = CASE WHEN cancel_requested <> 0 THEN NULL ELSE ? END,
                    changed_paths = CASE WHEN cancel_requested <> 0 THEN '[]' ELSE ? END,
                    checks = CASE WHEN cancel_requested <> 0 THEN '[]' ELSE ? END,
                    protected_checks = CASE WHEN cancel_requested <> 0 THEN '[]' ELSE ? END,
                    failure_kind = CASE WHEN cancel_requested <> 0 THEN NULL ELSE ? END,
                    merge_conflicts = CASE WHEN cancel_requested <> 0 THEN '[]' ELSE ? END,
                    lease_token = NULL, lease_expires = NULL
                WHERE id = ? AND status = 'running'
                """
                + condition,
                (
                    now,
                    usage.model_dump_json(),
                    routing.model_dump_json() if routing else None,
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
                    *lease,
                ),
            )
