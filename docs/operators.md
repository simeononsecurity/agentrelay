# Operating AgentRelay

These commands require AgentRelay 0.8.0 or later. Drain jobs, stop old processes and back up the queue before upgrading. The worker and MCP listener upgrade database schema 5 to 6 on startup. Upgrade both together and refresh MCP discovery. Restore the backup before rolling back to 0.7.1. The dashboard never migrates storage.

## Activity dashboard

Run a separate terminal command on a trusted single-user machine with an initialized queue.

```sh
uv run agentrelay --config agentrelay.toml dashboard
```

Open [the dashboard](http://127.0.0.1:8766/). Use `--port 9000` to choose another local port. Stop with Ctrl+C. The worker and MCP server never start the dashboard. No separate frontend installation, analytics, third-party scripts or remote fonts are needed.

The dashboard binds only to IPv4 loopback. Anyone with local access sees aggregate metrics across **all owners** in the configured workspaces. This is an operator view without login. Keep the port private. Use an authenticated SSH tunnel with the same local and remote port for a trusted remote host. For PostgreSQL use the postgres extra and preferably a separate read-only database role. SQLite opens in read-only mode. PostgreSQL uses a read-only transaction.

Choose System (monitor), Light (sun) or Dark (moon) beside Refresh. System follows your device by default. Your browser saves manual choices locally when storage is available. Select System to clear the saved choice.

Filter job history by workspace, rolling window and job purpose. Capacity shows current load. The view refreshes every 30 seconds while visible. Use the refresh button for an immediate update.

| Panel | Interpretation |
| --- | --- |
| Job activity | Submissions grouped in rolling 1-hour or 24-hour intervals ending at refresh time. Success rate divides successful jobs by successful plus failed jobs. |
| Model usage | Five busiest assigned endpoint/model pairs by job count. See Models for every route. |
| Workspaces and live queue | Jobs, running and queued counts, average runtime and reported tokens. Pending jobs have no selected model. |
| Errors and MCP health | Job failure categories and aggregate tool call outcomes. Tool events use call time. No raw errors, job IDs, prompts, responses or patches. |
| Delegation | Work jobs divided by work jobs plus reported skips. Missing skip reports inflate this figure. Tests include evaluations. Unclassified jobs stay separate. |
| Estimated cost and savings | Historical input and output rates applied to reported tokens. Savings subtract estimated cost from the configured reference on matched samples only. Negative values mean a premium. Totals group usage before rounding and may differ from per-job billing. |

Job metrics cover submissions to currently configured workspaces. They exclude unscoped jobs and combined patch checks. Missing prices and insufficient samples appear as N/A. A successful job alone does not establish correctness.

### Reliability targets

| Target | Calculation |
| --- | --- |
| First attempt ≥95% | Successful without retry divided by completed or failed jobs |
| Eventual ≥99% | Successful after all attempts divided by completed or failed jobs |
| Timeouts <2% | Finished jobs with a timeout on either attempt divided by finished jobs |
| Aligned pins <10% | Pins matching the scheduler divided by unpinned and assessable pinned jobs |
| Required evidence 100% | Jobs with all required lookups verified or completion blocked, divided by jobs recording required aliases |

Use **Work only** to measure production outcomes. A matching pin is a proxy for redundancy. A different choice might reflect privacy or user intent. The comparison uses a fresh decision at claim time. The server does not know whether the orchestrator read an earlier recommendation. Explicit-only routes and linked turns stay outside this comparison. Pass the optional `orchestrator` label (`codex`, `opencode`, `hermes` or `other`) on submissions for the Clients table. Labels are self-reported and grant no access.

Errors show fixed categories and rolling trends. Retries connects each first route and cause to the final route. Reliability includes provider and model failures, and excludes policy, tool and empty evidence failures. P50, P95 and P99 use nearest-rank durations in milliseconds for recorded inference calls including errors. No backfill for missing timings. Capacity shows worker slots and lease conditions, without sending probes. Its estimate uses the workspace queue and 30-day route averages after five successful work samples. An idle slot gives no guarantee of upstream health.

## Required lookups

Use [the reference workspace example](delegated-tools.md#configure-one-lookup) with `submit_profile_job`.

```json
{
  "workspace": "reference",
  "task": "Check the reset procedure and cite the source.",
  "assignment": {
    "profile": "guide",
    "mcp": {
      "tools": ["find_manual"],
      "required": ["find_manual"],
      "inputs": {"topic": "published reset procedure"}
    }
  }
}
```

The worker runs each required alias once before inference using only caller-bound inputs. The aliases must be unique and within the approved tool set and call budget. Dynamic tool requests and required calls are mutually exclusive. Failure stops the job. A researcher using MCP needs a successful lookup even without a required list. Other roles retain the optional lookup warning. Empty text and common empty result containers count as empty evidence. Required and research jobs fail without evidence. Verify factual support independently.

Call `get_mcp_health` with `workspace` and optional `days` for caller-visible counts, latency and the last observed outcome per granted alias. Monitoring is passive. No background requests consume quota. Authentication failures, rate limits, recognizable quota errors, timeouts and other failures are recorded as categories. Zero calls means unknown. A provider returning ordinary text for an error might evade classification. See `get_job_tool_history` for individual calls.

## Recommendations

Call `recommend_delegation` with an optional workspace and profile. No task text or inference is needed.

```json
{"category":"tools","workspace":"reference","tool":"find_manual","input_tokens":2400,"output_tokens":500}
```

- Choose `coding`, `reasoning`, `research`, `tools`, `vision` or `embeddings`. Use `tools` for delegated MCP, including research through connectors. Use `research` for native public sources. For reviewer, document and analyst roles, select `reasoning` with the exact profile. Estimates reserve the configured output window when checking context fit.
- Each result suggests an authorized workspace, profile where applicable and automatic model route. Verify project identity before submitting. Temporary grants, explicit routes and overflow are excluded.
- Supply both token counts for estimated and reference costs in USD microdollars. Unknown values stay null. Wait estimates combine measured queue delay with a rough count of queued work and available slots. Completion estimates add typical successful runtime. Estimates reserve no capacity. The worker checks current credentials, budgets and cooldowns at dispatch.
- Adaptive routing defaults to five comparable samples. Set `adaptive_min_samples` from 3 to 100 in each workspace. Configure the worker and listener identically.
- For unpinned work, prefer eligible alternatives around reported GPU contention or paused routes. Within the best available priority, compare completion rates after all peers reach the threshold. Until then, prefer measured peers with at least 90% success over unknown peers. Favor shorter successful runtimes on ties. Explicit pins and existing benchmark policies keep precedence.
- Scores use 30 days of classified work per owner, workspace, task category and model route. Tool success also requires a recorded successful lookup. Pre-upgrade jobs, tests, evaluations, cancellations and policy rejections stay out of these scores. The general endpoint scorecard still describes all traffic.

## Local recovery

Automatic retries and document splitting start disabled. Set the following fields in existing tables only for verified local endpoints using the same data permissions and no per-request charges.

```toml
[endpoints.local]
# Keep existing endpoint and model settings.
timeout_s = 60
adaptive_timeout_s = 240

[workspaces.general]
# Keep existing grants and budgets.
local_recovery = ["local", "backup"]
```

- The list asserts locality and no marginal charge, including for proxies. AgentRelay rejects explicit, overflow, ungranted and positive-priced entries. Unknown prices stay unknown. Keep metered routes outside the list.
- A first HTTP 502, 503 or request timeout permits one retry for built-in work on a permitted route. The worker keeps the same job, applies at least one second of backoff, rechecks capacity and budgets and honors pins. A timeout does not guarantee upstream cancellation. Unreported usage retains its reservation. An unpinned retry prefers another listed endpoint. The original job deadline includes retry wait. Never replay a tool call, grant, proposal, test, linked turn, attachment processing, search, sandbox or partial answer.
- The worker estimates input before selection and reserves the configured output window. The estimate uses UTF-8 bytes and role overhead. Actual tokenization varies. Built-in chat checks the serialized request before each call. If no single route fits, a local reviewer or document profile with supplied text splits the data into at most eight segments and synthesizes one answer. Each segment uses its own budget reservation. The task stays intact. The turn budget includes synthesis. If synthesis cannot fit, the job fails explicitly.
- Set `adaptive_timeout_s` to allow longer calls for larger inputs, slow observed generation or a cold runtime. The endpoint ceiling and job limit still apply. Without this setting the original request timeout applies.
- Three consecutive transient work failures pause an automatic route for 120 seconds by default. Existing provider backoff settings override sample count, window and pause. An eligible request probes recovery after the pause, limited to one concurrent automatic claim. No synthetic or paid probes run. A pin keeps the requested route.
- Optionally set an absolute `capacity_file` in the endpoint GPU admission table. A local monitor supplies JSON such as `{"runtime_id":"local","state":"unleased","startup_s":45}`. Valid states are `busy`, `unleased` and `resident`. Use a private regular file owned by root or the service account, updated within 15 seconds. Stale data falls back to native lease checks. A hint never overrides a conflicting lease.

Drain prior workers before upgrading. Keep workers on the same revision. Recovery metadata lives in the existing routing field. Older workers do not enforce the retry guard.

## Snapshot sync

Create an inspection-only workspace with a new, dedicated target directory. The source must already exist locally. The command never fetches a remote, copies working-tree edits or publishes a repository.

```toml
[workspaces.manuals]
path = "./snapshots/manuals"
endpoints = ["local"]
include = ["src/*.py", "docs/*.md"]
exclude = ["src/private/*", "docs/internal/*"]
writable = false
```

```sh
mkdir -p snapshots
uv run agentrelay --config agentrelay.toml sync-snapshot manuals --source ../approved-source --branch main --interval 60
```

Omit `--interval` for one refresh. Polling accepts 15 to 86400 seconds. The command follows fast-forward changes on the exact local branch. Run under the same operator account as the worker. Use an explicitly reviewed source and include list. Wildcards also match nested paths. Filename and private-key checks offer limited protection. Review source content for secrets before granting access.

The destination stores filtered Git objects and a snapshot branch without a working-tree checkout. Each update prints the source and snapshot commits. The snapshot commit subject records the source SHA. Queued and running jobs retain their previous commit. Scope changes require a fresh destination. Older snapshots remain in the private history. Sync stops on a policy or Git error and leaves the previous snapshot available. Use a separate approval process for distributing snapshots between machines.
