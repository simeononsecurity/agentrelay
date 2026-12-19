# AgentRelay 0.4.0

## What changed

| Need | Use |
| --- | --- |
| Check the workspace before dispatch | `list_allowed_workspaces` reports the visible Git revision and workspace capabilities. A missing revision returns null. Check the commit on the accepted job too. |
| Recover a submission after a disconnect | `find_submission` returns job and batch IDs without resubmitting work. |
| Follow a job through a JSON gateway | `get_job_progress` returns the same snapshot as a `watch_job` progress message. The snapshot omits prompts, results, errors, changed paths and check logs. |
| Reduce the tool list | Start either listener with `--canonical-only` for 20 tools. The default adds 13 aliases. Both modes provide display titles. |
| Match model catalogs | Probes recognize literal IDs, explicit aliases, provider-qualified names and Ollama catalogs. [Provider examples](service-operations.md#model-catalog-matching) |

## Recover a lost reply

1. Choose a unique `request_id` for each logical submission. Include the ID when submitting.
2. After a lost reply, call `find_submission` using the original identity and arguments such as `{"workspace":"demo","request_id":"review-42"}`.
3. Use `job_id` with `get_job_progress` or `batch_id` with `get_job_batch_status`. Job and batch keys are independent. Both fields might match.
4. Two nulls mean no visible match yet. For a retry, send the original submission unchanged with the same ID. A lookup never enqueues work.

Lookup covers workspace submissions with request IDs. Static tokens retain workspace access. Use OIDC for [individual ownership](service-operations.md#oidc-access-and-job-ownership).

## Upgrade

1. Drain jobs, back up the queue and upgrade the listener and workers together. This release adds no queue migration over 0.3.0.
2. Rebuild the [optional sandbox](opencode.md) with OpenCode 2.6.4 and update the configured image. Test custom commands against the updated shell and utilities.
3. Refresh your MCP client. Keep defaults for clients using old tool names. For a smaller catalog use `agentrelay mcp --canonical-only` or `agentrelay mcp-http --canonical-only`.
4. Verify approved workspaces and probe the configured endpoints. Run a small read-only task on each route to confirm inference.

The [container workflow](mcp-container.md#image-tags) now checks vulnerabilities and secrets before tagging images. See the [research and coverage limits](research-0.4.md).
