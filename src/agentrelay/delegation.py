"""Report decisions without collecting prompts, project names or free-form skip notes."""

from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .domain import RelayError
from .store import Store

SkipReason = Literal[
    "workspace_mismatch",
    "privacy_restriction",
    "no_suitable_model",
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
    client_endpoint_probes: int = 0
    client_workspace_lookups: int = 0
    client_model_lookups: int = 0


def record_skip(
    store: Store, identity: str, workspace: str, reason: SkipReason, request_id: str
) -> SkipReceipt:
    # Never retain the caller's raw idempotency key.
    target = sha256(f"{identity}\0{workspace}\0{request_id}".encode()).hexdigest()
    action = "skip." + reason
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT action FROM remote_audit WHERE client_id=? AND workspace=? "
            "AND target=? AND substr(action,1,5)='skip.'",
            (identity, workspace, target),
        ).fetchone()
        if row:
            if row[0] != action:
                raise RelayError("request_id already used for a different skip reason")
            return SkipReceipt(reason=reason, recorded=False)
        conn.execute(
            "INSERT INTO remote_audit(occurred_at,client_id,action,workspace,target,outcome) "
            "VALUES (?,?,?,?,?,'succeeded')",
            (store.database_now(conn), identity, action, workspace, target),
        )
        conn.commit()
    return SkipReceipt(reason=reason, recorded=True)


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
        scope = " AND client_id=?" if identity else ""
        records = conn.execute(
            "SELECT action,COUNT(*) FROM remote_audit WHERE occurred_at BETWEEN ? AND ? "
            "AND ((workspace=? AND substr(action,1,5)='skip.' AND outcome='succeeded') "
            "OR (outcome='allowed' AND action IN "
            "('list_allowed_workspaces','list_inference_models','check_inference_endpoint')))"
            + scope
            + " GROUP BY action",
            (start, end, workspace, *([identity] if identity else [])),
        ).fetchall()
        for action, count in records:
            if action.startswith("skip."):
                result.skipped_by_reason[action[5:]] = count
            elif action == "list_allowed_workspaces":
                result.client_workspace_lookups = count
            elif action == "list_inference_models":
                result.client_model_lookups = count
            elif action == "check_inference_endpoint":
                result.client_endpoint_probes = count
    return result
