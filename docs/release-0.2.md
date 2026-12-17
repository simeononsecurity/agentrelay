# AgentRelay 0.2.0

## Start an upgrade

Stop the old workers and MCP processes, then restart them from the new version with the same configuration. The first process upgrades the SQLite schema to version 4. Queued work survives the upgrade when its execution policy is unchanged. Back up the database before upgrading if you need to open the old release again.

## Combine patches and verify the result

Run `submit_combined_patch_verification` with `workspace`, two to twelve `job_ids`, and an optional `request_id`. The workspace must allow proposals and have protected checks. Select completed proposals from the same commit.

The worker reapplies and merges the edits in a disposable tree. Three-way merging accepts independent changes to the same file. Conflicting paths appear in `merge_conflicts` in `get_job_status`. Successful combinations store one reviewable patch and the results of rerunning protected checks against the base and candidate in separate offline containers. Use `get_job_patch` to retrieve the artifact. The worker pins source artifacts while the combined job is queued or running.

```sh
agentrelay combine demo <SOURCE_JOB_A> <SOURCE_JOB_B>
agentrelay status <COMBINED_JOB>
agentrelay patch <COMBINED_JOB> > combined.patch
```

## Route with benchmark evidence

Define a task with a trusted acceptance check. A full Git commit is optional. Omit it to collect evidence for the current HEAD. Set it to a benchmark fixture commit for comparisons across later workspace revisions.

```toml
[workspaces.demo.evaluations.validation]
task = "Correct the validation behavior in the fixture."
# commit = "<full commit SHA>"

[workspaces.demo.evidence_routing]
evaluation = "validation"
min_samples = 3
```

Evidence routing requires an immutable local image ID in `sandbox.image`, such as the value returned by `docker image inspect --format '{{.Id}}' <IMAGE>`. Run `submit_evaluation_batch` from local MCP, or `agentrelay evaluate demo validation`, to submit one job per eligible route. Review with `get_evaluation_results` or `agentrelay evaluation-results demo validation`.

Routing looks at complete, conclusive rounds from the last 30 days. All routes under comparison must reach the minimum sample count. Pass rates rank equally prioritized routes for eligible, unpinned OpenCode proposals. Explicit pins and existing capacity, priority and cooldown rules apply. Benchmark configuration, runtime image and fixture commit define the comparison.

## Workspace limits and retention

```toml
[workspaces.demo]
# ... existing workspace options
retention_days = 14

[workspaces.demo.budget]
daily_tokens = 500000
daily_spend_micros = 2000000
max_concurrent = 2

[endpoints.local.models.coder]
input_micros_per_million = 0
output_micros_per_million = 0
```

The example caps estimated daily spend at two US dollars. Use zero rates for an unbilled local route and the published model rates for a paid route. When a spend cap applies, a route needs both rates. The worker reserves tokens and estimated spend before each inference request using the request size and output limit. Provider-reported counts replace the estimates when available. Missing usage keeps the reservation. Requests count toward their admission day in UTC. Spend accounting is an estimate based on your configured rates, and the provider controls its invoice.

Retention expires stored prompts, results, patches, and check output from settled jobs. Job status, check outcomes, and retry identities stay available. The worker and MCP tool activity sweep configured workspaces, with up to 50 expirations per workspace per sweep. Use `agentrelay expire-payloads` for an immediate sweep. Backups and storage snapshots have independent retention. Use `get_workspace_budget` or `agentrelay budget demo` to inspect current limits and accounting.

## Authenticated remote MCP

Streamable HTTP is opt-in. The default listener is loopback. Use TLS on a non-loopback listener, or terminate TLS at a trusted reverse proxy in front of loopback. Set explicit `allowed_hosts` for the expected HTTP authority. Leave `allowed_origins` empty unless an approved browser origin needs access.

```toml
[remote]
host = "127.0.0.1"
port = 8765

[remote.clients.reviewer]
token_env = "AGENTRELAY_REVIEWER_TOKEN"
workspaces = ["demo"]
# can_submit = true
# can_cancel = true
```

Generate a separate random bearer token for each client and supply it through the named environment variable. Use provider API keys separately. Start `agentrelay mcp-http` and point a header-capable MCP client at `http://127.0.0.1:8765/mcp` locally or the HTTPS proxy URL. Send `Authorization: Bearer <TOKEN>`. Remote clients default to read-only workspace access. Keep workspace aliases stable across repository changes and trust boundaries. Restart the HTTP process when rotating credentials or changing ACLs.

Use `agentrelay audit-history` locally to view authorization decisions with the client, action and target. Connect a separate worker for queued jobs. Evaluation submission and workspace-less text completion use local MCP.

## MCP tool names

| Descriptive name | Existing alias |
| --- | --- |
| `list_inference_models` | `list_models` |
| `list_allowed_workspaces` | `list_workspaces` |
| `check_inference_endpoint` | `probe_endpoint` |
| `submit_workspace_job` | `run_agent` |
| `submit_text_completion` | `local_complete` |
| `get_job_status` | `job_status` |
| `wait_for_job` | `wait_job` |
| `list_recent_jobs` | `list_jobs` |
| `cancel_agent_job` | `cancel_job` |
| `get_job_patch` | `get_patch` |
| `submit_job_batch` | `submit_batch` |
| `get_job_batch_status` | `batch_status` |
| `get_endpoint_scorecards` | `endpoint_scorecards` |

New tools also include `submit_combined_patch_verification`, `submit_evaluation_batch`, `get_evaluation_results` and `get_workspace_budget`.
