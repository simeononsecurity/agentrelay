# AgentRelay 0.8.0

| Feature | How to use |
| --- | --- |
| Read-only dashboard | Run `agentrelay dashboard` separately to view usage, successes, errors, cost estimates and the live queue. Access stays on loopback. |
| Routing advice | Call `recommend_delegation` for eligible workspaces, profiles, automatic routes, wait times and costs. Missing estimates stay null. |
| Adaptive scheduling | Set `adaptive_min_samples` per workspace to compare similar work and avoid busy routes. Test jobs stay out of task scores. |
| Required evidence | List mandatory aliases in `assignment.mcp.required`. Research jobs using MCP now fail when no lookup succeeds. |
| Tool health | Call `get_mcp_health` for observed failures, quota signals and latency without sending probes. |
| Snapshot sync | Run `sync-snapshot` to follow an approved local branch in a separate read-only workspace. |

## Upgrade

1. Drain jobs, stop old processes and back up the database and configuration. Upgrade the worker and MCP listener together. Startup migrates schema 5 to 6. Restore the backup before rolling back to 0.7.1.
2. Refresh MCP discovery. Expect 36 canonical tools and 13 compatibility aliases by default.
3. Check permissions and tool history with a test job. Dashboard, adaptive scheduling and snapshot sync stay off by default.

[Operator guide](operators.md) · [All release notes](releases.md)
