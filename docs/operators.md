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

Filter all panels by workspace, rolling window and job purpose. The view refreshes every 30 seconds while visible. Use the refresh button for an immediate update.

| Panel | Interpretation |
| --- | --- |
| Job activity | Submissions grouped in rolling 1-hour or 24-hour intervals ending at refresh time. Success rate divides successful jobs by successful plus failed jobs. |
| Model usage | Five busiest assigned endpoint/model pairs by job count. See Models for every route. |
| Workspaces and live queue | Jobs, running and queued counts, average runtime and reported tokens. Pending jobs have no selected model. |
| Errors and MCP health | Job failure categories and aggregate tool call outcomes. Tool events use call time. No raw errors, job IDs, prompts, responses or patches. |
| Delegation | Work jobs divided by work jobs plus reported skips. Missing skip reports inflate this figure. Tests include evaluations. Unclassified jobs stay separate. |
| Estimated cost and savings | Historical input and output rates applied to reported tokens. Savings subtract estimated cost from the configured reference on matched samples only. Negative values mean a premium. Totals group usage before rounding and may differ from per-job billing. |

Job metrics cover submissions to currently configured workspaces. They exclude unscoped jobs and combined patch checks. Missing prices and insufficient samples appear as N/A. A successful job alone does not establish correctness.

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

The worker runs each required alias once before inference using only caller-bound inputs. The aliases must be unique and within the approved tool set and call budget. Dynamic tool requests and required calls are mutually exclusive. Failure stops the job. A researcher using MCP needs a successful lookup even without a required list. Other roles retain the optional lookup warning. Empty text and common empty result containers fail required and research lookups. Verify factual support independently.

Call `get_mcp_health` with `workspace` and optional `days` for caller-visible counts, latency and the last observed outcome per granted alias. Monitoring is passive. No background requests consume quota. Authentication failures, rate limits, recognizable quota errors, timeouts and other failures are recorded as categories. Zero calls means unknown. A provider returning ordinary text for an error might evade classification. See `get_job_tool_history` for individual calls.

## Recommendations

Call `recommend_delegation` with an optional workspace and profile. No task text or inference is needed.

```json
{"category":"tools","workspace":"reference","tool":"find_manual","input_tokens":2400,"output_tokens":500}
```

- Choose `coding`, `reasoning`, `research`, `tools`, `vision` or `embeddings`. Use `tools` for delegated MCP, including research through connectors. Use `research` for native public sources.
- Each result suggests an authorized workspace, profile where applicable and automatic model route. Verify project identity before submitting. Temporary grants, explicit routes and overflow are excluded.
- Supply both token counts for estimated and reference costs in USD microdollars. Unknown values stay null. Wait estimates combine measured queue delay with a rough count of queued work and available slots. Completion estimates add typical successful runtime. Estimates reserve no capacity. The worker checks current credentials, budgets and cooldowns at dispatch.
- The scheduler already uses endpoint and shared pool capacity. To opt a workspace into adaptive routing, add `adaptive_min_samples = 5` directly under its workspace table. Valid thresholds range from 3 to 100. Configure both worker and listener identically.
- For unpinned work, prefer eligible alternatives around reported GPU contention or paused routes. Within the best available priority, compare successful completion rates only after every candidate reaches the threshold. Favor shorter successful runtimes on ties. Explicit pins and existing benchmark policies keep precedence.
- Scores use 30 days of classified work per owner, workspace, task category and model route. Tool success also requires a recorded successful lookup. Pre-upgrade jobs, tests, evaluations, cancellations and policy rejections stay out of these scores. The general endpoint scorecard still describes all traffic.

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
