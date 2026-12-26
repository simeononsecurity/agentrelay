# AgentRelay 0.11.0

See why a client skipped delegation and which orchestrator reported each decision. Skips stay separate from failed jobs.

| Change | Details |
| --- | --- |
| [Skip reporting](service-operations.md#skip-reasons-and-retries) | Distinguish an unavailable pinned model, busy capacity, missing capabilities and a connection failure. |
| [Resumed assignments](service-operations.md#skip-reasons-and-retries) | Keep the same opaque `assignment_id` across turns. A repeated report returns `recorded=false` even with a new request ID. The server scopes deduplication to the client and reporting workspace. |
| [Dashboard](operators.md#activity-dashboard) | Open **Skips** under All jobs or Work only. Compare totals and shares by reason and orchestrator. Older reports appear under Unclassified. |
| [Client instructions](../examples/AGENTS.md) | Adapt the sample policy and [four skills](../examples/skills) for text analysis, repository inspection, sourced research and delegation audits. |

Existing clients still use `request_id`. New clients optionally send `assignment_id` and `orchestrator`. The reporting tool returns counts in `skipped_by_reason`, `skipped_by_orchestrator` and `skip_breakdown`. These views summarize the same events. Orchestrator labels come from clients and grant no access.

## Upgrade

1. Drain the queue and stop old listeners, workers and dashboards. Back up configuration and the database using a consistent database snapshot.
2. Install matching builds. Start the worker first. Startup migrates SQLite or PostgreSQL schema 5 or 6 to **schema 7**. The dashboard never performs migrations.
3. Start the listener and dashboard. Refresh MCP tool discovery. Verify readiness and compare prior skip totals. Strict response validators should accept the additional report fields.
4. To roll back, stop the new services and restore the pre-upgrade snapshot and matching configuration before restarting the older build. Reconcile any subsequent jobs first.

[All release notes](releases.md)
