---
name: agentrelay-analyze
description: Delegate a self-contained question, validation plan or summary through AgentRelay MCP using sanitized text. Use when no repository, file or downstream lookup is needed.
---

# Delegate a text assignment

Call `list_allowed_workspaces` and `list_inference_models`. Select an authorized text-only workspace and a route permitted to process the supplied material. Remove private identifiers and credentials. If the task requires unavailable files or sources, report the gap.

Call `recommend_delegation` with `category="reasoning"`, workspace and estimated input and output tokens. Check context, availability and budget. Prefer automatic routing within approved limits. A model requirement for another reviewer does not restrict independent analysis. Preserve any pin on this assignment.

Example for `submit_text_completion` follows. Substitute the current workspace, client label, task and a new opaque request ID. Keep the ID unchanged for retries.

```json
{
  "workspace": "general",
  "task": "A booking accepts 1 through 8 guests inclusive. Give four boundary tests with expected outcomes.",
  "purpose": "work",
  "orchestrator": "codex",
  "request_id": "w-b67564801fd4"
}
```

For a connectivity check use `purpose="test"` and a fresh `test-` ID. After a lost response use `find_submission` before retrying. Follow `get_job_status` until completion. Check the answer against the provided facts. Report the job ID, model and verified result. A test plan alone gives no execution evidence.
