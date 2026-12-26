---
name: agentrelay-audit
description: Audit AgentRelay MCP usage, skipped delegations and failures for a requested time window without submitting jobs or modifying telemetry.
---

# Audit delegation

Read `list_allowed_workspaces`. Select only authorized workspaces for this project. Record the UTC time and rolling window. For a three-day example, call `get_delegation_report` with the following arguments.

```json
{"workspace": "general", "days": 3}
```

- Separate work, tests and unclassified jobs. A submitted job outside the success count might still be running, interrupted or cancelled. Use `list_recent_jobs` with pagination and `get_job_status` for actual failures. Filter submission timestamps to the report window.
- Read `skipped_by_reason` and, when exposed, `skipped_by_orchestrator` and `skip_breakdown`. These summarize the same skips. Never add the three totals together. The workspace identifies where the client reported the skip. Never infer the underlying project or model from a reason code.
- Use `get_tool_usage_report`, `get_mcp_health` and `get_job_tool_history` to separate missing evidence from model failures. A failed lookup before inference gives no information about model quality.
- Report denominators and missing information. Client-wide discovery and probe counts repeat across workspace reports. The operator dashboard aggregates multiple clients. Keep their scopes separate.

Do not submit probes, rerun jobs or call `record_delegation_skip` to reconstruct past decisions. Keep IDs, prompts and private data out of shared summaries.
