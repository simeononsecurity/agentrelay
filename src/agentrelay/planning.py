"""Owner-scoped operating history. Job success is not a judgment of answer quality."""

import math
from collections import Counter
from dataclasses import dataclass

from pydantic import BaseModel

from . import admission, brokers, embeddings, profiles, reliability, skills
from .admission import gpu_admission
from .domain import (
    Assignment,
    EvidenceSample,
    JobRequest,
    SkillDigest,
    SkillVariant,
    TaskClass,
    ToolRequest,
)
from .routing import route_health, select_route
from .service import Relay
from .tool_access import pause_until


def task_class(settings, request: JobRequest) -> TaskClass:
    if request.assignment:
        if request.assignment.mcp:
            return "tools"
        role = settings.profiles[request.assignment.profile].role
        if role in embeddings.ROLES:
            return "embeddings"
        if role == "vision":
            return "vision"
        if role == "researcher":
            return "research"
    return "reasoning" if request.mode == "complete" else "coding"


@dataclass(frozen=True)
class Performance:
    evidence: EvidenceSample
    runtime: float | None
    throughput: float | None = None
    profile: str | None = None


def performance(store, workspace, owner, category, profile=None, *, first_only=False):
    # Only route decisions with a recorded category are comparable, even after expiry.
    with store.connect() as conn:
        now = store.database_now(conn)
        rows = conn.execute(
            """
            WITH scoped AS (
                SELECT id,endpoint,model,status,started_at,finished_at,
                       routing,failure_kind,usage
                FROM jobs WHERE workspace=? AND owner IS NOT DISTINCT FROM ?
                  AND finished_at BETWEEN ? AND ? AND started_at IS NOT NULL
                  AND json_extract(request, '$.purpose')='work'
                  AND json_extract(request, '$.evaluation') IS NULL
                  AND json_extract(routing, '$.task_class')=?
                  AND (?='' OR json_extract(request, '$.assignment.profile')=?)
                  AND (NOT ? OR CAST(json_extract(usage, '$.requests') AS INTEGER)>0)
                  AND status IN ('succeeded','failed')
                  AND endpoint IS NOT NULL AND model IS NOT NULL
            ), attempts AS (
                SELECT id,endpoint,model,status,
                       COALESCE(CAST(json_extract(routing, '$.retry_started_at') AS REAL),
                                started_at) AS started_at,
                       finished_at,usage
                FROM scoped s WHERE (json_extract(routing, '$.retry.endpoint') IS NULL
                    OR (NOT ? AND json_extract(routing, '$.retry_started_at') IS NOT NULL))
                    AND (status='succeeded' OR (status='failed' AND
                    failure_kind IN ('verification','provider','timeout','model')))
                    AND NOT (json_extract(s.routing, '$.task_class')='tools'
                      AND EXISTS (SELECT 1 FROM remote_audit a WHERE a.target=s.id
                          AND a.client_id='worker' AND a.issue='empty')
                      AND NOT EXISTS (SELECT 1 FROM remote_audit a WHERE a.target=s.id
                          AND a.client_id='worker' AND substr(a.action,1,4)='mcp.'
                          AND a.outcome='succeeded'))
                UNION ALL
                SELECT id,json_extract(routing, '$.retry.endpoint'),
                       json_extract(routing, '$.retry.model'),
                       'failed',started_at,
                       CAST(json_extract(routing, '$.retry.failed_at') AS REAL),usage
                FROM scoped WHERE json_extract(routing, '$.retry.endpoint') IS NOT NULL
            )
            SELECT endpoint,model,COUNT(*),
                SUM(CASE WHEN status='succeeded' AND
                  (? <> 'tools' OR EXISTS (
                    SELECT 1 FROM remote_audit a WHERE a.target=j.id AND a.client_id='worker'
                      AND substr(a.action,1,4)='mcp.' AND a.outcome='succeeded'
                  )) THEN 1 ELSE 0 END),
                AVG(CASE WHEN status='succeeded' THEN finished_at-started_at END),
                AVG(CASE WHEN status='succeeded' AND finished_at-started_at >= 1
                      AND CAST(json_extract(usage, '$.output_tokens') AS BIGINT)>0
                    THEN CAST(json_extract(usage, '$.output_tokens') AS REAL)
                         /(finished_at-started_at) END)
            FROM attempts j
            GROUP BY endpoint,model
        """,
            (
                workspace,
                owner,
                now - 30 * 86400,
                now,
                category,
                profile or "",
                profile or "",
                first_only,
                first_only,
                category,
            ),
        ).fetchall()
    return {
        (e, m): Performance(
            EvidenceSample(endpoint=e, model=m, samples=n, passed=p),
            round(max(0, float(run)), 2) if run is not None else None,
            float(speed) if speed else None,
            profile,
        )
        for e, m, n, p, run, speed in rows
    }


def routing_history(store, workspace, owner, category, profile, minimum):
    """Use first attempts. Thin profile cohorts retain category-level estimates."""
    stats = performance(store, workspace, owner, category, first_only=True)
    if profile:
        specific = performance(store, workspace, owner, category, profile, first_only=True)
        stats.update(
            {key: value for key, value in specific.items() if value.evidence.samples >= minimum}
        )
    return stats


def predict_timeout(route, tokens, history, request, workspace, category, *, retry=False):
    minimum = workspace.adaptive_min_samples if workspace else 5
    if history and history.evidence.samples < minimum:
        history = None
    return reliability.duration(
        route,
        tokens,
        history.runtime if history else None,
        history.throughput if history else None,
        profile_ready=bool(
            history
            and history.profile
            and history.evidence.passed >= minimum
            and history.evidence.pass_rate >= 0.9
            and not retry
            and category == "reasoning"
            and reliability.local(request, route, workspace)
        ),
        image_chars=len(request.assignment.image_base64 or "") if request.assignment else 0,
    )


class SkillAdvice(BaseModel):
    name: str
    version: SkillDigest
    variant: SkillVariant
    estimated_input_tokens: int


def suggestion(settings, workspace, options, task, profile):
    # Never select a preset implicitly. A named preset must be priced even without a task.
    best, selected, match = 0, None, None
    for option in options:
        if not option.skills or (option.preset_skill and not profile):
            continue
        for item in skills.catalog(settings, workspace, option.name):
            if option.preset_skill and not item.preset:
                continue
            weight = skills.relevance(item, task or "")
            if item.preset or (weight >= 2 and weight > best):
                best, selected, match = weight, option.name, item
    return selected, match


class Recommendation(BaseModel):
    submit_slots: int | None = None
    load_state: str = "unknown"
    startup_estimate_s: int = 0
    gpu_placement: str | None = None
    suggested_skill: SkillAdvice | None = None
    complexity: str | None = None
    workspace: str
    profile: str | None
    endpoint: str
    model: str
    reason: str
    availability: str
    samples: int
    sample_profile: str | None = None
    success_rate: float | None
    estimated_wait_s: float | None
    estimated_timeout_s: float | None = None
    estimated_completion_s: float | None
    estimated_cost_micros: int | None
    reference_cost_micros: int | None


def recommend(
    relay: Relay,
    owners,
    category: TaskClass,
    profile,
    tool,
    inputs,
    outputs,
    complexity=None,
    task=None,
    preferred_model=None,
):
    settings = relay.settings
    states = brokers.snapshot(settings, relay.store.directory)
    unavailable = brokers.unavailable(states)
    held = relay.store.reserved_resources(settings)
    global_limit = settings.global_max_active or settings.max_active
    load = relay.store.running_load()
    active = Counter(e for e, _ in load)
    pools = Counter(settings.endpoints[e].pool for e, _ in load if e in settings.endpoints)
    current = Counter(w for _, w in load)
    choices = []
    for name, owner in sorted(owners.items()):
        ws = settings.workspaces[name]
        if ws.temporary or (category != "tools" and ws.text_only != (category != "coding")):
            continue
        if tool and category != "tools":
            continue
        roles = {
            "research": {"researcher"},
            # Attachment roles are valid reasoning jobs, but require explicit selection.
            "reasoning": {"reasoner", "architect"}
            | ({"reviewer", "document", "analyst"} if profile else set()),
            "vision": {"vision"},
            "embeddings": embeddings.ROLES,
        }
        options = profiles.catalog(settings, name) if ws.profiles else []
        eligible = [
            p
            for p in options
            if (not profile or p.name == profile)
            and (profile or not p.preset_skill)
            and (
                any(
                    (not tool or t.name == tool)
                    and not pause_until(relay.store, settings, name, t.name, owner)
                    for t in p.mcp_tools
                )
                if category == "tools"
                else p.role in roles.get(category, ()) and (category != "research" or p.sources)
            )
        ]
        candidates = (
            [p for p in options if p.role in {"architect", "reasoner"}]
            if category == "coding"
            else eligible
        )
        selected, match = suggestion(
            settings,
            name,
            [p for p in candidates if not profile or p.name == profile],
            task,
            profile,
        )
        if not selected:
            selected = eligible[0].name if eligible else None
        if not selected and (profile or category not in ("reasoning", "coding")):
            continue
        req = JobRequest(
            workspace=name,
            mode="complete" if ws.text_only else "inspect",
            task=task or "estimate",
            preferred_model=preferred_model,
            complexity=complexity,
            assignment=Assignment(
                profile=selected,
                skills=[match.name] if match else [],
                mcp=ToolRequest() if category == "tools" else None,
            )
            if selected
            else None,
        )

        def overhead(route):
            if not match:
                return 0
            return (
                match.compact_tokens_estimate
                if route.model_config.preferred_for == "simple"
                else match.full_tokens_estimate
            )

        routes = [
            r
            for r in relay.routes(req)
            if (outputs or 0) <= r.config.max_output_tokens
            and (
                not r.model_config.context_tokens
                or (inputs or 0)
                + overhead(r)
                + (0 if r.model_config.embedding_dimensions else r.config.max_output_tokens)
                <= r.model_config.context_tokens
            )
        ]
        if not routes:
            continue
        health = route_health(
            relay.store,
            name,
            owner,
            ws.provider_backoff,
            text_only=ws.text_only,
            endpoints=settings.endpoints,
        )
        health.busy.update(
            e for e in ws.endpoints if gpu_admission(settings.endpoints[e].gpu_admission) == "busy"
        )
        minimum = ws.adaptive_min_samples or 5
        stats = routing_history(relay.store, name, owner, category, selected, minimum)

        signals = admission.load_signals(settings, ws.endpoints, gpu_admission)

        def plan(counts, shared, reserved):
            return select_route(
                req,
                routes,
                counts,
                shared,
                settings.pools,
                {},
                0,
                unavailable=unavailable,
                placements=admission.placements(settings, reserved, states, req),
                health=health,
                performance=stats,
                load_signals=signals,
                min_samples=minimum,
            )

        choice = plan(active, pools, held)
        saturated = not choice.route
        if saturated:
            choice = plan({}, {}, set())
        if not choice.route:
            continue
        r = choice.route
        key = r.endpoint, r.model
        metric = stats.get(key)
        samples = metric.evidence.samples if metric else 0
        proven = samples >= minimum
        busy = r.endpoint in health.busy or key in health.paused
        limit = ws.budget.max_concurrent
        blocked = saturated or (limit and current[name] >= limit) or len(load) >= global_limit
        availability = "busy" if busy else "capacity" if blocked else "available"
        with relay.store.connect() as conn:
            from .window import slots as submission_slots

            room = submission_slots(conn, settings, name)
            ahead = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE workspace=? "
                "AND owner IS NOT DISTINCT FROM ? AND status='queued'",
                (name, owner),
            ).fetchone()[0]
        if room == 0 and availability == "available":
            availability = "capacity"
        run = metric.runtime if proven else None
        wait = None
        if run is not None and not busy and room != 0:
            # Historical bursts affect runtime samples, never the current queue depth.
            limits = [
                (global_limit, len(load)),
                (limit or global_limit, current[name]),
                (r.config.capacity, active[r.endpoint]),
            ]
            if r.config.pool:
                limits.append((settings.pools[r.config.pool].capacity, pools[r.config.pool]))
            slots = min(cap for cap, _ in limits)
            free = 0 if blocked else min(cap - used for cap, used in limits)
            waves = math.ceil(max(0, ahead + 1 - free) / slots)
            wait = round(run * waves, 2)
        pricing = r.model_config.pricing()
        adjusted = inputs + overhead(r) if inputs is not None else None
        advice = (
            SkillAdvice(
                name=match.name,
                version=match.version,
                variant="compact" if r.model_config.preferred_for == "simple" else "full",
                estimated_input_tokens=overhead(r),
            )
            if match
            else None
        )
        choices.append(
            Recommendation(
                workspace=name,
                suggested_skill=advice,
                submit_slots=room,
                load_state=choice.decision.load_state,
                startup_estimate_s=choice.decision.startup_estimate_s,
                gpu_placement=choice.decision.gpu_placement,
                profile=selected,
                endpoint=r.endpoint,
                model=r.model,
                complexity=choice.decision.complexity,
                reason=choice.decision.reason,
                availability=availability,
                samples=samples,
                sample_profile=metric.profile if metric else None,
                success_rate=metric.evidence.pass_rate if proven else None,
                estimated_wait_s=wait,
                estimated_timeout_s=min(
                    settings.max_runtime_s, predict_timeout(r, adjusted, metric, req, ws, category)
                )
                if adjusted is not None and category == "reasoning"
                else None,
                estimated_completion_s=round(wait + run + choice.decision.startup_estimate_s, 2)
                if wait is not None
                else None,
                estimated_cost_micros=pricing.estimate(adjusted, outputs),
                reference_cost_micros=pricing.reference.estimate(adjusted, outputs)
                if pricing.reference
                else None,
            )
        )
    return sorted(
        choices,
        key=lambda x: (
            x.availability != "available",
            x.estimated_completion_s is None,
            x.estimated_completion_s or 0,
            x.workspace,
        ),
    )
