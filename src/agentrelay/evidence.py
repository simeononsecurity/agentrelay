import hashlib
import time
from typing import TYPE_CHECKING

from pydantic import BaseModel

from .batches import BatchItem, BatchReport, BatchRequest, BatchService
from .domain import EvidenceSample, JobRequest, RelayError
from .workspace import current_commit, ensure_root, git

if TYPE_CHECKING:
    from .config import Evaluation, Workspace
    from .service import Relay, Route

EVIDENCE_DAYS = 30


class EvaluationReport(BaseModel):
    workspace: str
    evaluation: str
    commit: str
    min_samples: int
    routes: list[EvidenceSample]


def case_key(relay: "Relay", workspace: str, evaluation: str, commit: str) -> str:
    fields = (relay.fingerprint, workspace, evaluation, commit)
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()


def case(relay: "Relay", workspace: str, name: str):
    config = relay.settings.workspaces.get(workspace)
    if config is None or name not in config.evaluations:
        raise RelayError("unknown workspace evaluation")
    return config, config.evaluations[name]


async def evaluation_commit(config: "Workspace", evaluation: "Evaluation") -> str:
    if evaluation.commit is None:
        return await current_commit(config)
    await ensure_root(config)
    resolved = await git(
        config.path,
        "rev-parse",
        "--verify",
        evaluation.commit + "^{commit}",
        limit=128,
    )
    if resolved.decode("ascii").strip() != evaluation.commit:
        raise RelayError("evaluation commit must name an exact Git commit")
    return evaluation.commit


def samples(
    relay: "Relay",
    workspace: str,
    key: str,
    *,
    image_id: str | None = None,
) -> dict[tuple[str, str], EvidenceSample]:
    cutoff = time.time() - EVIDENCE_DAYS * 86_400
    with relay.store.connect() as conn:
        rows = conn.execute(
            """
            WITH comparable AS (
                SELECT jobs.endpoint, jobs.model, jobs.status, batch_jobs.batch_id
                FROM jobs JOIN batch_jobs ON jobs.id = batch_jobs.job_id
                WHERE jobs.workspace = ? AND json_extract(jobs.request, '$.evidence_key') = ?
                  AND jobs.finished_at >= ? AND jobs.endpoint IS NOT NULL AND jobs.model IS NOT NULL
                  AND json_array_length(jobs.protected_checks) > 0
                  AND jobs.status IN ('succeeded','failed')
                  AND NOT EXISTS (
                      SELECT 1 FROM json_each(jobs.protected_checks)
                      WHERE json_extract(value, '$.comparison') = 'inconclusive'
                         OR (CAST(? AS TEXT) IS NOT NULL
                             AND json_extract(value, '$.image_id') IS DISTINCT FROM ?)
                  )
            ), paired_rounds AS (
                SELECT batch_id FROM comparable GROUP BY batch_id HAVING COUNT(*) = (
                    SELECT COUNT(*) FROM batch_jobs WHERE batch_jobs.batch_id = comparable.batch_id
                )
            )
            SELECT endpoint, model, COUNT(*) AS samples,
                   COUNT(*) FILTER (WHERE status = 'succeeded') AS passed
            FROM comparable WHERE batch_id IN (SELECT batch_id FROM paired_rounds)
            GROUP BY endpoint, model
            """,
            (workspace, key, cutoff, image_id, image_id),
        ).fetchall()
    return {
        (row["endpoint"], row["model"]): EvidenceSample.model_validate(dict(row)) for row in rows
    }


def eligible_routes(relay: "Relay", workspace: str, task: str) -> list["Route"]:
    routes = relay.routes(
        JobRequest(task=task, workspace=workspace, mode="propose", runner="opencode"),
    )
    return routes


async def submit_evaluation(relay: "Relay", workspace: str, name: str) -> BatchReport:
    config, evaluation = case(relay, workspace, name)
    routes = eligible_routes(relay, workspace, evaluation.task)
    if not 2 <= len(routes) <= 12:
        raise RelayError("evaluation needs 2 to 12 eligible inference routes")
    commit = await evaluation_commit(config, evaluation)
    key = case_key(relay, workspace, name, commit)
    items = [
        BatchItem(
            task=evaluation.task, endpoint=route.endpoint, model=route.model, runner="opencode"
        )
        for route in routes
    ]
    command = BatchRequest(workspace=workspace, items=items)
    jobs = [
        JobRequest(
            task=evaluation.task,
            workspace=workspace,
            mode="propose",
            runner="opencode",
            endpoint=route.endpoint,
            model=route.model,
            evaluation=name,
            evidence_key=key,
        )
        for route in routes
    ]
    service = BatchService(relay)
    return service.status(service.insert(command, jobs, commit))


async def evaluation_report(relay: "Relay", workspace: str, name: str) -> EvaluationReport:
    config, evaluation = case(relay, workspace, name)
    commit = await evaluation_commit(config, evaluation)
    key = case_key(relay, workspace, name, commit)
    policy = config.evidence_routing
    target = relay.settings.sandbox.image if policy and relay.settings.sandbox else None
    measured = samples(relay, workspace, key, image_id=target)
    return EvaluationReport(
        workspace=workspace,
        evaluation=name,
        commit=commit,
        min_samples=policy.min_samples if policy else 3,
        routes=[
            measured.get((route.endpoint, route.model))
            or EvidenceSample(endpoint=route.endpoint, model=route.model, samples=0, passed=0)
            for route in eligible_routes(relay, workspace, evaluation.task)[:100]
        ],
    )
