from collections.abc import Mapping
from typing import NamedTuple

from .config import Pool
from .domain import (
    EvidenceSample,
    JobRequest,
    RouteCandidate,
    RouteDecision,
    RouteReason,
    RouteState,
)
from .service import Route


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

    if (
        overflow
        and candidates
        and request.workspace
        and request.endpoint is None
        and request.model is None
        and request.evaluation is None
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
            request, [overflow[slot]], occupied, occupied_pools, pools, cooldown_until, now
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
    reason: RouteReason
    if request.endpoint is not None:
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
            pricing=chosen.model_config.pricing(),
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
