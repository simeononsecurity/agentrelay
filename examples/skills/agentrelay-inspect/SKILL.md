---
name: agentrelay-inspect
description: Inspect an approved repository revision through AgentRelay MCP for a bounded code question. Use for read-only analysis and independent test planning.
---

# Inspect a repository

Use the client's advertised MCP names. Read `list_allowed_workspaces` and `list_inference_models`. Verify the intended checkout, commit and visible paths. For a temporary checkout verify `get_repository_grant`, scope and expiry, then pass `grant_id`. Stop repository inspection on a mismatch. For an independent test plan based solely on sanitized inputs, use an approved text workspace instead.

Call `recommend_delegation` with the repository workspace and `category="coding"`. Omit profile and tool for ordinary inspection. Check context, budget, health and permission to send the source. Keep a required reviewer model scoped to its own assignment. Never replace a required model silently.

Example arguments for `submit_workspace_job` follow. Replace the sample workspace, question, client label and opaque ID. Keep the ID for retries.

```json
{
  "workspace": "demo",
  "mode": "inspect",
  "task": "Trace validation in src/app.py. Cite the branch and identify one missing boundary test.",
  "purpose": "work",
  "orchestrator": "codex",
  "request_id": "w-3b01ec8771c3"
}
```

Recover a lost response with `find_submission`. Track the ID with `get_job_status`. Compare the returned commit and cited lines with the intended revision. Distinguish a suggested test from a passing check. Report job ID, model, evidence and limits. Inspection gives no authority to edit or publish.
