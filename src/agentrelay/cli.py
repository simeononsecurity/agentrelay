import argparse
import asyncio
import json
import logging
import os
import signal
import sqlite3
import sys
import tomllib
from pathlib import Path

from pydantic import ValidationError

from . import grants, skill_files
from .batches import BatchRequest, BatchService
from .config import load_settings
from .controls import budget_status
from .delegation import delegation_report
from .domain import JobRequest, RelayError
from .evidence import evaluation_report, submit_evaluation
from .mcp_server import create_server
from .remote import audit_history, run_remote
from .retention import expire_payloads
from .scorecards import scorecards
from .service import Relay
from .store import Store
from .worker import Worker


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local-first MCP model delegation")
    parser.add_argument("--config", type=Path, default=Path("agentrelay.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    for command, transport in (("mcp", "stdio"), ("mcp-http", "authenticated Streamable HTTP")):
        listener = commands.add_parser(command, help=f"serve MCP over {transport}")
        listener.add_argument(
            "--canonical-only", action="store_true", help="omit compatibility tool aliases"
        )
    commands.add_parser("mcp-skills", help="serve published skill resources over modern stdio")
    init = commands.add_parser("skill-init", help="create a private instruction-only skill")
    init.add_argument("name")
    init.add_argument("--directory", type=Path)
    commands.add_parser("check-skills", help="validate grants and show loaded skill versions")
    for cmd in ("skill-import", "skill-sync", "skill-history", "skill-rollback"):
        sub = commands.add_parser(cmd, help="manage a configured private instruction bundle")
        sub.add_argument("source")
        if cmd == "skill-rollback":
            sub.add_argument("digest")
        elif cmd != "skill-history":
            sub.add_argument("--apply", metavar="REVIEWED_SHA256", help="omit to preview only")
    grade = commands.add_parser("skill-score", help="record matched operator ratings for two tests")
    grade.add_argument("baseline")
    grade.add_argument("candidate")
    grade.add_argument("--baseline-score", type=int, required=True)
    grade.add_argument("--score", type=int, required=True)
    grant = commands.add_parser("grant-repository", help="replace a temporary inspection grant")
    grant.add_argument("workspace")
    grant.add_argument("root", type=Path)
    grant.add_argument("--minutes", type=int, default=30)
    revoke = commands.add_parser("revoke-repository", help="revoke a temporary inspection grant")
    revoke.add_argument("workspace")
    commands.add_parser("expire-payloads", help="run configured retention now")
    commands.add_parser("worker", help="dispatch queued jobs")
    dashboard = commands.add_parser("dashboard", help="serve the read-only local dashboard")
    dashboard.add_argument("--port", type=int, default=8766)
    sync = commands.add_parser("sync-snapshot", help="refresh a dedicated read-only Git snapshot")
    sync.add_argument("workspace")
    sync.add_argument("--source", type=Path, required=True)
    sync.add_argument("--branch", required=True)
    sync.add_argument("--interval", type=int, default=0, help="poll every N seconds, 0 runs once")
    probe = commands.add_parser("check", help="probe configured model catalogs")
    probe.add_argument("--endpoint")
    monitor = commands.add_parser("monitor", help="follow recent jobs in the terminal")
    monitor.add_argument("--once", action="store_true")
    monitor.add_argument("--interval", type=float, default=3)
    submit = commands.add_parser("submit", help="queue a task and print the job as JSON")
    submit.add_argument("task", help="task text, or - to read stdin")
    submit.add_argument("--workspace")
    submit.add_argument("--grant-id")
    submit.add_argument("--runner", choices=["builtin", "opencode"], default="builtin")
    submit.add_argument("--mode", choices=["complete", "inspect", "propose"], default="inspect")
    submit.add_argument("--endpoint")
    submit.add_argument("--model")
    submit.add_argument("--request-id")
    submit.add_argument("--purpose", choices=["work", "test"], default="work")
    report = commands.add_parser("delegation-report", help="count work, tests and reported skips")
    report.add_argument("workspace")
    report.add_argument("--days", type=int, default=1)
    batch = commands.add_parser("batch-submit", help="queue a batch from a JSON file or stdin")
    batch.add_argument("request", help="path to JSON, or - to read stdin")
    commands.add_parser("batch-status", help="show jobs and patch overlaps").add_argument(
        "batch_id"
    )
    scores = commands.add_parser("scorecards", help="show measured history by endpoint and model")
    scores.add_argument("--days", type=int, default=30)
    for field in ("endpoint", "model", "workspace", "before"):
        scores.add_argument(f"--{field}")
    scores.add_argument("--limit", type=int, default=50)
    combined = commands.add_parser("combine", help="queue combined patch verification")
    combined.add_argument("workspace")
    combined.add_argument("job_ids", nargs="+")
    combined.add_argument("--request-id")
    for command in ("evaluate", "evaluation-results"):
        evaluator = commands.add_parser(command)
        evaluator.add_argument("workspace")
        evaluator.add_argument("evaluation")
    commands.add_parser("budget", help="show workspace limits and UTC-day accounting").add_argument(
        "workspace",
    )
    audit = commands.add_parser("audit-history", help="show authenticated MCP audit records")
    audit.add_argument("--limit", type=int, default=50)
    audit.add_argument("--before", type=int)
    for command in ("status", "cancel", "patch"):
        commands.add_parser(command).add_argument("job_id")
    return parser.parse_args()


async def run_worker(relay: Relay) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    await Worker(relay).run(stop)


async def check(relay: Relay, endpoint: str | None) -> int:
    result = await relay.probe(endpoint)
    print(json.dumps([row.model_dump() for row in result], indent=2))
    return int(any(not row.reachable or row.missing_models for row in result))


async def monitor(relay: Relay, *, once: bool, interval: float) -> None:
    if not 0.25 <= interval <= 3600:
        raise RelayError("monitor interval must be between 0.25 and 3600 seconds")
    previous = None
    while True:
        jobs = relay.store.jobs(20, None, None).jobs
        if jobs != previous:
            print(
                "JOB ID                            STATUS       WORKSPACE        ENDPOINT",
                flush=True,
            )
            for job in jobs:
                print(
                    f"{job.id}  {job.status:11}  {job.workspace or '-':15}  {job.endpoint or '-'}",
                    flush=True,
                )
            previous = jobs
        if once:
            return
        await asyncio.sleep(interval)


def read_batch(source: str) -> BatchRequest:
    max_bytes = 3_000_000
    if source == "-":
        payload = sys.stdin.buffer.read(max_bytes + 1)
    else:
        with Path(source).open("rb") as stream:
            payload = stream.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise RelayError("batch JSON exceeds the input size limit")
    return BatchRequest.model_validate_json(payload)


def dispatch(relay: Relay, args: argparse.Namespace) -> int:
    if args.command not in {"expire-payloads", "mcp-http", "mcp", "worker"}:
        relay.sweep_retention()
    match args.command:
        case "skill-score":
            from .skill_metrics import score_pair

            score_pair(relay.store, args.baseline, args.candidate, args.baseline_score, args.score)
            print("Recorded matched skill scores.")
        case "grant-repository":
            grant = asyncio.run(grants.issue(relay, args.workspace, args.root, args.minutes))
            print(grant.model_dump_json(indent=2))
        case "revoke-repository":
            grants.revoke(relay, args.workspace)
        case "expire-payloads":
            print(json.dumps({"expired": expire_payloads(relay.store, relay.settings)}))
        case "mcp":
            create_server(relay, canonical_only=args.canonical_only).run(transport="stdio")
        case "mcp-http":
            if relay.settings.remote is None:
                raise RelayError("configure [remote] before starting Streamable HTTP")
            server = create_server(relay, remote=True, canonical_only=args.canonical_only)
            run_remote(server, relay.settings.remote, relay.store, settings=relay.settings)
        case "worker":
            asyncio.run(run_worker(relay))
        case "check":
            return asyncio.run(check(relay, args.endpoint))
        case "monitor":
            asyncio.run(monitor(relay, once=args.once, interval=args.interval))
        case "submit":
            task = sys.stdin.read(16_001) if args.task == "-" else args.task
            request = JobRequest(
                task=task,
                mode=args.mode,
                workspace=args.workspace,
                runner=args.runner,
                grant_id=args.grant_id,
                model=args.model,
                endpoint=args.endpoint,
                request_id=args.request_id,
                purpose=args.purpose,
            )
            print(asyncio.run(relay.submit(request)).model_dump_json(indent=2))
        case "batch-submit":
            request = read_batch(args.request)
            print(asyncio.run(BatchService(relay).submit(request)).model_dump_json(indent=2))
        case "batch-status":
            print(BatchService(relay).status(args.batch_id).model_dump_json(indent=2))
        case "scorecards":
            report = scorecards(
                relay.store,
                days=args.days,
                endpoint=args.endpoint,
                model=args.model,
                workspace=args.workspace,
                limit=args.limit,
                before=args.before,
            )
            print(report.model_dump_json(indent=2))
        case "combine":
            job = relay.submit_combination(args.workspace, args.job_ids, args.request_id)
            print(job.model_dump_json(indent=2))
        case "evaluate":
            report = asyncio.run(submit_evaluation(relay, args.workspace, args.evaluation))
            print(report.model_dump_json(indent=2))
        case "evaluation-results":
            report = asyncio.run(evaluation_report(relay, args.workspace, args.evaluation))
            print(report.model_dump_json(indent=2))
        case "budget":
            config = relay.settings.workspaces.get(args.workspace)
            if config is None:
                raise RelayError("unknown workspace")
            report = budget_status(relay.store, args.workspace, config.budget)
            print(report.model_dump_json(indent=2))
        case "delegation-report":
            if args.workspace not in relay.settings.workspaces:
                raise RelayError("unknown workspace")
            print(
                delegation_report(relay.store, args.workspace, args.days).model_dump_json(indent=2)
            )
        case "audit-history":
            audit = audit_history(relay.store, args.limit, args.before)
            print(audit.model_dump_json(indent=2))
        case "status":
            print(relay.store.job(args.job_id).model_dump_json(indent=2))
        case "cancel":
            print(relay.store.cancel(args.job_id).model_dump_json(indent=2))
        case "patch":
            sys.stdout.write(relay.store.get_patch(args.job_id).patch)
    return 0


def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    store = None
    try:
        if args.command in {"skill-import", "skill-sync", "skill-history", "skill-rollback"}:
            from . import skill_sync

            try:
                skill_sync.run(args)
            except (ValidationError, tomllib.TOMLDecodeError):
                raise
            except ValueError as exc:
                raise RelayError(str(exc)) from None
            raise SystemExit(0)
        if args.command == "skill-init":
            try:
                path = skill_files.scaffold(
                    args.directory or args.config.parent / "skills", args.name
                )
            except ValueError as exc:
                raise RelayError(str(exc)) from None
            print(
                f"Created {path}. Edit SKILL.md, set skills_dir and grant {args.name} to a profile."
            )
            raise SystemExit(0)
        settings = load_settings(args.config)
        if args.command == "mcp-skills":
            from .skill_extension import serve_stdio

            serve_stdio(settings, sys.stdin.buffer, sys.stdout.buffer)
            raise SystemExit(0)
        if args.command == "check-skills":
            if not any(ws.skills for ws in settings.workspaces.values()):
                print("No worker skills granted.")
            for name, ws in settings.workspaces.items():
                for skill, digest in ws.published_skills.items():
                    state = (
                        "published"
                        if digest == settings.skill(skill).version
                        else "withheld (version changed)"
                    )
                    print(name, skill, state)
                for profile, granted in ws.skills.items():
                    for skill in granted:
                        print(name, profile, skill, settings.skill(skill).version)
            raise SystemExit(0)
        if args.command == "sync-snapshot":
            from .sync import follow

            asyncio.run(follow(settings, args))
            raise SystemExit(0)
        dsn = None
        if settings.postgres_dsn_env is not None:
            dsn = os.getenv(settings.postgres_dsn_env)
            if not dsn:
                raise RelayError("PostgreSQL connection environment variable is missing")
        if args.command == "dashboard":
            from .dashboard import serve

            serve(settings, dsn, args.port)
            raise SystemExit(0)
        store = Store(Path(settings.state_dir), postgres_dsn=dsn)
        relay = Relay(settings, store)
        status = dispatch(relay, args)
    except ValidationError as error:
        # Keep submitted text, environment values and raw configuration out of diagnostics.
        for issue in error.errors(include_input=False, include_context=False, include_url=False):
            location = ".".join(map(str, issue["loc"])) or "settings or job"
            print(f"{location}: {issue['msg']}", file=sys.stderr)
        status = 2
    except RelayError as error:
        print(str(error), file=sys.stderr)
        status = 2
    except (OSError, sqlite3.Error, tomllib.TOMLDecodeError) as error:
        print(f"AgentRelay setup or storage failure ({type(error).__name__})", file=sys.stderr)
        status = 2
    except KeyboardInterrupt:
        status = 130
    finally:
        if store is not None:
            store.close()
    raise SystemExit(status)


if __name__ == "__main__":
    main()
