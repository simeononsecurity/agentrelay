"""Matched test ratings from the operator CLI and read-only dashboard aggregates."""

import json
from collections import Counter

from .domain import JobRequest, RelayError, RouteDecision, SkillRating
from .insights import SCOPE


def score_pair(store, baseline, candidate, before, after):
    """Rate two completed, unexpired runs of the same test with different instructions."""
    rating = SkillRating(baseline=before, candidate=after)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        def load(job_id):
            row = conn.execute(
                """SELECT request, routing, owner, fingerprint, commit_sha, endpoint, model
                FROM jobs WHERE id=? AND status='succeeded' AND artifact_expired=0
                AND routing IS NOT NULL AND result IS NOT NULL""",
                (job_id,),
            ).fetchone()
            if not row:
                raise RelayError("use completed unexpired test jobs")
            request = JobRequest.model_validate_json(row["request"])
            route = RouteDecision.model_validate_json(row["routing"])
            a = request.assignment
            if (
                request.purpose != "test"
                or request.evaluation
                or not a
                or a.parent_job_id
                or a.public_query
                or a.mcp
                or route.retry
                or route.skill_control
                or route.skill_rating
            ):
                raise RelayError("use unscored standalone tests without live lookups or retries")
            inputs = request.model_dump(
                exclude={
                    "request_id": True,
                    "assignment": {"skills", "skill_versions", "skill_variant"},
                }
            )
            return route, (
                inputs,
                row["owner"],
                row["fingerprint"],
                row["commit_sha"],
                row["endpoint"],
                row["model"],
            )

        control, left = load(baseline)
        skilled, right = load(candidate)
        if left != right or control.skill_versions or not skilled.skill_versions:
            raise RelayError("provide a matched baseline and skilled test on the same route")
        control.skill_control = True
        skilled.skill_rating = rating
        for key, route in ((baseline, control), (candidate, skilled)):
            updated = conn.execute(
                "UPDATE jobs SET routing=? WHERE id=? AND artifact_expired=0",
                (route.model_dump_json(), key),
            )
            if updated.rowcount != 1:
                raise RelayError("test expired before scoring")
        conn.commit()


QUERY = (
    SCOPE
    + """
SELECT workspace,profile,purpose,endpoint,model,mode,
       json_extract(routing, '$.skill_versions'),json_extract(routing, '$.skill_variant'),
       COUNT(*), SUM(CASE WHEN status='succeeded' THEN 1 ELSE 0 END),
       SUM(COALESCE(CAST(json_extract(routing, '$.skill_input_tokens_estimate')
                       AS BIGINT),0)),
       COUNT(json_extract(routing, '$.skill_rating.candidate')),
       AVG(CAST(json_extract(routing, '$.skill_rating.baseline') AS INTEGER)),
       AVG(CAST(json_extract(routing, '$.skill_rating.candidate') AS INTEGER))
FROM selected WHERE status IN ('succeeded','failed') AND routing IS NOT NULL
GROUP BY 1,2,3,4,5,6,7,8
ORDER BY 9 DESC,1,2,3,4,5,6,7,8
"""
)


def summary(conn, args, spaces):
    counts = Counter()
    groups = []
    for row in conn.execute(QUERY, args):
        w, p, purpose, e, m, mode, raw, variant, jobs, ok, extra, pairs, baseline, candidate = row
        if w not in spaces:
            continue
        counts["routed"] += jobs
        if not raw:
            continue
        versions = json.loads(raw)
        if not versions:
            continue
        counts.update(skilled=jobs, successful=ok, tokens=int(extra), pairs=pairs)
        if len(groups) < 100:
            groups.append(
                dict(
                    workspace=w,
                    profile=p,
                    purpose=purpose,
                    endpoint=e,
                    model=m,
                    mode=mode,
                    versions=versions,
                    variant=variant,
                    jobs=jobs,
                    succeeded=ok,
                    average_tokens=round(extra / jobs, 1),
                    pairs=pairs,
                    baseline_score=round(float(baseline), 1) if pairs else None,
                    skill_score=round(float(candidate), 1) if pairs else None,
                )
            )
    return dict(counts=counts, groups=groups)
