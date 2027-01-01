"""Aggregate operator diagnostics. Query only fixed labels, counts and timings."""

import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import get_args

from . import admission, brokers
from .admission import gpu_admission
from .domain import FailureKind, Orchestrator, RouteReason, TaskClass

PROVIDER_CAUSES = (
    "provider",
    "model",
    "timeout",
    "http_500",
    "http_502",
    "http_503",
    "authentication",
    "admission",
    "connectivity",
    "output_limit",
)
SCOPE = """
WITH facts AS (
    SELECT workspace,endpoint,model,status,routing,mode,
        json_extract(request, '$.assignment.profile') AS profile,
        CAST(json_extract(usage, '$.requests') AS INTEGER) AS requests,
        CASE WHEN json_array_length(checks)+json_array_length(protected_checks)>0
             THEN 1 ELSE 0 END AS checked,
        CAST(FLOOR((submitted_at-?)/?) AS INTEGER) AS bucket,
        CASE WHEN json_extract(request, '$.evaluation') IS NOT NULL
              OR json_extract(request, '$.purpose')='test' THEN 'test'
             WHEN json_extract(request, '$.purpose')='work' THEN 'work'
             ELSE 'unknown' END AS purpose,
        json_extract(request, '$.orchestrator') AS caller,
        CASE WHEN status <> 'failed' THEN NULL
             WHEN error='endpoint stopped at output limit' THEN 'output_limit'
             WHEN error='endpoint stopped before completion; check output limits or policy'
               AND CAST(json_extract(usage, '$.requests') AS INTEGER)=1
               AND CAST(json_extract(usage, '$.output_tokens') AS BIGINT)>0
               THEN 'output_limit'
             WHEN substr(error,1,26) IN ('endpoint returned HTTP 401','endpoint returned HTTP 403')
               OR error LIKE 'endpoint returned HTTP 5__; authentication'
               OR error='no eligible route has a worker credential; check config'
               THEN 'authentication'
             WHEN error LIKE 'endpoint returned HTTP 5__; admission'
               OR error='no GPU admission before dispatch deadline'
               THEN 'admission'
             WHEN error LIKE 'endpoint returned HTTP 5__; connectivity'
               OR error IN ('endpoint transport failed','broker unavailable for recovery',
                            'no healthy broker before dispatch deadline') THEN 'connectivity'
             WHEN failure_kind='tool' THEN COALESCE((
                SELECT CASE WHEN a.issue IN ('authentication','quota','rate_limit','timeout',
                    'connectivity','circuit_open') THEN a.issue
                    WHEN a.issue='unavailable' THEN 'connectivity'
                    WHEN a.issue IN ('empty','empty_pause') THEN 'empty_evidence'
                    ELSE 'tool' END
                FROM remote_audit a WHERE a.target=j.id AND a.client_id='worker'
                    AND a.outcome IN ('failed','blocked') AND substr(a.action,1,4)='mcp.'
                ORDER BY a.occurred_at DESC,a.id DESC LIMIT 1
             ),'tool')
             WHEN error IN ('endpoint request timed out','endpoint request failed or timed out')
               OR failure_kind='timeout' THEN 'timeout'
             WHEN substr(error,1,26)='endpoint returned HTTP 500' THEN 'http_500'
             WHEN substr(error,1,26)='endpoint returned HTTP 502' THEN 'http_502'
             WHEN substr(error,1,26)='endpoint returned HTTP 503' THEN 'http_503'
             WHEN substr(error,1,16)='endpoint stopped' THEN 'model'
             WHEN substr(error,1,19)='request byte budget' THEN 'context'
             WHEN lower(substr(error,1,26))='required mcp lookup failed' AND EXISTS (
                 SELECT 1 FROM remote_audit a WHERE a.target=j.id
                  AND a.client_id='worker' AND a.issue='empty'
             ) THEN 'empty_evidence'
             ELSE COALESCE(failure_kind,'unknown') END AS cause,
        CASE WHEN json_extract(request, '$.endpoint') IS NOT NULL
               OR json_extract(request, '$.model') IS NOT NULL THEN 1 ELSE 0 END AS pinned
    FROM jobs j WHERE submitted_at BETWEEN ? AND ? AND mode<>'combine'
), selected AS (
    SELECT * FROM facts WHERE (?='all' OR purpose=?) AND (?='' OR workspace=?)
)
"""

BREAKDOWN = (
    SCOPE
    + """
SELECT workspace,endpoint,model,status,cause,caller,bucket,pinned,
    json_extract(routing, '$.task_class'), json_extract(routing, '$.reason'),
    json_extract(routing, '$.pin_assessment'),json_extract(routing, '$.retry.cause'),
    json_extract(routing, '$.retry.endpoint'),json_extract(routing, '$.retry.model'),
    CASE WHEN json_extract(routing, '$.retry_started_at') IS NULL THEN 0 ELSE 1 END,
    CAST(json_extract(routing, '$.required_count') AS INTEGER),
    CAST(json_extract(routing, '$.verified_count') AS INTEGER),
    COUNT(*),
    SUM(CASE WHEN requests>0 THEN 1 ELSE 0 END),
    SUM(CASE WHEN requests>0 AND (status='succeeded' OR checked=1
        OR CAST(json_extract(routing, '$.inference_completed') AS TEXT) IN ('1','true'))
        THEN 1 ELSE 0 END),
    SUM(checked)
FROM selected
GROUP BY 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17
"""
)

FIRST_ATTEMPTS = (
    SCOPE
    + """
SELECT workspace, COALESCE(json_extract(routing, '$.retry.endpoint'),endpoint),
       COALESCE(json_extract(routing, '$.retry.model'),model),profile,
       COUNT(*),
       SUM(CASE WHEN status='succeeded' AND json_extract(routing, '$.retry.endpoint') IS NULL
           THEN 1 ELSE 0 END),
       SUM(CASE WHEN status='succeeded' THEN 1 ELSE 0 END)
FROM selected WHERE purpose='work' AND status IN ('failed','succeeded') AND requests>0
    AND (endpoint IS NOT NULL OR json_extract(routing, '$.retry.endpoint') IS NOT NULL)
GROUP BY 1,2,3,4
"""
)


LATENCY = (
    SCOPE
    + """
, timings AS (
    SELECT workspace,endpoint,model,json_extract(routing, '$.latency_ms') AS times
    FROM selected WHERE status IN ('failed','succeeded')
    UNION ALL
    SELECT workspace,json_extract(routing, '$.retry.endpoint'),
        json_extract(routing, '$.retry.model'),
        '[' || CAST(json_extract(routing, '$.retry.latency_ms') AS TEXT) || ']'
    FROM selected WHERE json_extract(routing, '$.retry.latency_ms') IS NOT NULL
        AND status IN ('failed','succeeded')
)
SELECT workspace,endpoint,model,CAST(CAST(value AS TEXT) AS INTEGER),COUNT(*)
FROM timings CROSS JOIN json_each(times)
GROUP BY 1,2,3,4
"""
)


def percentile(histogram, percent):
    rank = math.ceil(sum(histogram.values()) * percent / 100)
    for value, count in sorted(histogram.items()):
        rank -= count
        if rank <= 0:
            return value


def breakdown(conn, args, spaces, series, total):
    causes = defaultdict(Counter)
    routes = defaultdict(Counter)
    callers = defaultdict(Counter)
    tasks = defaultdict(Counter)
    retries = defaultdict(Counter)
    reliability = defaultdict(Counter)
    for row in conn.execute(BREAKDOWN, args):
        (
            w,
            e,
            m,
            status,
            cause,
            caller,
            slot,
            pinned,
            task,
            reason,
            assessment,
            retry,
            source,
            model,
            retry_started,
            required,
            verified,
            n,
            attempted,
            completed,
            checked,
        ) = row
        if w not in spaces or status not in ("failed", "succeeded"):
            continue
        task = task if task in get_args(TaskClass) else "unknown"
        reason = reason if reason in get_args(RouteReason) else "unknown"
        if cause and cause not in (
            *get_args(FailureKind),
            *PROVIDER_CAUSES,
            "quota",
            "rate_limit",
            "circuit_open",
        ):
            cause = "unknown"
        ok = status == "succeeded"
        summary = Counter(
            jobs=n,
            pinned=n * pinned,
            first=n * int(ok and not retry),
            recovered=n * int(ok and bool(retry)),
            retried=n * int(bool(retry_started)),
            timeouts=n * int(cause == "timeout" or retry == "timeout"),
            aligned=n * int(assessment == "aligned"),
            different=n * int(assessment == "different"),
        )
        summary[status] = n
        for counts in (total, spaces[w]):
            counts.update(
                inference_jobs=attempted,
                inferred=completed,
                checked=checked,
                verified=checked if ok else 0,
            )
        if required:
            summary["mandatory"] = n
            summary["enforced"] = n * int(not ok or verified == required)
            summary["evidenced"] = n * int(verified == required)
        if cause:
            causes[cause, w, e, m, task][min(slot, len(series) - 1)] += n
        if retry:
            if retry_started:
                retries[source, model, retry, e, m].update(summary)
            reliability[source, model]["failed"] += n
        if e and (not retry or retry_started) and (ok or (attempted and cause in PROVIDER_CAUSES)):
            reliability[e, m][status] += n if ok else attempted
        callers[caller if caller in get_args(Orchestrator) else "unclassified"].update(summary)
        tasks[task].update(summary)
        routes[reason].update(summary)
        for key in summary.keys() - {"jobs", "succeeded", "failed"}:
            total[key] += summary[key]
            spaces[w][key] += summary[key]
        series[min(slot, len(series) - 1)]["recovered"] += summary["recovered"]
    latency = defaultdict(Counter)
    for w, e, m, ms, n in conn.execute(LATENCY, args):
        if w in spaces:
            latency[e, m][ms] += n
    return dict(
        first_attempts=[
            dict(
                workspace=w,
                endpoint=e,
                model=m,
                profile=p,
                jobs=n,
                first=first,
                succeeded=passed,
                recovered=passed - first,
            )
            for w, e, m, p, n, first, passed in conn.execute(FIRST_ATTEMPTS, args)
            if w in spaces
        ],
        failures=[
            dict(
                cause=c,
                workspace=w,
                endpoint=e,
                model=m,
                task=t,
                count=sum(v.values()),
                trend=[v[i] for i in range(len(series))],
            )
            for (c, w, e, m, t), v in causes.items()
        ],
        routing=[dict(name=k, **v) for k, v in routes.items()],
        tasks=[dict(name=k, **v) for k, v in tasks.items()],
        callers=[dict(name=k, **v) for k, v in callers.items()],
        retries=[
            dict(source=s, source_model=sm, cause=c, endpoint=e, model=m, **v)
            for (s, sm, c, e, m), v in retries.items()
        ],
        inference=[
            dict(
                endpoint=e,
                model=m,
                samples=sum(latency[e, m].values()),
                **reliability[e, m],
                **{f"p{p}": percentile(latency[e, m], p) for p in (50, 95, 99)},
            )
            for e, m in sorted(set(latency) | set(reliability))
        ],
    )


def capacity(conn, settings, spaces, end):
    held = admission.reserved(conn, settings)
    states = brokers.snapshot(settings, Path(settings.state_dir))
    unavailable = brokers.unavailable(states)
    active = Counter()
    queued = Counter()
    running = Counter()
    for w, e, status, n in conn.execute(
        "SELECT workspace,endpoint,status,COUNT(*) FROM jobs "
        "WHERE status IN ('running','queued') GROUP BY 1,2,3"
    ):
        if status == "running":
            active[e] += n
            running[w] += n
        else:
            queued[w] += n
    recent = {
        (w, e, m): (status, round(end - finished))
        for w, e, m, status, finished in conn.execute(
            """
            WITH ranked AS (
                SELECT workspace,endpoint,model,status,finished_at,
                       ROW_NUMBER() OVER (PARTITION BY workspace,endpoint,model
                                          ORDER BY finished_at DESC,id DESC) AS position
                FROM jobs WHERE finished_at BETWEEN ? AND ?
                  AND json_extract(request, '$.purpose')='work'
                  AND json_extract(request, '$.evaluation') IS NULL
                  AND CAST(json_extract(usage, '$.requests') AS INTEGER)>0
                  AND (status='succeeded' OR (status='failed' AND
                         failure_kind IN ('provider','timeout','model')))
            )
            SELECT workspace,endpoint,model,status,finished_at FROM ranked WHERE position=1
        """,
            (end - 3600, end),
        )
    }
    durations = {
        (w, e, m, state): (int(n), round(float(duration), 2))
        for w, e, m, state, n, duration in conn.execute(
            """
            SELECT workspace,endpoint,model,json_extract(routing,'$.load_state'),
                   COUNT(*), AVG(finished_at-started_at)
            FROM jobs WHERE status='succeeded' AND started_at IS NOT NULL
              AND finished_at BETWEEN ? AND ? AND json_extract(request,'$.purpose')='work'
              AND json_extract(request,'$.evaluation') IS NULL
              AND json_extract(routing,'$.retry.endpoint') IS NULL
              AND json_extract(routing,'$.load_state') IN ('resident','unleased')
              AND CAST(json_extract(usage,'$.requests') AS INTEGER)>0
            GROUP BY 1,2,3,4
            """,
            (end - 30 * 86400, end),
        )
    }
    runtimes = {
        (e, m): float(t)
        for e, m, t in conn.execute(
            """
        SELECT endpoint,model,AVG(finished_at-started_at) FROM jobs
        WHERE status='succeeded' AND finished_at BETWEEN ? AND ?
          AND json_extract(request, '$.purpose')='work'
          AND json_extract(request, '$.evaluation') IS NULL
          AND started_at IS NOT NULL GROUP BY 1,2 HAVING COUNT(*)>=5
        """,
            (end - 30 * 86400, end),
        )
    }
    result = []
    for e, cfg in settings.endpoints.items():
        granted = [w for w in spaces if e in settings.workspaces[w].endpoints]
        if not granted:
            continue
        state = gpu_admission(cfg.gpu_admission)
        global_limit = settings.global_max_active or settings.max_active
        free = min(cfg.capacity - active[e], global_limit - sum(active.values()))
        if cfg.pool:
            free = min(
                free,
                settings.pools[cfg.pool].capacity
                - sum(
                    active[name]
                    for name, other in settings.endpoints.items()
                    if other.pool == cfg.pool
                ),
            )
        for model in cfg.models:
            for w in granted:
                ws = settings.workspaces[w]
                limit = ws.budget.max_concurrent or global_limit
                placement = admission.placement(
                    cfg,
                    held,
                    states.get(e, {}),
                    allow_isolated=ws.text_only and e in ws.local_recovery,
                )
                blocked = state == "busy" or e in unavailable or placement == "blocked"
                idle = max(0, min(free, limit - running[w]))
                run = runtimes.get((e, model))
                slots = min(
                    cfg.capacity,
                    limit,
                    global_limit,
                    settings.pools[cfg.pool].capacity if cfg.pool else cfg.capacity,
                )
                wait = (
                    None
                    if run is None or blocked
                    else round(run * math.ceil(max(0, queued[w] + 1 - idle) / slots), 1)
                )
                outcome, age = recent.get((w, e, model), ("unknown", None))
                result.append(
                    dict(
                        workspace=w,
                        resident=durations.get((w, e, model, "resident")),
                        unleased=durations.get((w, e, model, "unleased")),
                        latest=outcome,
                        age_s=age,
                        endpoint=e,
                        model=model,
                        selection=cfg.selection,
                        available=0 if blocked else idle,
                        gpu_placement=placement,
                        brokers=states.get(e, {}),
                        admission=state,
                        queued=queued[w],
                        wait=wait,
                    )
                )
    return result


def model_inventory(conn, settings, spaces, models, start, end, workspace):
    """Configured routes and independent work, test and catalog signals. No live probes."""
    checks = {
        endpoint: (at, "partial" if issue == "missing_models" else status)
        for endpoint, at, status, issue in conn.execute(
            """
            SELECT target,occurred_at,outcome,issue FROM (
                SELECT target,occurred_at,outcome,issue,
                       ROW_NUMBER() OVER (PARTITION BY target ORDER BY occurred_at DESC,
                                          id DESC) AS position
                FROM remote_audit WHERE action='catalog_probe' AND client_id='relay'
                  AND occurred_at BETWEEN ? AND ?
            ) ranked WHERE position=1
            """,
            (start, end),
        )
    }
    # Keep test jobs out of work timestamps, even when viewing all activity.
    history = defaultdict(dict)
    for w, endpoint, model, inferred, tested, passed in conn.execute(
        """
        WITH attempts AS (
            SELECT workspace,endpoint,model,status,finished_at,
                CASE WHEN json_extract(request, '$.evaluation') IS NOT NULL THEN 'test'
                     ELSE json_extract(request, '$.purpose') END AS purpose,
                CASE WHEN status='succeeded' OR json_array_length(checks)
                          +json_array_length(protected_checks)>0
                     OR CAST(json_extract(routing, '$.inference_completed') AS TEXT)
                          IN ('1','true') THEN 1 ELSE 0 END AS completed
            FROM jobs WHERE submitted_at BETWEEN ? AND ? AND (?='' OR workspace=?)
                AND status IN ('succeeded','failed') AND mode<>'combine'
                AND CAST(json_extract(usage, '$.requests') AS INTEGER)>0
        )
        SELECT workspace,endpoint,model,
               MAX(CASE WHEN purpose='work' AND completed=1 THEN finished_at END),
               MAX(CASE WHEN purpose='test' THEN finished_at END),
               MAX(CASE WHEN purpose='test' AND status='succeeded' THEN finished_at END)
        FROM attempts GROUP BY 1,2,3
        """,
        (start, end, workspace, workspace),
    ):
        if w not in spaces:
            continue
        item = history[endpoint, model]
        if inferred is not None:
            item["inferred_at"] = max(inferred, item.get("inferred_at", 0))
        if tested is not None and tested > item.get("tested_at", 0):
            item.update(tested_at=tested, test_passed=tested == passed)

    catalog = []
    for name, cfg in settings.endpoints.items():
        granted = [w for w in spaces if name in settings.workspaces[w].endpoints]
        overflow = [
            w
            for w in spaces
            if (policy := settings.workspaces[w].overflow) and policy.endpoint == name
        ]
        checked, outcome = checks.get(name, (None, None))
        for model in cfg.models:
            scopes = granted + [
                w for w in overflow if model in settings.workspaces[w].overflow.models
            ]
            if workspace and not scopes:
                continue
            catalog.append(
                dict(
                    endpoint=name,
                    model=model,
                    provider=cfg.provider or name,
                    workspaces=sorted(scopes),
                    public_only=cfg.public_only,
                    local=cfg.local,
                    billing=cfg.billing,
                    selection=cfg.selection,
                    require_model_pin=cfg.require_model_pin,
                    jobs=models.get((name, model), {}).get("jobs", 0),
                    checked_at=checked,
                    check_outcome=outcome,
                    **history.get((name, model), {}),
                )
            )
    return catalog


def queue_details(conn, settings, args, spaces, end):
    """Report observable constraints without returning request text, IDs or resource names."""
    active = Counter()
    running = Counter()
    for w, e, n in conn.execute(
        "SELECT workspace,endpoint,COUNT(*) FROM jobs WHERE status='running' GROUP BY 1,2"
    ):
        active[e] += n
        running[w] += n
    held = admission.reserved(conn, settings)
    states = brokers.snapshot(settings, Path(settings.state_dir))
    unavailable = brokers.unavailable(states)
    limit = settings.global_max_active or settings.max_active
    query = """
        WITH waiting AS (
            SELECT workspace,submitted_at,
                json_extract(request,'$.endpoint') AS pin,
                json_extract(request,'$.model') AS choice,
                CASE WHEN json_extract(request,'$.evaluation') IS NOT NULL
                    OR json_extract(request,'$.purpose')='test' THEN 'test'
                    WHEN json_extract(request,'$.purpose')='work' THEN 'work'
                    ELSE 'unknown' END AS purpose
            FROM jobs WHERE status='queued' AND submitted_at BETWEEN ? AND ?
        )
        SELECT workspace,pin,choice,MIN(submitted_at),COUNT(*) FROM waiting
        WHERE (?='all' OR purpose=?) AND (?='' OR workspace=?) GROUP BY 1,2,3
        ORDER BY MIN(submitted_at)
    """
    result = []
    for w, e, m, at, n in conn.execute(query, args[2:]):
        if w not in spaces:
            continue
        ws = settings.workspaces[w]
        cfg = settings.endpoints.get(e) if e in ws.endpoints else None
        if sum(active.values()) >= limit:
            reason = "global_capacity"
        elif ws.budget.max_concurrent and running[w] >= ws.budget.max_concurrent:
            reason = "workspace_capacity"
        elif cfg and active[e] >= cfg.capacity:
            reason = "endpoint_capacity"
        elif (
            cfg
            and cfg.pool
            and sum(active[k] for k, v in settings.endpoints.items() if v.pool == cfg.pool)
            >= settings.pools[cfg.pool].capacity
        ):
            reason = "pool_capacity"
        elif cfg and e in unavailable:
            reason = "broker_unavailable"
        elif cfg and not held.isdisjoint(cfg.gpu_resources):
            reason = "gpu_conflict"
        elif (
            cfg
            and admission.placement(cfg, held, states.get(e, {}), allow_isolated=False) == "blocked"
        ):
            reason = "gpu_admission"
        elif e or m:
            reason = "pinned_route_pending"
        else:
            reason = "awaiting_dispatch"
        model = m if any(m in settings.endpoints[k].models for k in ws.endpoints) else None
        result.append(
            dict(
                workspace=w,
                endpoint=e if cfg else None,
                model=model,
                oldest_s=max(0, round(end - at, 1)),
                count=n,
                reason=reason,
            )
        )
    return result
