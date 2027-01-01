from collections.abc import Mapping
from typing import NamedTuple

from . import admission, brokers
from .admission import gpu_admission
from .config import Pool, ProviderBackoff, Settings
from .domain import (
    EvidenceSample,
    JobRequest,
    ModelHealth,
    RouteCandidate,
    RouteDecision,
    RouteInfo,
    RouteReason,
    RouteState,
)
from .reliability import complexity
from .service import Route
from .store import Store


class Health(NamedTuple):
    paused: set[tuple[str, str]]
    proven: set[tuple[str, str]]
    stats: dict[tuple[str, str], ModelHealth]
    busy: set[str]
    recovering: set[tuple[str, str]]


def route_health(
    store: Store,
    workspace: str,
    owner: str | None,
    policy: ProviderBackoff | None,
    *,
    text_only: bool = True,
    endpoints=None,
) -> Health:
    """Compare recent provider availability for one caller, never tasks or answer quality."""
    samples = policy.samples if policy else 3
    window = policy.window_s if policy else 86400
    overrides = {n: e.breaker_samples for n, e in (endpoints or {}).items() if e.breaker_samples}
    with store.connect() as conn:
        now = store.database_now(conn)
        rows = conn.execute(
            """
            WITH scoped AS (
                SELECT id,endpoint,model,status,error,finished_at,started_at,routing,failure_kind
                FROM jobs WHERE workspace=? AND owner IS NOT DISTINCT FROM ?
                    AND json_extract(request, '$.purpose')='work'
                    AND json_extract(request, '$.evaluation') IS NULL
                    AND (mode='complete')=? AND mode<>'combine' AND finished_at BETWEEN ? AND ?
                    AND status IN ('succeeded','failed')
            ), attempts AS (
                SELECT id,endpoint,model,status,error,finished_at,
                       COALESCE(CAST(json_extract(routing, '$.retry_started_at') AS REAL),
                                started_at) AS started_at
                FROM scoped WHERE status='succeeded' OR
                    (status='failed' AND failure_kind IN ('provider','timeout'))
                UNION ALL
                SELECT id,json_extract(routing, '$.retry.endpoint'),
                       json_extract(routing, '$.retry.model'),
                       'failed','endpoint transport failed',
                       CAST(json_extract(routing, '$.retry.failed_at') AS REAL),started_at
                FROM scoped WHERE json_extract(routing, '$.retry.endpoint') IS NOT NULL
            ), ranked AS (
                SELECT endpoint,model,status,error,finished_at,started_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY endpoint,model ORDER BY finished_at DESC,id DESC
                       ) AS n
                FROM attempts
            )
            SELECT endpoint,model,status,error,finished_at,started_at FROM ranked WHERE n<=?
        """,
            (workspace, owner, text_only, now - window, now, max([samples, *overrides.values()])),
        ).fetchall()
    results = {}
    for endpoint, model, status, error, finished, started in rows:
        key = endpoint, model
        results.setdefault(key, []).append((status, error, finished, started))
    health = Health(set(), set(), {}, set(), set())
    for key, group in results.items():
        required = overrides.get(key[0], samples)
        group = sorted(group, key=lambda item: item[2], reverse=True)[:required]
        elapsed = [max(end - start, 0) for _, _, end, start in group if start is not None]
        latest = max(t for _, _, t, _ in group)
        stats = ModelHealth(
            samples=len(group),
            successes=sum(s == "succeeded" for s, _, _, _ in group),
            transient_failures=sum(s == "failed" and transient_error(e) for s, e, _, _ in group),
            latest_at=latest,
            average_run_s=round(sum(elapsed) / len(elapsed), 2) if elapsed else None,
        )
        health.stats[key] = stats
        if len(group) < required:
            stats.advice = "insufficient_evidence"
            continue
        if stats.successes == required:
            stats.advice = "available"
            if policy and key[0] in policy.fallback_endpoints:
                health.proven.add(key)
        if stats.transient_failures == required:
            stats.advice = "avoid"
            pause = policy.pause_s if policy else 120
            if latest + pause > now:
                health.paused.add(key)
                stats.pause_remaining_s = max(1, int(latest + pause - now))
            else:
                health.recovering.add(key)
                stats.advice = "recovering"
    return health


def catalog_health(
    store: Store, settings: Settings, routes: list[RouteInfo], owners: Mapping[str, str | None]
) -> None:
    """Expose aggregate capacity and caller-visible history only, without inference."""
    from collections import Counter

    load = store.running_load()
    active = Counter(endpoint for endpoint, _ in load if endpoint)
    held = store.reserved_resources(settings)
    admissions = {
        name: gpu_admission(settings.endpoints[name].gpu_admission)
        for name in {e for w in owners for e in settings.workspaces[w].endpoints}
        | {row.endpoint for row in routes}
    }
    states = brokers.snapshot(settings, store.directory)
    unavailable = brokers.unavailable(states)
    for row in routes:
        row.broker_health = states.get(row.endpoint, {})
        row.gpu_admission = admissions[row.endpoint]
        row.active = active[row.endpoint]
        row.global_active = len(load)
        row.global_capacity = settings.global_max_active
        row.gpu_conflict = not held.isdisjoint(settings.endpoints[row.endpoint].gpu_resources)
        if row.pool:
            row.pool_active = sum(
                active[n] for n, e in settings.endpoints.items() if e.pool == row.pool
            )
    for name, owner in owners.items():
        workspace = settings.workspaces[name]
        visible = [
            r
            for r in routes
            if r.endpoint in workspace.endpoints
            or (
                workspace.overflow
                and workspace.overflow.endpoint == r.endpoint
                and r.model in workspace.overflow.models
            )
        ]
        if not visible:
            continue
        health = route_health(
            store,
            name,
            owner,
            workspace.provider_backoff,
            text_only=workspace.text_only,
            endpoints=settings.endpoints,
        )
        # A primary outside this page still affects recommendations for its fallback.
        avoiding = any(
            settings.endpoints[e].selection == "auto"
            and (
                admissions[e] == "busy"
                or any((e, model) in health.paused for model in settings.endpoints[e].models)
            )
            for e in workspace.endpoints
        )
        for row in visible:
            policy = settings.endpoints[row.endpoint].models[row.model]
            row.preferred_profiles = sorted(
                set(row.preferred_profiles)
                | (set(policy.preferred_profiles) & set(workspace.profiles))
            )
            key = row.endpoint, row.model
            metrics = health.stats.get(key, ModelHealth())
            if row.selection == "explicit":
                metrics.advice = "opt_in"
            elif row.selection == "overflow":
                metrics.advice = "scheduler_only"
            elif not row.credential_ready:
                metrics.advice = "missing_credential"
            elif row.endpoint in unavailable or row.gpu_admission == "busy" or key in health.paused:
                metrics.advice = "avoid"
            elif (
                (settings.global_max_active and len(load) >= settings.global_max_active)
                or (
                    workspace.budget.max_concurrent
                    and sum(w == name for _, w in load) >= workspace.budget.max_concurrent
                )
                or admission.placement(
                    settings.endpoints[row.endpoint],
                    held,
                    row.broker_health,
                    allow_isolated=row.endpoint in workspace.local_recovery and workspace.text_only,
                )
                == "blocked"
                or row.active >= row.capacity
                or (row.pool_active is not None and row.pool_active >= row.pool_capacity)
            ):
                metrics.advice = "capacity"
            elif avoiding and key in health.proven:
                metrics.advice = "prefer"
            row.workspace_health[name] = metrics


def transient_error(error: str | None) -> bool:
    # Exclude bad input, context limits, invalid model responses and configuration failures.
    return bool(
        error
        and error.startswith(
            (
                "endpoint request failed or timed out",
                "endpoint request timed out",
                "endpoint transport failed",
                "endpoint returned HTTP 5",
                "endpoint returned HTTP 408;",
                "endpoint returned HTTP 429;",
            )
        )
    )


class Selection(NamedTuple):
    route: Route | None
    decision: RouteDecision | None
    has_credential: bool


def select_route(
    request: JobRequest,
    routes: list[Route],
    occupied: Mapping[str, int],
    occupied_pools: Mapping[str, int],
    pools: Mapping[str, Pool],
    cooldown_until: Mapping[str, float],
    now: float,
    *,
    evidence: Mapping[tuple[str, str], EvidenceSample] | None = None,
    min_samples: int = 3,
    overflow: list[Route] | None = None,
    health: Health | None = None,
    performance: Mapping | None = None,
    unavailable: set[str] | None = None,
    placements: Mapping[str, str | None] | None = None,
    load_signals: Mapping[str, tuple[str, int]] | None = None,
) -> Selection:
    groups: dict[str, list[Route]] = {}
    for route in routes:
        groups.setdefault(route.endpoint, []).append(route)

    candidates: list[RouteCandidate] = []
    available: list[tuple[Route, RouteCandidate]] = []
    has_credential = False
    for name in sorted(groups):
        models = groups[name]
        route = min(models, key=lambda route: route.model)
        config = route.config
        active = occupied.get(name, 0)
        pool_active = occupied_pools.get(config.pool, 0) if config.pool else None
        pool_capacity = pools[config.pool].capacity if config.pool else None
        cooldown = cooldown_until.get(name, 0) - now
        credential_ready = config.key_env is None or bool(config.key())
        has_credential |= credential_ready
        state: RouteState = "available"
        if not credential_ready:
            state = "credential_missing"
        elif unavailable and name in unavailable:
            state = "broker_unavailable"
        elif placements and placements.get(name) == "blocked":
            state = "gpu_conflict"
        elif active >= config.capacity:
            state = "capacity"
        elif pool_active is not None and pool_capacity is not None and pool_active >= pool_capacity:
            state = "shared_pool_capacity"
        elif cooldown > 0:
            state = "cooldown"

        candidate = RouteCandidate(
            endpoint=name,
            model=route.model,
            eligible_models=len(models),
            state=state,
            priority=config.priority,
            active=active,
            capacity=config.capacity,
            pool=config.pool,
            pool_active=pool_active,
            pool_capacity=pool_capacity,
            cooldown_remaining_s=round(cooldown, 3) if cooldown > 0 else None,
        )
        candidates.append(candidate)
        if state == "available":
            available.extend((model_route, candidate) for model_route in models)

    if performance is not None and health and not request.endpoint and not request.model:
        # An open circuit is not capacity pressure. Never turn it into overflow.
        if any((r.endpoint, r.model) in health.paused for r in routes):
            overflow = None
        available = [
            (r, c)
            for r, c in available
            if (r.endpoint, r.model) not in health.paused
            and not (c.active and (r.endpoint, r.model) in health.recovering)
        ]
    if (
        overflow
        and candidates
        and request.workspace
        and request.endpoint is None
        and request.model is None
        and request.evaluation is None
        and not request.preferred_model
        and all(
            c.state in {"capacity", "shared_pool_capacity"} and c.cooldown_remaining_s is None
            for c in candidates
        )
    ):
        # Select separately so price, priority or benchmark scores never displace a primary.
        # The workspace lists models in preference order for concurrent slots
        # on one dedicated endpoint. Never retry a failure on another model.
        slot = occupied.get(overflow[0].endpoint, 0) % len(overflow)
        extra = select_route(
            request,
            [overflow[slot]],
            occupied,
            occupied_pools,
            pools,
            cooldown_until,
            now,
            unavailable=unavailable,
            placements=placements,
        )
        if extra.route and extra.decision:
            extra.decision.reason = "capacity_overflow"
            extra.decision.candidates = candidates + extra.decision.candidates
            return extra
    if not available:
        return Selection(None, None, has_credential)
    available.sort(
        key=lambda pair: (
            pair[1].priority,
            pair[1].active / pair[1].capacity,
            pair[0].endpoint,
            pair[0].model,
        )
    )
    chosen, first = available[0]
    adaptive_reason = (
        "provider_backoff"
        if (
            performance is not None
            and health
            and not request.endpoint
            and not request.model
            and any(
                (r.endpoint, r.model) in health.paused and r.config.priority <= first.priority
                for r in routes
            )
        )
        else None
    )
    expected = None
    if performance is not None and not request.endpoint and not request.model and health:
        ready = [
            (r, c)
            for r, c in available
            if r.endpoint not in health.busy and (r.endpoint, r.model) not in health.paused
        ]
        # A configured, recently proven fallback takes precedence during a pause.
        if adaptive_reason or chosen.endpoint in health.busy:
            proven_ready = [(r, c) for r, c in ready if (r.endpoint, r.model) in health.proven]
            if proven_ready:
                ready = proven_ready
        if ready and chosen != ready[0][0]:
            adaptive_reason = (
                "gpu_contention" if chosen.endpoint in health.busy else "provider_backoff"
            )
            chosen, first = ready[0]
        if ready:
            available = ready
    soft_candidates = available
    level = complexity(request)
    if (
        request.purpose == "work"
        and not request.evaluation
        and not request.endpoint
        and not request.model
        and evidence is None
        and not adaptive_reason
    ):
        eligible = [
            (r, c)
            for r, c in available
            if r.config.selection == "auto"
            and not (
                r.model_config.input_micros_per_million or r.model_config.output_micros_per_million
            )
            and not (
                health and (r.endpoint in health.busy or (r.endpoint, r.model) in health.paused)
            )
        ]
        matched = [
            (r, c)
            for r, c in eligible
            if request.assignment
            and request.assignment.profile in r.model_config.preferred_profiles
        ]
        preferred = matched or [
            (r, c) for r, c in eligible if r.model_config.preferred_for == level
        ]
        if preferred:
            available = preferred
            chosen, first = preferred[0]
            adaptive_reason = "profile_preference" if matched else "task_complexity"
    # A preference never expands eligibility or authorizes metered overflow.
    if (
        request.preferred_model
        and not request.endpoint
        and not request.model
        and not request.evaluation
        and evidence is None
    ):
        matches = [
            (r, c)
            for r, c in soft_candidates
            if r.model == request.preferred_model
            and r.config.local
            and not r.config.billing
            and r.config.selection == "auto"
            and not r.model_config.input_micros_per_million
            and not r.model_config.output_micros_per_million
            and not (
                health and (r.endpoint in health.busy or (r.endpoint, r.model) in health.paused)
            )
        ]
        if matches:
            available = matches
            chosen, first = matches[0]
            adaptive_reason = "soft_preference"
    compared: list[EvidenceSample] = []
    top = [pair for pair in available if pair[1].priority == first.priority]
    if evidence is not None and len(top) > 1:
        matched = [evidence.get((route.endpoint, route.model)) for route, _ in top]
        if all(sample is not None and sample.samples >= min_samples for sample in matched):
            compared = [sample for sample in matched if sample is not None]
            if len({item.pass_rate for item in compared}) > 1:
                position = max(
                    range(len(top)),
                    key=lambda index: compared[index].passed / compared[index].samples,
                )
                chosen, first = top[position]
                candidates = [
                    candidate.model_copy(update={"model": chosen.model})
                    if candidate.endpoint == chosen.endpoint
                    else candidate
                    for candidate in candidates
                ]
            else:
                compared = []
    if (
        load_signals
        and len(top) > 1
        and not request.endpoint
        and not request.model
        and not request.evaluation
        and evidence is None
        and request.purpose == "work"
    ):
        # Stay within the configured tier and task class. Prefer measured reliability.
        warm = [
            pair
            for pair in top
            if load_signals.get(pair[0].endpoint, ("unknown", 0))[0] == "resident"
        ]

        def proven_failure(pair):
            r = pair[0]
            s = (performance or {}).get((r.endpoint, r.model))
            return s and s.evidence.samples >= min_samples and s.evidence.pass_rate < 0.9

        if warm and all(
            r.config.local
            and not r.config.billing
            and not r.model_config.input_micros_per_million
            and not r.model_config.output_micros_per_million
            for r, _ in top
        ):
            trusted_warm = [pair for pair in warm if not proven_failure(pair)]
            if trusted_warm and load_signals.get(chosen.endpoint, ("unknown", 0))[0] == "unleased":
                top = trusted_warm
                chosen, first = top[0]
                adaptive_reason = "resident_model"
    if performance is not None and evidence is None and not request.endpoint and not request.model:
        scores = [performance.get((r.endpoint, r.model)) for r, _ in top]
        proven = [
            (pair, s)
            for pair, s in zip(top, scores, strict=True)
            if s and s.evidence.samples >= min_samples
        ]
        if proven and len(proven) < len(top):
            # Strong evidence wins over an unmeasured peer. Preserve configured tiers.
            trusted = [(pair, s) for pair, s in proven if s.evidence.pass_rate >= 0.9]
            if trusted:
                (chosen, first), _ = max(trusted, key=lambda item: item[1].evidence.pass_rate)
                compared = [s.evidence for _, s in proven]
                adaptive_reason = "task_success"
        if all(s and s.evidence.samples >= min_samples for s in scores):
            fastest = min(
                range(len(top)),
                key=lambda i: (
                    -scores[i].evidence.pass_rate,
                    scores[i].runtime
                    + (load_signals or {}).get(top[i][0].endpoint, ("unknown", 0))[1]
                    if scores[i].runtime is not None
                    else float("inf"),
                ),
            )
            if fastest or len({s.evidence.pass_rate for s in scores}) > 1:
                adaptive_reason = (
                    "task_success"
                    if len({s.evidence.pass_rate for s in scores}) > 1
                    else "estimated_runtime"
                )
                chosen, first = top[fastest]
                compared = [s.evidence for s in scores]
        selected = performance.get((chosen.endpoint, chosen.model))
        if selected and selected.evidence.samples >= min_samples:
            expected = selected.runtime
    reason: RouteReason
    changed = busy = False
    if (
        performance is None
        and health
        and request.mode == "complete"
        and not request.endpoint
        and not request.model
    ):
        # The short endpoint cooldown can otherwise push the next job to an unproven route.
        paused = (chosen.endpoint, chosen.model) in health.paused or any(
            c.state == "cooldown"
            and c.priority < first.priority
            and (c.endpoint, c.model) in health.paused
            for c in candidates
        )
        busy = chosen.endpoint in health.busy
        if paused or busy:
            for alternative, _ in available:
                key = alternative.endpoint, alternative.model
                if (
                    key in health.proven
                    and alternative.config.selection == "auto"
                    and alternative.endpoint not in health.busy
                ):
                    changed = alternative != chosen
                    chosen = alternative
                    break
    if performance is not None and health and not request.endpoint and not request.model:
        probe = next(
            (
                (r, c)
                for r, c in top
                if (r.endpoint, r.model) in health.recovering and r.endpoint not in health.busy
            ),
            None,
        )
        if probe:
            chosen, first = probe
            adaptive_reason = "recovery_probe"
            expected = None
    if changed or adaptive_reason:
        reason = adaptive_reason or ("gpu_contention" if busy else "provider_backoff")
        candidates = [
            c.model_copy(update={"model": chosen.model}) if c.endpoint == chosen.endpoint else c
            for c in candidates
        ]
    elif request.endpoint is not None:
        reason = "endpoint_pinned"
    elif compared:
        reason = "benchmark_pass_rate"
    elif len(available) == 1:
        reason = "only_available"
    else:
        _, second = available[1]
        if first.priority != second.priority:
            reason = "configured_priority"
        elif first.active * second.capacity != second.active * first.capacity:
            reason = "lower_utilization"
        else:
            reason = "stable_order"
    return Selection(
        chosen,
        RouteDecision(
            load_state=(load_signals or {}).get(chosen.endpoint, ("unknown", 0))[0],
            startup_estimate_s=(load_signals or {}).get(chosen.endpoint, ("unknown", 0))[1],
            gpu_placement=placements.get(chosen.endpoint) if placements else None,
            complexity=level,
            pricing=chosen.model_config.pricing(),
            expected_run_s=expected,
            reason=reason,
            selected_endpoint=chosen.endpoint,
            selected_model=chosen.model,
            requested_endpoint=request.endpoint,
            requested_model=request.model,
            candidates=candidates,
            evidence=compared,
        ),
        has_credential,
    )
