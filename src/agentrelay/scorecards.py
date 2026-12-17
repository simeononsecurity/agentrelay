import base64
import time
from typing import Annotated

from pydantic import BaseModel, Field

from .config import ModelId, Name, StrictModel
from .domain import RelayError
from .store import Store

ScorecardDays = Annotated[int, Field(ge=1, le=365)]
ScorecardLimit = Annotated[int, Field(ge=1, le=100)]
ScorecardPageToken = Annotated[str, Field(min_length=1, max_length=3500)]


class CheckScore(BaseModel):
    checked_jobs: int
    passed_jobs: int
    failed_jobs: int
    inconclusive_jobs: int
    conclusive_jobs: int
    pass_rate: float | None = Field(description="Passed jobs divided by conclusive checked jobs.")


class ProtectedCheckScore(CheckScore):
    regression_jobs: int = Field(description="Jobs with at least one protected check regression.")


class RouteScore(BaseModel):
    endpoint: Name
    model: ModelId
    started_jobs: int
    running_jobs: int
    succeeded_jobs: int
    failed_jobs: int
    cancelled_jobs: int
    interrupted_jobs: int
    provider_failures: int
    average_queue_s: float
    average_run_s: float | None
    run_time_samples: int
    input_tokens: int | None
    input_token_samples: int
    output_tokens: int | None
    output_token_samples: int
    repository_checks: CheckScore
    protected_checks: ProtectedCheckScore


class ScorecardScope(StrictModel):
    days: ScorecardDays = 30
    endpoint: Name | None = None
    model: ModelId | None = None
    workspace: Name | None = None


class ScorecardReport(ScorecardScope):
    window_start: float
    window_end: float
    routes: list[RouteScore]
    next_before: str | None = None


class PageCursor(StrictModel):
    scope: ScorecardScope
    window_end: float = Field(ge=0, allow_inf_nan=False)
    endpoint: Name
    model: ModelId

    def encode(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str, scope: ScorecardScope) -> "PageCursor":
        if not 1 <= len(token) <= 3500:
            raise RelayError("invalid scorecard page cursor")
        try:
            padded = token + "=" * (-len(token) % 4)
            decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
            cursor = cls.model_validate_json(decoded)
        except ValueError:
            raise RelayError("invalid scorecard page cursor") from None
        if cursor.scope != scope:
            raise RelayError("scorecard page cursor does not match the requested filters")
        return cursor


ROUTE_DATA = """
WITH samples AS (
    SELECT endpoint, model, status, failure_kind, started_at, submitted_at, finished_at,
           CAST(json_extract(usage, '$.input_tokens') AS BIGINT) AS input_tokens,
           CAST(json_extract(usage, '$.output_tokens') AS BIGINT) AS output_tokens,
           CASE WHEN json_array_length(checks) = 0 THEN NULL
                WHEN EXISTS (
                    SELECT 1 FROM json_each(checks)
                    WHERE coalesce(json_extract(value, '$.outcome'), '') NOT IN ('passed', 'failed')
                ) THEN 'inconclusive'
                WHEN EXISTS (
                    SELECT 1 FROM json_each(checks)
                    WHERE json_extract(value, '$.outcome') = 'failed'
                ) THEN 'failed'
                ELSE 'passed'
           END AS repository_outcome,
           CASE WHEN json_array_length(protected_checks) = 0 THEN NULL
                WHEN EXISTS (
                    SELECT 1 FROM json_each(protected_checks)
                    WHERE coalesce(json_extract(value, '$.candidate.outcome'), '')
                          NOT IN ('passed', 'failed')
                ) THEN 'inconclusive'
                WHEN EXISTS (
                    SELECT 1 FROM json_each(protected_checks)
                    WHERE json_extract(value, '$.candidate.outcome') = 'failed'
                ) THEN 'failed'
                ELSE 'passed'
           END AS protected_outcome,
           EXISTS (
               SELECT 1 FROM json_each(protected_checks)
               WHERE json_extract(value, '$.comparison') = 'regression'
           ) AS has_regression
    FROM jobs
    WHERE {predicates}
)
SELECT endpoint, model,
       count(*) AS started_jobs,
       count(*) FILTER (WHERE status = 'running') AS running_jobs,
       count(*) FILTER (WHERE status = 'succeeded') AS succeeded_jobs,
       count(*) FILTER (WHERE status = 'failed') AS failed_jobs,
       count(*) FILTER (WHERE status = 'cancelled') AS cancelled_jobs,
       count(*) FILTER (WHERE status = 'interrupted') AS interrupted_jobs,
       count(*) FILTER (WHERE status = 'failed' AND failure_kind = 'provider') AS provider_failures,
       avg(CASE WHEN started_at < submitted_at THEN 0 ELSE started_at - submitted_at END)
           AS average_queue_s,
       avg(CASE WHEN finished_at < started_at THEN 0 ELSE finished_at - started_at END)
           AS average_run_s,
       count(finished_at) AS run_time_samples,
       sum(input_tokens) AS input_tokens,
       count(input_tokens) AS input_token_samples,
       sum(output_tokens) AS output_tokens,
       count(output_tokens) AS output_token_samples,
       count(repository_outcome) AS repository_checked,
       count(*) FILTER (WHERE repository_outcome = 'passed') AS repository_passed,
       count(*) FILTER (WHERE repository_outcome = 'failed') AS repository_failed,
       count(protected_outcome) AS protected_checked,
       count(*) FILTER (WHERE protected_outcome = 'passed') AS protected_passed,
       count(*) FILTER (WHERE protected_outcome = 'failed') AS protected_failed,
       count(*) FILTER (WHERE has_regression) AS regression_jobs
FROM samples
GROUP BY endpoint, model
ORDER BY endpoint, model
LIMIT ?
"""


def check_score(checked: int, passed: int, failed: int) -> CheckScore:
    conclusive = passed + failed
    return CheckScore(
        checked_jobs=checked,
        passed_jobs=passed,
        failed_jobs=failed,
        inconclusive_jobs=checked - conclusive,
        conclusive_jobs=conclusive,
        pass_rate=passed / conclusive if conclusive else None,
    )


def scorecards(
    store: Store,
    *,
    days: ScorecardDays = 30,
    endpoint: Name | None = None,
    model: ModelId | None = None,
    workspace: Name | None = None,
    limit: ScorecardLimit = 50,
    before: ScorecardPageToken | None = None,
    restrict_owner: bool = False,
    owner: str | None = None,
) -> ScorecardReport:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise RelayError("scorecard limit must be between 1 and 100")
    scope = ScorecardScope(days=days, endpoint=endpoint, model=model, workspace=workspace)
    cursor = PageCursor.decode(before, scope) if before is not None else None
    end = cursor.window_end if cursor is not None else time.time()
    start = end - days * 86_400
    predicates = ["started_at BETWEEN ? AND ?", "endpoint IS NOT NULL", "model IS NOT NULL"]
    params: list[str | float | None] = [start, end]
    for name in ("endpoint", "model", "workspace"):
        if (value := getattr(scope, name)) is not None:
            predicates.append(f"{name} = ?")
            params.append(value)
    if cursor is not None:
        predicates.append("(endpoint, model) > (?, ?)")
        params.extend((cursor.endpoint, cursor.model))
    if restrict_owner:
        predicates.append("owner IS NOT DISTINCT FROM ?")
        params.append(owner)
    sql = ROUTE_DATA.format(predicates=" AND ".join(predicates))
    with store.connect() as conn:
        rows = conn.execute(sql, (*params, limit + 1)).fetchall()
    routes = []
    for row in rows[:limit]:
        values = dict(row)
        repository = check_score(
            values.pop("repository_checked"),
            values.pop("repository_passed"),
            values.pop("repository_failed"),
        )
        protected = check_score(
            values.pop("protected_checked"),
            values.pop("protected_passed"),
            values.pop("protected_failed"),
        )
        regressions = values.pop("regression_jobs")
        routes.append(
            RouteScore(
                **values,
                repository_checks=repository,
                protected_checks=ProtectedCheckScore(
                    **protected.model_dump(),
                    regression_jobs=regressions,
                ),
            )
        )
    next_before = None
    if len(rows) > limit:
        last = routes[-1]
        next_before = PageCursor(
            scope=scope,
            window_end=end,
            endpoint=last.endpoint,
            model=last.model,
        ).encode()
    return ScorecardReport(
        **scope.model_dump(),
        window_start=start,
        window_end=end,
        routes=routes,
        next_before=next_before,
    )
