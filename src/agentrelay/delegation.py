"""Report decisions without collecting prompts, project names or free-form skip notes."""

from hashlib import sha256
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, Field

from .domain import Orchestrator, RelayError
from .store import Store

SkipReason = Literal[
    "workspace_mismatch",
    "privacy_restriction",
    "no_suitable_model",
    "pin_unavailable",
    "capacity_busy",
    "capability_missing",
    "connectivity_failure",
    "no_independent_task",
    "requires_direct_access",
    "user_requested_solo",
    "budget_limit",
    "service_unavailable",
]
ReportDays = Annotated[int, Field(ge=1, le=365)]


class SkipReceipt(BaseModel):
    reason: SkipReason
    recorded: bool


class DelegationReport(BaseModel):
    workspace: str
    window_start: float
    window_end: float
    work_jobs: int = 0
    work_succeeded: int = 0
    work_by_mode: dict[str, int] = Field(default_factory=dict)
    work_by_profile: dict[str, int] = Field(default_factory=dict)
    tests_by_profile: dict[str, int] = Field(default_factory=dict)
    test_jobs: int = 0
    unclassified_jobs: int = 0
    skipped_by_reason: dict[str, int] = Field(default_factory=dict)
    skipped_by_orchestrator: dict[str, int] = Field(default_factory=dict)
    skip_breakdown: dict[str, dict[str, int]] = Field(default_factory=dict)
    client_endpoint_probes: int = 0
    client_workspace_lookups: int = 0
    client_model_lookups: int = 0


def record_skip(
    store: Store,
    identity: str,
    workspace: str,
    reason: SkipReason,
    request_id: str,
    *,
    assignment_id: str | None = None,
    orchestrator: Orchestrator | None = None,
) -> SkipReceipt:
    # Preserve the legacy digest. A resumed assignment can have a new transport ID.
    def digest(key: str) -> str:
        return sha256(f"{identity}\0{workspace}\0{key}".encode()).hexdigest()

    target = digest(request_id)
    assignment = digest(assignment_id or request_id)
    action = "skip." + reason
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT action, target, skip_assignment, orchestrator FROM remote_audit
            WHERE client_id=? AND workspace=? AND substr(action,1,5)='skip.'
            AND (target=? OR skip_assignment=? OR (skip_assignment IS NULL AND target=?))
            """,
            (identity, workspace, target, assignment, assignment),
        ).fetchall()
        if rows:
            previous, original, saved, caller = rows[0]
            if len(rows) != 1 or (assignment_id and assignment != (saved or original)):
                raise RelayError("request_id already used for a different assignment")
            if previous != action or (caller and orchestrator and caller != orchestrator):
                raise RelayError("skip already recorded with a different reason or orchestrator")
            return SkipReceipt(reason=reason, recorded=False)
        conn.execute(
            "INSERT INTO remote_audit(occurred_at,client_id,action,workspace,target,outcome,"
            "skip_assignment,orchestrator) VALUES (?,?,?,?,?,'succeeded',?,?)",
            (
                store.database_now(conn),
                identity,
                action,
                workspace,
                target,
                assignment,
                orchestrator,
            ),
        )
        conn.commit()
    return SkipReceipt(reason=reason, recorded=True)


def skip_counts(conn, workspace, start, end, *, identity=None):
    """Use only allowlisted labels. Old clients did not report an orchestrator."""
    scope = " AND client_id=?" if identity else ""
    rows = conn.execute(
        """
        SELECT action,orchestrator,COUNT(*) FROM remote_audit
        WHERE workspace=? AND occurred_at BETWEEN ? AND ?
          AND substr(action,1,5)='skip.' AND outcome='succeeded'
        """
        + scope
        + " GROUP BY action,orchestrator",
        (workspace, start, end, *([identity] if identity else [])),
    )
    for action, caller, count in rows:
        reason = action[5:]
        yield (
            reason if reason in get_args(SkipReason) else "unknown",
            caller if caller in get_args(Orchestrator) else "unclassified",
            count,
        )


def delegation_report(
    store: Store,
    workspace: str,
    days: int,
    *,
    identity: str | None = None,
    owner: str | None = None,
) -> DelegationReport:
    if not 1 <= days <= 365:
        raise RelayError("days must be between 1 and 365")
    with store.connect() as conn:
        end = store.database_now(conn)
        start = end - days * 86400
        result = DelegationReport(workspace=workspace, window_start=start, window_end=end)
        owner_sql = " AND owner IS NOT DISTINCT FROM ?" if identity else ""
        rows = conn.execute(
            "SELECT mode,status,json_extract(request, '$.purpose') AS purpose,"
            "json_extract(request, '$.evaluation') IS NOT NULL AS evaluation,"
            "json_extract(request, '$.assignment.profile'),COUNT(*) "
            "FROM jobs WHERE workspace=? AND submitted_at BETWEEN ? AND ? "
            "AND mode <> 'combine'" + owner_sql + " GROUP BY 1,2,3,4,5",
            (workspace, start, end, *([owner] if identity else [])),
        ).fetchall()
        for mode, status, purpose, evaluation, profile, count in rows:
            if evaluation or purpose == "test":
                result.test_jobs += count
                if profile:
                    result.tests_by_profile[profile] = (
                        result.tests_by_profile.get(profile, 0) + count
                    )
            elif purpose == "work":
                result.work_jobs += count
                if profile:
                    result.work_by_profile[profile] = result.work_by_profile.get(profile, 0) + count
                result.work_succeeded += count if status == "succeeded" else 0
                result.work_by_mode[mode] = result.work_by_mode.get(mode, 0) + count
            else:
                result.unclassified_jobs += count
        for reason, caller, count in skip_counts(conn, workspace, start, end, identity=identity):
            by_reason = result.skipped_by_reason
            by_caller = result.skipped_by_orchestrator
            row = result.skip_breakdown.setdefault(reason, {})
            by_reason[reason] = by_reason.get(reason, 0) + count
            by_caller[caller] = by_caller.get(caller, 0) + count
            row[caller] = row.get(caller, 0) + count
        scope = " AND client_id=?" if identity else ""
        records = conn.execute(
            "SELECT action,COUNT(*) FROM remote_audit WHERE occurred_at BETWEEN ? AND ? "
            "AND outcome='allowed' AND action IN "
            "('list_allowed_workspaces','list_inference_models','check_inference_endpoint')"
            + scope
            + " GROUP BY action",
            (start, end, *([identity] if identity else [])),
        ).fetchall()
        for action, count in records:
            if action == "list_allowed_workspaces":
                result.client_workspace_lookups = count
            elif action == "list_inference_models":
                result.client_model_lookups = count
            elif action == "check_inference_endpoint":
                result.client_endpoint_probes = count
    return result
