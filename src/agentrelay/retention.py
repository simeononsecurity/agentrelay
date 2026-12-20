import json
import time
from typing import TYPE_CHECKING

from .batches import BatchRequest
from .domain import Assignment, JobRequest
from .store import payload_digest

if TYPE_CHECKING:
    from .config import Settings
    from .store import Store

EXPIRED = "[expired]"
MAX_SWEEP = 50


def expire_payloads(store: "Store", settings: "Settings", now: float | None = None) -> int:
    cutoff = time.time() if now is None else now
    total = 0
    for name, workspace in settings.workspaces.items():
        if workspace.retention_days is None:
            continue
        with store.connect() as conn:
            if not store.distributed:
                conn.execute("PRAGMA secure_delete = ON")
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT j.id, j.request, j.checks, j.protected_checks
                FROM jobs AS j
                WHERE j.workspace = ? AND j.finished_at < ? AND j.artifact_expired = 0
                  AND j.status IN ('succeeded','failed','cancelled','interrupted')
                  AND NOT EXISTS (
                      SELECT 1 FROM combine_sources AS refs
                      JOIN jobs AS action ON action.id = refs.job_id
                      WHERE refs.source_id = j.id AND action.status IN ('queued','running')
                  )
                ORDER BY j.finished_at LIMIT ?
                """,
                (name, cutoff - workspace.retention_days * 86_400, MAX_SWEEP),
            ).fetchall()
            for row in rows:
                request = JobRequest.model_validate_json(row["request"])
                metadata = (
                    Assignment(profile=request.assignment.profile) if request.assignment else None
                )
                checks = json.loads(row["checks"])
                protected = json.loads(row["protected_checks"])
                for check in checks:
                    check["output"] = ""
                for check in protected:
                    check["base"]["output"] = ""
                    check["candidate"]["output"] = ""
                conn.execute(
                    """
                    UPDATE jobs SET request = ?, request_digest = ?, result = NULL, patch = NULL,
                      checks = ?, protected_checks = ?, artifact_expired = 1
                    WHERE id = ?
                    """,
                    (
                        request.model_copy(
                            update={"task": EXPIRED, "assignment": metadata}
                        ).model_dump_json(
                            exclude={"purpose"}
                            if "purpose" not in request.model_fields_set
                            else set()
                        ),
                        payload_digest(request.model_dump_json()),
                        json.dumps(checks),
                        json.dumps(protected),
                        row["id"],
                    ),
                )
                for batch in conn.execute(
                    """SELECT batches.id, batches.request FROM batches JOIN batch_jobs
                       ON batches.id = batch_jobs.batch_id WHERE batch_jobs.job_id = ?
                       AND batches.request_digest IS NULL""",
                    (row["id"],),
                ):
                    request_batch = BatchRequest.model_validate_json(batch["request"])
                    scrubbed = [
                        item.model_copy(update={"task": EXPIRED}) for item in request_batch.items
                    ]
                    conn.execute(
                        "UPDATE batches SET request = ?, request_digest = ? WHERE id = ?",
                        (
                            request_batch.model_copy(update={"items": scrubbed}).model_dump_json(),
                            payload_digest(request_batch.model_dump_json()),
                            batch["id"],
                        ),
                    )
            conn.commit()
            if rows:
                if not store.distributed:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            total += len(rows)
    return total
