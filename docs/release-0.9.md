# AgentRelay 0.9.0

AgentRelay now uses recent work outcomes to choose between eligible routes. The optional dashboard separates first-attempt success from jobs recovered on retry.

| Change | Behavior |
| --- | --- |
| [Adaptive routing](operators.md#recommendations) | Five comparable samples by default. Tests and empty evidence stay out of task scores. Unpinned work avoids routes with repeated transient failures. |
| [Local recovery](operators.md#local-recovery) | Opt in per workspace to one bounded retry on HTTP 502, 503 or request timeout. Eligible document and review jobs split oversized inputs within turn and budget limits. |
| Context and timeouts | Check estimated context before dispatch. Set an optional timeout ceiling for slow or cold endpoints. |
| [Dashboard](operators.md#reliability-targets) | Track retry outcomes, latency percentiles, capacity, failure trends, required evidence and optional client labels. |

## Upgrade

1. Drain running and queued jobs, stop old processes and back up configuration and storage. Version 0.8.x uses the same database schema. For older versions, follow the [0.8.0 upgrade steps](release-0.8.md#upgrade) first.
2. Install 0.9.0 across workers, MCP listeners and dashboards. Avoid mixed worker versions. Older workers lack the retry guard.
3. Restart services and refresh MCP tool discovery. Review new failure categories and route reasons in strict clients. Pass the optional orchestrator label on submissions to separate client statistics.
4. Keep local recovery disabled until you verify matching permissions, locality and zero marginal cost for every listed endpoint. Existing timeout limits stay fixed unless you configure an adaptive ceiling.

[All release notes](releases.md)
