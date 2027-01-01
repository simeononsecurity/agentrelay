"""Optional operator view. Never construct Store or run queue maintenance here."""

import asyncio
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import get_args
from urllib.parse import parse_qs

import uvicorn
from starlette.responses import JSONResponse, Response

from . import __version__, insights, skill_metrics, tool_access
from .config import TokenRates
from .delegation import skip_counts
from .domain import RelayError, Status
from .postgres import Postgres
from .store import SCHEMA_VERSION

WEB = Path(__file__).with_name("web")
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/app.css": ("app.css", "text/css"),
}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; img-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'",
}


@contextmanager
def reader(settings, postgres):
    if postgres:
        with postgres.connect() as conn:
            conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row = conn.execute(
                "SELECT version FROM agentrelay_schema_version WHERE singleton=1"
            ).fetchone()
            if not row or row[0] != SCHEMA_VERSION:
                raise RelayError("start an updated worker before the dashboard")
            yield conn
    else:
        folder = Path(settings.state_dir).resolve()
        if folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
            raise RelayError("dashboard requires a private state directory")
        uri = (folder / "jobs.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            # Some Python SQLite builds omit the optional math extension.
            conn.create_function("floor", 1, int)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise RelayError("start an updated worker before the dashboard")
            yield conn


# Only bounded dimensions and sums cross the database boundary. Never return job rows.
METRICS = """
WITH facts AS (
    SELECT workspace, endpoint, model, status,
        CAST(FLOOR((submitted_at-?)/?) AS INTEGER) AS bucket,
        CASE WHEN json_extract(request, '$.evaluation') IS NOT NULL
              OR json_extract(request, '$.purpose')='test' THEN 'test'
             WHEN json_extract(request, '$.purpose')='work' THEN 'work'
             ELSE 'unknown' END AS purpose,
        CAST(json_extract(usage, '$.input_tokens') AS BIGINT) AS incoming,
        CAST(json_extract(usage, '$.output_tokens') AS BIGINT) AS outgoing,
        json_extract(routing, '$.pricing.input_micros_per_million') AS price_in,
        json_extract(routing, '$.pricing.output_micros_per_million') AS price_out,
        json_extract(routing, '$.pricing.reference.input_micros_per_million') AS ref_in,
        json_extract(routing, '$.pricing.reference.output_micros_per_million') AS ref_out,
        finished_at-started_at AS runtime
    FROM jobs WHERE submitted_at BETWEEN ? AND ? AND mode<>'combine'
)
SELECT workspace,endpoint,model,status,bucket,purpose,
       price_in,price_out,ref_in,ref_out,
       COUNT(*),SUM(incoming),SUM(outgoing),COUNT(incoming+outgoing),SUM(runtime),COUNT(runtime)
FROM facts WHERE (?='all' OR purpose=?) AND (?='' OR workspace=?)
GROUP BY 1,2,3,4,5,6,7,8,9,10,(incoming IS NULL OR outgoing IS NULL)
"""


def estimate(a, b, inputs, outputs):
    if a is None or b is None:
        return None
    return TokenRates(input_micros_per_million=int(a), output_micros_per_million=int(b)).estimate(
        inputs, outputs
    )


def snapshot(settings, postgres, days=7, purpose="all", workspace="", *, now=None):
    end = time.time() if now is None else now
    start = end - days * 86400
    step = 3600 if days == 1 else 86400
    series = [Counter() for _ in range(days * 86400 // step)]
    spaces = {w: Counter() for w in settings.workspaces if not workspace or workspace == w}
    models = {}
    live = Counter()
    total = Counter(jobs=0, work=0, test=0, unknown=0, failed=0, succeeded=0, queued=0, running=0)
    errors = Counter()
    tools = []
    skips = {}
    with reader(settings, postgres) as conn:
        for row in conn.execute(
            METRICS, (start, step, start, end, purpose, purpose, workspace, workspace)
        ):
            (
                name,
                endpoint,
                model,
                status,
                index,
                group,
                pi,
                po,
                ri,
                ro,
                n,
                inputs,
                outputs,
                known,
                seconds,
                timed,
            ) = row
            if name not in spaces or status not in get_args(Status):
                continue
            if status in ("queued", "running"):
                live[name, endpoint, model, status] += n
            counts = Counter(
                jobs=n,
                seconds=float(seconds or 0),
                timed=timed,
                tokens=int(inputs or 0) + int(outputs or 0),
                known=known,
            )
            counts[status] += n
            counts[group] += n
            if known == n:
                cost = estimate(pi, po, inputs, outputs)
                reference = estimate(ri, ro, inputs, outputs)
                if cost is not None:
                    counts.update(cost=cost, priced=n)
                    if reference is not None:
                        counts.update(savings=reference - cost, compared=n)
            total.update(counts)
            spaces[name].update(counts)
            series[min(index, len(series) - 1)].update(counts)
            if endpoint and model:
                models.setdefault((endpoint, model), Counter()).update(counts)
        args = (start, step, start, end, purpose, purpose, workspace, workspace)
        diagnostics = insights.breakdown(conn, args, spaces, series, total)
        for failure in diagnostics["failures"]:
            errors[failure["cause"]] += failure["count"]
        diagnostics["skills"] = skill_metrics.summary(conn, args, spaces)
        diagnostics["catalog"] = insights.model_inventory(
            conn, settings, spaces, models, start, end, workspace
        )
        diagnostics["endpoints"] = {
            "configured": len(settings.endpoints),
            "limit": settings.endpoint_limit,
        }
        diagnostics["capacity"] = insights.capacity(conn, settings, spaces, end)
        diagnostics["queue_details"] = insights.queue_details(conn, settings, args, spaces, end)
        for name, counts in spaces.items():
            if purpose in ("all", "work"):
                for reason, caller, count in skip_counts(conn, name, start, end):
                    skips.setdefault(reason, Counter())[caller] += count
                    counts["skips"] += count
                total["skips"] += counts["skips"]
            policy = settings.workspaces[name].mcp
            if policy:
                aliases = {a for values in policy.profiles.values() for a in values}
                rows = tool_access.health_rows(
                    conn, name, start, end, operator=True, purpose=purpose
                )
                for row in rows:
                    for target in (total, counts):
                        target["retrievals"] += row[3]
                        target["retrieved"] += row[3] if row[1] == "succeeded" else 0
                for t in tool_access.summarize_health(aliases, rows):
                    t.empty_pause_until, t.circuit_open_until = tool_access.pauses(
                        conn, settings.mcp_tools[t.tool], name, t.tool, end, operator=True
                    )
                    tools.append(dict(workspace=name, **t.model_dump()))
    return dict(
        **diagnostics,
        version=__version__,
        at=end,
        step=step,
        workspaces=sorted(settings.workspaces),
        total=total,
        series=series,
        errors=errors,
        live=[
            dict(workspace=w, endpoint=e, model=m, status=s, count=n)
            for (w, e, m, s), n in live.items()
        ],
        tools=tools,
        skip_breakdown=skips,
        spaces=[dict(name=k, **v) for k, v in spaces.items()],
        models=[dict(name=m, endpoint=e, **v) for (e, m), v in models.items()],
    )


def application(settings, postgres, port):
    authorities = {f"127.0.0.1:{port}", f"localhost:{port}"}
    assets = {path: ((WEB / file).read_bytes(), mime) for path, (file, mime) in ASSETS.items()}
    gate = asyncio.Lock()

    async def app(scope, receive, send):
        headers = scope["headers"]
        host = [v.decode("latin1") for k, v in headers if k == b"host"]
        denied = (
            len(host) != 1
            or host[0] not in authorities
            or any(
                (k == b"origin" and v.decode("latin1") != "http://" + host[0])
                or (k == b"sec-fetch-site" and v not in (b"none", b"same-origin"))
                for k, v in headers
            )
        )
        path = scope["path"]
        if denied:
            response = Response(status_code=403, headers=HEADERS)
        elif scope["method"] != "GET":
            response = Response(status_code=405, headers={**HEADERS, "Allow": "GET"})
        elif path in assets:
            data, mime = assets[path]
            response = Response(data, media_type=mime, headers=HEADERS)
        elif path == "/favicon.ico":
            response = Response(status_code=204, headers=HEADERS)
        elif path == "/metrics":
            try:
                q = parse_qs(
                    scope["query_string"].decode("ascii"),
                    strict_parsing=True,
                    max_num_fields=3,
                    keep_blank_values=True,
                )
                days = int(q.get("days", ["7"])[0])
                purpose = q.get("purpose", ["all"])[0]
                workspace = q.get("workspace", [""])[0]
                if (
                    q.keys() - {"days", "purpose", "workspace"}
                    or any(len(v) != 1 for v in q.values())
                    or days not in (1, 7, 30)
                    or purpose not in ("all", "test", "work", "unknown")
                    or workspace
                    and workspace not in settings.workspaces
                ):
                    raise ValueError
            except ValueError:
                response = Response(status_code=400, headers=HEADERS)
            else:
                try:
                    async with gate:
                        report = await asyncio.to_thread(
                            snapshot, settings, postgres, days, purpose, workspace
                        )
                    response = JSONResponse(report, headers=HEADERS)
                except (OSError, sqlite3.Error, RelayError, ValueError, TimeoutError):
                    response = Response(status_code=503, headers=HEADERS)
        else:
            response = Response(status_code=404, headers=HEADERS)
        await response(scope, receive, send)

    return app


def serve(settings, dsn, port):
    if not 1024 <= port <= 65535:
        raise RelayError("choose a dashboard port between 1024 and 65535")
    with closing(Postgres(dsn)) if dsn else nullcontext() as postgres:
        with reader(settings, postgres):
            pass
        print(f"Read-only operator dashboard http://127.0.0.1:{port}/", flush=True)
        uvicorn.run(
            application(settings, postgres, port),
            host="127.0.0.1",
            port=port,
            access_log=False,
            server_header=False,
            proxy_headers=False,
            lifespan="off",
            ws="none",
            limit_concurrency=16,
        )
