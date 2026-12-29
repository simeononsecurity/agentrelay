# Monitor and scale AgentRelay

## Listener health and readiness

Probe the authenticated HTTP server with `GET` or `HEAD`. Use the same Host authority as the MCP listener. Probe responses omit job details and require no bearer token.

| Endpoint | HTTP 200 | HTTP 503 |
|---|---|---|
| `/livez` | The HTTP listener responds. | |
| `/readyz` | The database responds, a worker heartbeat is recent, and the oldest queued job is within the age limit. | One of the readiness checks failed. Check the returned booleans. |

```toml
[remote]
worker_timeout_s = 20
ready_max_queue_age_s = 300
```

Workers publish a heartbeat every five seconds. A queue becomes unready when its oldest waiting job exceeds the configured age. An empty queue still needs a recent heartbeat.

## Text-only delegation

For specialized roles, follow the [profile and session guide](profiles.md).
Plain text completions keep the following restrictions even with profiles enabled.

Use an opt-in workspace for reasoning, summarizing supplied research and
reviewing sanitized excerpts. No checkout, files, shell, browsing, patches,
OpenCode, benchmarks or automatic overflow are available. The model provider
receives the supplied text. Choose approved endpoints and omit sensitive data.

```toml
[workspaces.general]
text_only = true
endpoints = ["local"]
retention_days = 1

[workspaces.general.budget]
daily_tokens = 250000
max_concurrent = 1

[remote.clients.reviewer]
token_env = "REVIEWER_TOKEN"
workspaces = ["general"]
can_submit = true
```

Grant the named workspace and submit rights only to intended clients or OIDC
subjects. Remote text jobs belong to the authenticated client or subject. Users
sharing one gateway credential share its identity. Repository permissions stay
unchanged. The workspace budget is shared. Retention expires stored prompts and
results after the configured period, excluding external logs and backups.

1. Check `list_allowed_workspaces` for `text_only=true` and a null commit.
   Match allowed endpoints against `list_inference_models`.
2. Call `submit_text_completion` with `workspace`, sanitized `task` and an opaque
   stable `request_id`. Omit the workspace remotely only if exactly one text
   workspace is permitted. Local stdio keeps workspace-free completion.
3. Use `find_submission` to recover an ID and `get_job_status` for the result.
   Check claims against the supplied sources.

## Delegation reports

- Mark validation jobs and batches with `purpose="test"` or an MCP request ID
  starting with `test-`. Other submissions default to `work`. Benchmarks count
  as tests. Combined patch checks do not invoke models and are excluded.
- Call `record_delegation_skip` for a definitive decision to skip a distinct assignment.
  Use an authorized reporting workspace. For missing checkouts, use an approved text workspace.
  Do not report queued jobs, failed jobs, uncertain submissions or successful redirects as skips.
- Recent job summaries include the profile and parent job ID. Retention strips
  parent links and supplied evidence while preserving profile names for counts.
  The `work_by_profile` and `tests_by_profile` fields omit plain text jobs.
- Call `get_delegation_report` with `workspace` and `days` (1 to 365, default 1).
  Count individual submitted jobs, including batch members, once per rolling
  window. Older unlabeled jobs are unclassified. Jobs follow normal visibility.
  Skip counts belong to the caller. Probe and lookup counts are client-wide.
  The local command `agentrelay delegation-report general --days 7` aggregates
  across clients.

### Skip reasons and retries

| Reason | When to report |
| --- | --- |
| `pin_unavailable` | A required model is absent from the authorized catalog. Keep independent assignments eligible. |
| `capacity_busy` | All suitable routes are busy and waiting is unsuitable. |
| `capability_missing` | No approved route supports the required context size, modality or tool. |
| `connectivity_failure` | A connection problem prevented delegation. Report after reconnecting only if the task stayed skipped. |
| `workspace_mismatch`, `privacy_restriction`, `budget_limit` | A checkout, data boundary or budget prevents delegation. |
| `no_independent_task`, `requires_direct_access`, `user_requested_solo` | Work belongs with the coordinator. |
| `no_suitable_model`, `service_unavailable` | Broader route or service constraints. Older servers accept these for the first three reasons and connectivity, respectively. |

Example arguments for `record_delegation_skip` follow. Generate your own opaque IDs. Do not send project names, prompts, model IDs or private identifiers.

```json
{
  "workspace": "general",
  "reason": "pin_unavailable",
  "orchestrator": "codex",
  "assignment_id": "a-68c44f0d7b23",
  "request_id": "r-210bd4a8f3cb"
}
```

Keep the same assignment ID, reporting workspace and receipt across handoffs and resumed turns. Reuse the request ID for transport retries. A resumed client with a new request ID and the original assignment ID receives `recorded=false`. A conflicting reason or explicit orchestrator raises an error. A new assignment needs a new ID even when the reason matches. Without `assignment_id`, the server uses `request_id`. Older servers accept only workspace, reason and request ID. Use the stable assignment ID as the request ID across versions.

The audit stores digests scoped to the authenticated client and workspace. The optional orchestrator is a label, never a permission boundary. Choose `codex`, `opencode`, `hermes` or `other`. Missing labels appear as `unclassified`. In `get_delegation_report`, `skipped_by_reason` and `skipped_by_orchestrator` are totals for the same events. Read `skip_breakdown[reason][orchestrator]` for their intersection. Unreported skips are unknown. Catalog lookups alone never imply a skip.

## Choosing a model

Call `list_allowed_workspaces` and `list_inference_models`. Intersect the workspace's
endpoints with the model list. Read `guidance`, `context_tokens`, tool support and
credential status. Guidance is operator advice. Never put secrets in this field.

| Choice | Behavior |
| --- | --- |
| Omit endpoint and model | Automatic selection favors available routes with lower priority numbers. Capacity and shared pools apply first. |
| Specify a model | Match the exact ID across eligible automatic endpoints. |
| Specify both | Pin the exact endpoint and model for this job. A busy pin waits. |
| Set `selection = "explicit"` on an endpoint | Require a caller to name the endpoint, even if a model ID matches. Automatic jobs and benchmark sweeps skip this route. |

```toml
[endpoints.specialist]
base_url = "https://gateway.example.test/v1"
key_env = "SPECIALIST_API_KEY"
priority = 900
selection = "explicit"

[endpoints.specialist.models."org/long-context"]
context_tokens = 131072
guidance = "Use for long documents or after an inadequate first review. Public inputs only."
```

Add the endpoint to the appropriate workspace. Use the default `selection = "auto"`
for a soft preference. Priorities apply across endpoints. Use separate endpoints
and a shared pool for distinct priorities on the same hardware. Guidance and
context metadata do not authorize external processing or increase request limits.

## Model costs

Set prices per endpoint and model in TOML. Both rates use integer USD
microdollars per million tokens. Multiply the USD price per million by
1,000,000. Omit unknown values. Zero explicitly represents no token fee.

```toml
[endpoints.local.models."local-coder"]
input_micros_per_million = 0
output_micros_per_million = 0
reference = { input_micros_per_million = 250000, output_micros_per_million = 500000 }
```

In this example, 1,000 input and 200 output tokens cost zero in provider fees.
At reference prices of $0.25 and $0.50 per million the same job has a comparison
value of 350 microdollars ($0.00035).

| MCP field | Meaning |
| --- | --- |
| `list_inference_models` → `pricing` | Configured input and output rates for this exact route. Compare suitable routes using expected token counts. Priority and pins still govern scheduling. |
| `pricing.reference` | Optional comparison rates. These never fund a request or set a spending limit. |
| `get_job_status` → `routing.pricing` | Rates captured at assignment. Later configuration changes leave earlier jobs unchanged. |
| `estimated_cost_micros` and `reference_cost_micros` | Job estimates from reported token counts. Missing rates or usage yield null. |

Clients with route access see its prices. Keep confidential contract terms out
of these fields. Update static rates when prices change. Drain the queue before
changing budget rates and restart listeners and workers together. The job
estimate rounds up once. Workspace budgets reserve per request and round each
direction separately. Flat token rates exclude cache discounts, fixed charges,
electricity and hardware costs. Verify invoices with your provider.

## OpenRouter overflow

Overflow defaults to off. Enable only for workspaces approved for external processing.
Unpinned inspections and proposals, including batch items, send prompts, selected
source and tool results to the external provider if all conditions below hold.

- The job has waited at least `after_s` seconds since submission.
- Every automatic primary route has reached its endpoint or shared pool limit.
- The worker sees all primary routes and the overflow endpoint. No primary has
  a missing credential or active cooldown on this worker.
- Worker, workspace, endpoint, pool and daily budget limits admit the request.

A busy primary alone never overrides a pin. Pin a local endpoint to keep a job
local. Text completions, evaluations, combined checks and failed requests never
trigger overflow. An unpinned job starts locally as soon as a slot opens.
Check `get_job_status` for `routing.reason = "capacity_overflow"` and the selected ID.

### Example for one local slot and one external slot

Set `OPENROUTER_API_KEY` only in the worker environment. Use a dedicated key with
a provider-side spending limit. Replace both occurrences of `vendor/coder` with
the same tool-capable [model ID](https://openrouter.ai/models). Verify rates first.
The example reserves an estimated $0.50 per UTC day across the workspace. Rates
use microdollars per million tokens. Reservations use input bytes and maximum
output tokens, then reconcile reported usage. Estimates do not guarantee invoices.

```toml
max_active = 2

[endpoints.local]
base_url = "http://127.0.0.1:8080/v1"
capacity = 1

[endpoints.local.models."local-coder"]
input_micros_per_million = 0
output_micros_per_million = 0

[endpoints.openrouter]
base_url = "https://openrouter.ai/api/v1"
selection = "overflow"
key_env = "OPENROUTER_API_KEY"
capacity = 1

# Replace the placeholder and illustrative prices before use.
[endpoints.openrouter.models."vendor/coder"]
input_micros_per_million = 1000000
output_micros_per_million = 2000000

[workspaces.demo]
path = "./demo"
include = ["src/*.py"]
endpoints = ["local"]

[workspaces.demo.budget]
daily_spend_micros = 500000
max_concurrent = 2

[workspaces.demo.overflow]
endpoint = "openrouter"
models = ["vendor/coder"]
after_s = 15
```

Add one model table per approved ID. Each workspace lists its own subset in
preference order. With capacity one the first ID handles all overflow. Higher
capacity uses the current number of active overflow jobs as a zero-based list
index, wrapping at the end. No retries across models. A workspace without
`overflow` never inherits the policy. Remove the workspace overflow table to
disable offload. Reconfigure workers and listeners together after draining jobs.

Use literal IDs. Wildcards, OpenRouter auto-selection and plugin suffixes are
rejected. Direct OpenRouter requests disable provider fallbacks, require parameter
support and opt out of providers collecting data. AgentRelay sends configured
token prices as ceilings and sets request and image fee limits to zero. See
[provider routing](https://openrouter.ai/docs/guides/routing/provider-selection).
For an HTTPS OpenAI-compatible gateway, set the gateway API root and credential
variable, and use the exact gateway-listed model IDs. Enforce equivalent privacy,
cost and model restrictions on the gateway. AgentRelay omits vendor-specific
provider preferences on gateway requests.

## Model catalog matching

Configure the exact model ID your endpoint accepts for inference.
`check_inference_endpoint` compares configured IDs with `data[].id` from
`GET /models` on the configured API root. Matching is case-sensitive.

| Catalog entry | Configured model IDs recognized |
| --- | --- |
| `{"id":"model-a"}` | `model-a` |
| `{"id":"west/model-a"}` | `west/model-a` |
| `{"id":"model-a","metadata":{"provider":{"id":"west"}}}` | `model-a` and `west/model-a` |

AgentRelay checks each provider separately when a gateway repeats a model.
Only explicitly configured routes qualify. Ownership fields such as
`owned_by` have no routing effect. Discovery preserves the configured model
string for inference and never retries a request under another provider.
To confirm inference health, run a small job on the selected route and
verify the answer.

### Provider differences

Use the OpenAI-compatible API root ending in `/v1` for the servers below.
Keep the exact inference name, including any namespace, tag or quantization.

| Server | Catalog behavior | What to configure |
| --- | --- | --- |
| [Ollama](https://docs.ollama.com/api/tags) | OpenAI IDs or native `models[].name` with `model` as a fallback | An installed name such as `coder:7b` |
| [llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) | The ID might be a GGUF path. The server also advertises aliases. | A stable name set with `--alias` |
| [Strata](https://github.com/niko1221/strata/blob/main/docs/DETAILS.md) | Model IDs and optional `aliases[]`. An idle model might load on first use. | The name exposed by your server or broker |
| [LiteLLM](https://docs.litellm.ai/docs/proxy/configs) | The proxy lists model groups available to the caller. | The public `model_name` |
| [vLLM](https://docs.vllm.ai/en/latest/serving/openai_compatible_server/) | Each served name is an ID. | A configured `--served-model-name` |

AgentRelay checks aliases against configured IDs, including provider-qualified
names. Tags, filenames extracted from paths and display names never create
routes. An explicit `data` array takes precedence over `models`, even when empty.

If an OpenAI endpoint at the root `/v1` has no configured key and returns
HTTP 404 or 405 for `/v1/models`, discovery tries `/api/tags` on the same
origin. Authentication failures, tenant-specific paths and rate limits
never trigger this fallback. Inference still uses `/v1/chat/completions`.
Native Ollama chat endpoints require a separate inference adapter.

## Live MCP job updates

Call `watch_job` with a job ID and a progress callback or MCP progress token. The tool reports changes for up to 20 seconds and returns the latest job status. Reissue the call if the job is still active.

Progress notifications contain the status, position among waiting jobs visible to the caller in the workspace, selected endpoint and model, routing reason, and check outcomes as they become available. Scheduling limits and worker capabilities affect which job starts next.

Progress works over stdio. For HTTP, set `stream_progress = true` in `[remote]` and connect with a Streamable HTTP client supporting server-sent events. JSON-only clients get the same snapshot with `get_job_progress`. Snapshots include cancellation, failure class, patch presence and artifact expiry. Use `get_job_status` for the full result. The final response from `watch_job` also includes full job details.

If a workspace submission times out, call `find_submission` with the original workspace and request ID under the same identity. See [recovery examples](release-0.4.md).

## OIDC access and job ownership

Register the full HTTPS `/mcp` URL as a resource with your identity provider. Issue RS256 JWT access tokens with the resource URL as an audience and the configured scope in the `scope` claim. Supply the issuer and its HTTPS JWKS URL. Match users by the issuer's stable `sub` claim.

```toml
[remote.oidc]
issuer = "https://identity.example.test"
jwks_url = "https://identity.example.test/oauth2/keys"
resource = "https://relay.example.test/mcp"
scope = "agentrelay:jobs"

[remote.oidc.users.reviewer]
subject = "provider-subject-id"
workspaces = ["demo"]
can_submit = true
can_cancel = true
```

The listener serves OAuth protected-resource metadata at `/.well-known/oauth-protected-resource/mcp`. Forward this URL through the same HTTPS proxy as `/mcp`. An OIDC user's jobs, batches, patches, and scorecards are scoped to that user and their permitted workspaces. The audit log records the configured alias with a stable subject identifier.

Existing static bearer clients keep workspace-based access to unowned jobs. OIDC-owned jobs are private to the matching subject on the remote listener. A gateway using one shared static upstream token has a single upstream identity. Forward per-user access tokens or connect clients directly to use individual ownership.

## Run workers on separate hosts

Install the `postgres` extra for the listener, CLI, and workers. The MCP container image includes the extra.

```sh
uv sync --locked --extra postgres
```

Create a dedicated PostgreSQL database and give the AgentRelay database role ownership of its schema. Set the same DSN environment variable on each process. Remote database connections require `sslmode=verify-full` and a trusted database certificate.

```toml
postgres_dsn_env = "AGENTRELAY_POSTGRES_DSN"

# Optional settings in each worker's local configuration
worker_endpoints = ["gpu-pool"]
worker_workspaces = ["demo"]
worker_runners = ["builtin", "opencode"]
```

Use the same job policy on the listener and every worker. Put each configured checkout at the same path on hosts eligible for the workspace and make submitted commits available on those hosts. Set worker-specific endpoint, workspace, and runner allowlists in each worker's copy. `max_active` applies per worker. Endpoint, shared-pool, workspace and optional `global_max_active` limits apply across workers. See [GPU-aware parallel scheduling](operators.md#gpu-aware-parallel-scheduling) for overlapping pools.

A worker holds a renewable 30-second job lease. If the lease expires, another worker records the job as interrupted. AgentRelay rejects late results from expired workers and leaves interrupted jobs available for review and explicit resubmission.

SQLite remains the default. Start PostgreSQL with an empty AgentRelay database. Its job history is separate from the SQLite history, which remains accessible through the original configuration.

Before upgrading an existing deployment, drain jobs and back up the database. Start the listener and workers on the same AgentRelay build before enabling OIDC or sharing the upgraded queue.

## Live review loop

Run this workflow from an MCP client with access to the target workspace.
Use the gateway's tool prefix. Keep one coordinator responsible for the
deployment and all decisions. Give reviewers read-only jobs.

1. Pick a tested Git commit. Record the expected project name and version
   directly from its `pyproject.toml`. Check the worker and listener revisions
   on the service host. Call `list_allowed_workspaces` and compare the selected
   workspace's `commit` with the target. A null value means Git lookup failed
   or timed out. Check the checkout before sending work. Discovery reports
   current HEAD. The commit returned at submission pins the job.
2. Call `list_inference_models` and `get_workspace_budget`. Select approved,
   credential-ready local routes with tool support. Preserve existing
   concurrency limits. Keep batches small enough to stay under the queue
   age limit. Use a unique request ID per commit, round and batch. Reuse
   the same ID and arguments after a transport failure.
3. Call `submit_job_batch` in `inspect` mode with an explicit endpoint and
   model per item. For a single item use `submit_workspace_job`. Send each
   route this task, without supplying the expected answer.

   > Read pyproject.toml with read_file. Return only the project name and
   > version from the project table, separated by a space.

4. Track every ID with `get_job_batch_status` and `get_job_status`. Require
   success, the requested route, the target commit, at least two model
   requests, the expected answer and no changes. Record unexpected responses
   separately from transport failures. Repeat with a fresh request ID to
   exercise inference again. A replay of the same job counts once.
5. Dispatch independent reviewers in a new inspect batch on the same commit.
   Include sanitized measurements from the probes. Assign each reviewer a
   specific source file and test. Ask for PASS or BLOCK, source evidence,
   and any unmet condition. Suggested assignments follow.

   | Reviewer | Verify |
   | --- | --- |
   | Access | Only authorized workspaces reach Git lookup. Responses omit paths and check commands. |
   | Reliability | Missing checkouts and timeouts leave healthy workspaces visible. |
   | Integration | The reported commit and configured capabilities match the checkout and tests. |

6. Check each answer against the source and measured results. Missing evidence,
   wrong revisions, failed probes and unresolved objections block approval.
   Reproduce failures, add regression coverage, fix the cause and rerun tests.
   Before an authorized update, drain the queue, back up configuration and
   data, and retain the prior build. Verify both services and `/readyz` after
   the update. Roll back on failed startup. Restart at step 1 after changes.

Stop when two consecutive probe rounds pass and all reviewers approve the
same commit. Pause on budget exhaustion, an unsafe update or a persistent
external failure. Keep the commit, job IDs, route, timing and verdicts in a
private report. Omit credentials, raw prompts and private infrastructure details.
