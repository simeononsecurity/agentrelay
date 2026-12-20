# AgentRelay 0.5.0

| Feature | How to use |
| --- | --- |
| [Model selection](service-operations.md#choosing-a-model) | Read operator guidance and priorities. Pin both endpoint and model for a specific choice. Mark sensitive routes `explicit` to exclude them from automatic scheduling. |
| [Cost estimates](service-operations.md#model-costs) | Configure input and output rates. Compare provider fees with optional reference prices. Job status preserves rates at assignment. Unknown prices stay null. |
| [OpenRouter overflow](service-operations.md#openrouter-overflow) | Opt in per workspace with an exact model list, queue delay and spending cap. Only unpinned work with saturated primary routes qualifies. |

## Upgrade

1. Drain jobs and back up the queue and configuration. Upgrade listeners and workers together. No database migration or sandbox rebuild is required from 0.4.0.
2. Keep the existing configuration for unchanged routing. Review who sees the configured rates in model listings and job details. Set reference prices separately from budget rates.
3. Refresh your MCP client and check `list_allowed_workspaces` and `list_inference_models`. Verify rates and routing with a small inspection via `get_job_status`.

Overflow is off by default. Review external processing permissions before enabling any workspace. Use provider-side spending limits alongside the local budget.
