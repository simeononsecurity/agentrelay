# Operating AgentRelay

Drain jobs, stop old processes and back up the queue and configuration before upgrading. AgentRelay 0.11.0 upgrades SQLite and PostgreSQL from schema 5 or 6 to 7 on worker or MCP startup. Update all workers, listeners and dashboards together and refresh MCP tool discovery. The dashboard never migrates storage. Restore the backup before rolling back to a release using the older schema.

## Activity dashboard

Run a separate terminal command on a trusted single-user machine with an initialized queue.

```sh
uv run agentrelay --config agentrelay.toml dashboard
```

Open [the dashboard](http://127.0.0.1:8766/). Use `--port 9000` to choose another local port. Stop with Ctrl+C. The worker and MCP server never start the dashboard. No separate frontend installation, analytics, third-party scripts or remote fonts are needed.

The dashboard binds only to IPv4 loopback. Anyone with local access sees aggregate metrics across **all owners** in the configured workspaces. This is an operator view without login. Keep the port private. Use an authenticated SSH tunnel with the same local and remote port for a trusted remote host. For PostgreSQL use the postgres extra and preferably a separate read-only database role. SQLite opens in read-only mode. PostgreSQL uses a read-only transaction.

Choose System (monitor), Light (sun) or Dark (moon) beside Refresh. System follows your device by default. Your browser saves manual choices locally when storage is available. Select System to clear the saved choice.

Filter job history by workspace, rolling window and job purpose. Capacity shows current load. The view refreshes every 30 seconds while visible. Use the refresh button for an immediate update.

| Panel | Interpretation |
| --- | --- |
| Job activity | Submissions grouped in rolling 1-hour or 24-hour intervals ending at refresh time. Success rate divides successful jobs by successful plus failed jobs. |
| Model usage | Five busiest assigned endpoint/model pairs by job count. See Model activity for assigned routes and Model catalog for configured routes. |
| Workspaces and live queue | Jobs, running and queued counts, average runtime and reported tokens. Pending jobs have no selected model. |
| Errors and MCP health | Job failure categories and aggregate tool call outcomes. Tool events use call time. No raw errors, job IDs, prompts, responses or patches. |
| Skips | [Reported reasons](service-operations.md#delegation-reports) by orchestrator, with row totals and share of skips. Work and All jobs include skips. Tests and Unclassified exclude them. |
| Delegation | Work jobs divided by work jobs plus reported skips. Missing skip reports inflate this figure. Tests include evaluations. Unclassified jobs stay separate. |
| Estimated cost and savings | Historical input and output rates applied to reported tokens. Savings subtract estimated cost from the configured reference on matched samples only. Negative values mean a premium. Totals group usage before rounding and may differ from per-job billing. |

The Skips table uses the reporting workspace and the first report time. A client might report a missing checkout in a separate text workspace. Orchestrator labels are self-reported. Older clients appear under Unclassified. A reported skip signals a client decision before dispatch. Job errors appear under Errors.

Job metrics cover submissions to currently configured workspaces. They exclude unscoped jobs and combined patch checks. Missing prices and insufficient samples appear as N/A. A successful job alone does not establish correctness.

### Model catalog and endpoint slots

Select **Browse models** or **Model catalog**. Search by model ID, endpoint, provider, badge, workspace or selection mode. Each page shows up to 50 matching routes. **Unused only** finds routes with zero assigned jobs for the current filters. Switching to **Work only** reveals models used exclusively in tests. Historical jobs keep their original endpoint names in **Model activity**.

| Signal | Evidence |
| --- | --- |
| Last work inference | Finish time of the latest work job with a completed response. Later verification failure still counts as a response. |
| Last test | Finish time and outcome of the latest test or evaluation with a model request. |
| Catalog check | Latest completed `check_inference_endpoint` or CLI `check` for the whole endpoint. Partial means at least one configured ID was missing. A reachable catalog provides no proof of inference. |

Times follow the selected workspace and time range across job purposes. Catalog checks apply across workspaces. The relay records check outcomes from this upgrade forward. Older authorization events, direct provider calls and requests outside AgentRelay supply no check results. The dashboard never sends probes or paid requests.

The slot meter reports configured endpoints across the server, including endpoints without grants. One top-level `endpoint_limit` sets the server and workspace ceiling. The default is 128 and the allowed range is 1 through 512. Each endpoint allows 100 models. A server supports 128 pools. Slot limits leave job concurrency, token limits and spending policies unchanged.

Group compatible models under one endpoint to save slots. Use the same API root, credentials, protocol, capacity, timeout, selection rules, badges and workspace permissions. Each model retains separate context, pricing and capability settings. Keep distinct endpoints for different access rules and dedicated embedding models. The provider label groups rows visually. Sharing an endpoint reduces slot usage.

```toml
endpoint_limit = 128

[endpoints.review]
provider = "Example Cloud"
base_url = "https://api.example.invalid/v1"
key_env = "REVIEW_API_KEY"
selection = "explicit"
require_model_pin = true
public_only = true
billing = "metered"
capacity = 1

[endpoints.review.models."vendor/fast"]
context_tokens = 32768

[endpoints.review.models."vendor/large"]
context_tokens = 131072
```

With `require_model_pin = true`, pass both `endpoint="review"` and the exact model ID. This setting requires explicit selection and rejects automatic selection or an endpoint alone. When consolidating existing routes, update workspace grants, worker allowlists, skill and tool policies, evaluations and client pins before restarting idle services. Missing or retired pins fail closed.

Use a safe display name for `provider`. Set `local = true` for local inference and `billing = "subscription"` for subscription access. Badges come from operator declarations. A public-only label directs callers to supply public material. AgentRelay does not classify input content. Restrict access through workspace grants, tool permissions and route selection. Billing labels do not set prices or authorize spend.

### Success by stage

The overview and workspace table use separate denominators.

| Stage | Numerator | Denominator |
| --- | --- | --- |
| Retrieval | Nonempty, successful MCP calls | Successful and failed MCP calls in the window, by call time. Local denials and pauses do not count. |
| Inference | Jobs returning a complete model response, including later check failures | Successful and failed jobs submitted in the window with at least one recorded model request. Retries and continuations count once per job. |
| Verified answers | Jobs passing all recorded checks | Successful and failed jobs with regular or protected check results. Unchecked text responses are unscored. |

Zero samples show N/A. These rates measure different populations. Built-in public searches have no MCP call records. A successful lookup does not prove a claim. A passing check establishes only the tested properties. Older jobs lack some response metadata.

### Reliability targets

| Target | Calculation |
| --- | --- |
| First attempt ≥95% | Successful without retry divided by completed or failed jobs |
| Eventual ≥99% | Successful after all attempts divided by completed or failed jobs |
| Timeouts <2% | Finished jobs with a timeout on either attempt divided by finished jobs |
| Aligned pins <10% | Pins matching the scheduler divided by unpinned and assessable pinned jobs |
| Required evidence 100% | Jobs with all required lookups verified or completion blocked, divided by jobs recording required aliases |

Use **Work only** to measure production outcomes. A matching pin is a proxy for redundancy. A different choice might reflect privacy or user intent. The comparison uses a fresh decision at claim time. The server does not know whether the orchestrator read an earlier recommendation. Explicit-only routes and linked turns stay outside this comparison. Pass the optional `orchestrator` label (`codex`, `opencode`, `hermes` or `other`) on submissions for the Clients table. Labels are self-reported and grant no access.

Errors show fixed categories and rolling trends. Retries connects each first route and cause to the final route. Reliability includes provider and model failures, and excludes policy, tool and empty evidence failures. P50, P95 and P99 use nearest-rank durations in milliseconds for recorded inference calls including errors. No backfill for missing timings. Capacity reads slot counts, lease conditions and any worker broker reports. The dashboard sends no probes. Its estimate uses the workspace queue and 30-day route averages after five successful work samples. An idle slot gives no guarantee of upstream health.

## Required lookups

Use [the reference workspace example](delegated-tools.md#configure-one-lookup) with `submit_profile_job`.

```json
{
  "workspace": "reference",
  "task": "Check the reset procedure and cite the source.",
  "assignment": {
    "profile": "guide",
    "mcp": {
      "tools": ["find_manual"],
      "required": ["find_manual"],
      "inputs": {"topic": "published reset procedure"}
    }
  }
}
```

The worker runs each required alias once before inference using only caller-bound inputs. The aliases must be unique and within the approved tool set and call budget. Dynamic tool requests and required calls are mutually exclusive. Failure stops the job. A researcher using MCP needs a successful lookup even without a required list. Other roles retain the optional lookup warning. Empty text and common empty result containers count as empty evidence. Required and research jobs fail without evidence. Verify factual support independently.

Call `get_mcp_health` with `workspace` and optional `days` for caller-visible counts, latency and the last observed outcome per granted alias. Monitoring is passive. No background requests consume quota. Authentication failures, rate limits, recognizable quota errors, timeouts and other failures are recorded as categories. Zero calls means unknown. A provider returning ordinary text for an error might evade classification. See `get_job_tool_history` for individual calls.

## Recommendations

Call `recommend_delegation` with an optional workspace and profile. No task text or inference is needed.

```json
{"category":"tools","workspace":"reference","tool":"find_manual","input_tokens":2400,"output_tokens":500}
```

- Choose `coding`, `reasoning`, `research`, `tools`, `vision` or `embeddings`. Use `tools` for delegated MCP, including research through connectors. Use `research` for native public sources. For reviewer, document and analyst roles, select `reasoning` with the exact profile. Estimates reserve the configured output window when checking context fit.
- Each result suggests an authorized workspace, profile where applicable and automatic model route. Verify project identity before submitting. Temporary grants, explicit routes and overflow are excluded.
- Supply both token counts for estimated and reference costs in USD microdollars. Unknown values stay null. Wait estimates use your queued jobs in the workspace, current free slots and typical successful runtime. An idle route with enough samples and no queue ahead shows zero queue delay. Completion estimates add runtime. Other callers, model loading and external GPU activity still affect dispatch. Estimates reserve no capacity.
- Adaptive routing defaults to five comparable samples. Set `adaptive_min_samples` from 3 to 100 in each workspace. Configure the worker and listener identically.
- For unpinned work, prefer eligible alternatives around reported GPU contention or paused routes. Within the best available priority, compare completion rates after all peers reach the threshold. Until then, prefer measured peers with at least 90% success over unknown peers. Favor shorter successful runtimes on ties. Explicit pins and existing benchmark policies keep precedence.
- Scores use 30 days of classified work per owner, workspace, task category and model route. Tool success also requires a recorded successful lookup. Pre-upgrade jobs, tests, evaluations, cancellations and policy rejections stay out of these scores. The general endpoint scorecard still describes all traffic.

## Local recovery

Automatic retries and document splitting start disabled. Set the following fields in existing tables only for verified local endpoints using the same data permissions and no per-request charges.

```toml
[endpoints.local]
# Keep existing endpoint and model settings.
timeout_s = 60
adaptive_timeout_s = 240

[workspaces.general]
# Keep existing grants and budgets.
local_recovery = ["local", "backup"]
```

- The list asserts locality and no marginal charge, including for proxies. AgentRelay rejects explicit, overflow, ungranted and positive-priced entries. Unknown prices stay unknown. Keep metered routes outside the list.
- A first HTTP 502, 503 or request timeout permits one retry for built-in work on a permitted route. HTTP 500 qualifies only with a recognized transient signal such as an admission deadline, connection refusal or temporary outage. The worker inspects at most 4 KiB for 500 ms and stores fixed labels. Generic 500 errors stay terminal. The worker keeps the same job, applies at least one second of backoff, rechecks capacity and budgets and honors pins. A timeout does not guarantee upstream cancellation. Unreported usage retains its reservation. An unpinned retry prefers another listed endpoint. The original job deadline includes retry wait. Recovery excludes tool execution, grants, proposals, tests, linked turns, repeated attachment processing, searches and sandbox replays.
- The worker estimates input before selection and reserves the configured output window. The estimate uses UTF-8 bytes and role overhead. Actual tokenization varies. Built-in chat checks the serialized request before each call. If no single route fits, a local reviewer or document profile with supplied text splits the data into at most eight segments and synthesizes one answer. Each segment uses its own budget reservation. The task stays intact. The turn budget includes synthesis. If synthesis cannot fit, the job fails explicitly.
- Set `adaptive_timeout_s` to allow longer calls for larger inputs, slow observed generation or a cold runtime. The endpoint ceiling and job limit still apply. Without this setting the original request timeout applies.
- Three consecutive transient work failures pause an automatic route for 120 seconds by default. Existing provider backoff settings override sample count, window and pause. An eligible request probes recovery after the pause, limited to one concurrent automatic claim. No synthetic or paid probes run. A pin keeps the requested route.
- Optionally set an absolute `capacity_file` in the endpoint GPU admission table. A local monitor supplies JSON such as `{"runtime_id":"local","state":"unleased","startup_s":45}`. Valid states are `busy`, `unleased` and `resident`. Use a private regular file owned by root or the service account, updated within 15 seconds. Stale data falls back to native lease checks. A hint never overrides a conflicting lease.

Drain prior workers before upgrading. Keep workers on the same revision. Recovery metadata lives in the existing routing field. Older workers do not enforce the retry guard.

### Adaptive output and recovery

Set these optional fields in the relevant existing tables. Keep identical policy on the MCP server and workers. Each extra call uses the original deadline, turn limit, request size, context and budget checks.

| Setting | Effect |
| --- | --- |
| Model `preferred_profiles = ["reviewer", "reasoner"]` | Prefer this healthy automatic chat model for these configured profiles before matching task complexity. Pins, tests, paid routes, grants and profile capabilities retain their existing rules. |
| Endpoint `profile_timeout_floor_s = 90` | Allow shorter local reasoning requests with `adaptive_timeout_s` and workspace `local_recovery`. Use a positive floor at most `timeout_s`. |
| Tool `circuit_pause_s = 180` | Pause work for the same owner, workspace and alias on authentication, quota or rate-limit failure, or after three consecutive transient failures within ten minutes. Configure 10 to 3,600 seconds. |
| Model `preferred_for = "simple"` or `"complex"` | Prefer an eligible automatic model with no configured positive marginal rate for matching unpinned work. Health and capability filters come first. Priority breaks ties inside a matching group. Without a match, normal routing applies. |
| Endpoint `adaptive_output_tokens = 8192` | Allow a larger per-call ceiling for local OpenAI-compatible text work, including plain review and document inputs. Requires workspace `local_recovery`. Keep `max_output_tokens` as the baseline. |
| Workspace `retry_prepared_inputs = true` | Permit a first transient inference failure on a `local_recovery` route to retry once in memory with the same model, endpoint, sanitized image or bound MCP evidence and tool permissions. No new lookup or image conversion. |
| Endpoint `vision_load_s = 30` | With `adaptive_timeout_s`, allow for model load when residency is unknown or cold. The worker takes the larger of startup and GPU wait estimates, adds 10 to 70 seconds based on encoded image size, and clamps to the deadline and ceiling. Leave headroom above `timeout_s`. |
| Tool `empty_pause_s = 120` | Pause a specific alias for the same owner and workspace after three consecutive empty work results in ten minutes. Use for sources where repeated misses indicate trouble. |

For a small summarizer set `preferred_for = "simple"`. Use `"complex"` for the coding and reasoning model. Plain text defaults to complex unless the task starts with a recognized low-risk action such as classify, extract or summarize. A caller may supply `complexity` to text and profile submissions and `recommend_delegation`. Recommendations lack the task text and default to complex. Repository, tool, linked and image tasks stay complex. The hint never expands access. Pins and tests bypass preference routing.

Complex requests start halfway between the baseline and ceiling, up to twice the baseline. Simple requests start at the baseline. If the larger allowance does not fit, the worker tries the baseline. A length stop permits one continuation with only visible answer text. With no visible text, the worker retries only if a larger allowance fits. A second truncation fails the job. Inspect `routing.output_limit`, `routing.continuations` and total usage. Check joins for omissions or repeated wording. No continuation runs for tool calls, attachments, segmented documents, prior retries, refusals or policy blocks.

Routing compares first attempts across 30 days of work for one owner, workspace, task category and model. Once a profile reaches `adaptive_min_samples` its own history replaces the category estimate. Inspect `sample_profile`, `samples` and `estimated_timeout_s` in `recommend_delegation`. A null profile indicates category history. The worker records `routing.profile_samples` and the applied `routing.timeout_s`. A shorter timeout requires at least the minimum number of first-attempt successes and a 90% success rate. The estimate reserves at least twice the mean successful runtime or the configured floor, plus input and startup time, within the endpoint and job ceilings. Images and retries keep their standard floors.

The dashboard’s First attempts table counts finished work with a model request once under the original route and profile. A recovered job contributes one first failure and one eventual success. Tests, evaluations and pre-inference failures stay out of this table. Errors separates authentication, admission, connectivity and output limits when an explicit signal exists. Unclassified HTTP 500 failures stay separate.

A paused required alias rejects new submissions and blocks queued calls. Optional calls receive an unavailable result. Read `empty_pause_until` and `circuit_open_until` in `get_mcp_health` for independent UTC Unix expiries. Empty results never trip the dependency breaker. The dashboard shows the latest active pause across callers. Recommendations omit paused tools. Tests neither trip nor reset the pause. The next eligible work request after expiry tries the source again.

### GPU-aware parallel scheduling

Set `max_active` per worker and `global_max_active` across the queue. The global
limit is optional. Define these keys before the first TOML table. For example,
merge these settings into a configuration with two local chat endpoints.

```toml
max_active = 2
global_max_active = 2

[workspaces.general.budget]
max_concurrent = 2

[endpoints.large]
local = true
base_url = "https://gateway.example/v1"
capacity = 1
gpu_resources = ["board_a", "board_b", "peer"]
broker_health_urls = { primary = "https://broker.example/health" }
isolated_backend = { model = "large-fixed", resources = ["board_a", "board_b"], broker = "primary" }
models = { "large-pool" = {} }

[endpoints.small]
local = true
base_url = "https://gateway.example/v1"
capacity = 1
gpu_resources = ["peer"]
models = { "small-pool" = {} }
```

- Use the same opaque resource label wherever two routes share hardware. Include
  every possible fallback. A job on `large-pool` reserves all three resources.
  A job on `large-fixed` leaves `peer` available for the small model.
- For isolated placement, set `text_only = true` and include `large` in both
  `endpoints` and `local_recovery` under `[workspaces.general]`. The endpoint must
  be automatic, local, unmetered and serve one OpenAI-compatible chat model.
  The operator must verify the replica serves the same model with matching
  limits and no fallback outside its listed resources. Use `only_on_conflict = true`
  inside `isolated_backend` to prefer the full pool until resources overlap.
- Only standalone, unpinned built-in text jobs qualify. Explicit pins, linked jobs,
  evaluations, repository work, attachments requiring preprocessing and MCP calls
  retain the full pool. A configured replica probe must report ready. Configured
  GPU leases must report resident or unleased for isolated placement.
- Workers check limits and reserve resources in the same database transaction.
  A blocked job leaves unrelated jobs eligible. Reservations end when a job
  leaves running state. A GPU conflict alone never triggers paid overflow.
  The single-worker scheduler starts the external GPU or broker timeout on
  the first observed block. The timeout uses `max_runtime_s` and resets when
  local capacity prevents a check or the worker restarts. Retries still share
  the original execution deadline.
  Drain the queue before changing mappings. Keep mappings identical on all workers.
- Check **Capacity** or `recommend_delegation` for estimated placement and job
  `routing.gpu_placement` for the recorded choice. Catalog `gpu_conflict` refers
  to the full pool. The gateway receives the replica ID while clients see the
  configured model. Labels describe AgentRelay reservations. External load still
  needs broker or lease monitoring. The worker never writes GPU leases or power settings.

### Broker health

Set `broker_health_urls = { primary = "http://127.0.0.1:8080/health" }` in an endpoint table to enable monitoring. Use operator-controlled, read-only URLs without credentials, queries or fragments. Choose generic aliases suitable for display. Worker requests use no provider credentials, cookies, redirects or environment proxies. Each probe has a two-second deadline and an 8 KiB JSON limit. The worker waits five seconds between probes per URL.

Prefer HTTPS. On a trusted private network, `allow_insecure_broker_http = true` permits HTTP only for health probes and leaves the inference transport policy unchanged.

A ready response requires HTTP 200 and JSON with `upstream_healthy: true` or status `ok`, `healthy`, `ready` or `idle-ready`. An idle broker reports listener readiness and gives no guarantee of loaded weights or free compute. Maintenance, recovery flags or an unhealthy upstream block dispatch. Busy responses, missing reports and reports older than 15 seconds also block dispatch unless another backend for the same route reports ready. Failure does not trigger paid overflow or move a pin. Unmonitored endpoints retain normal behavior.

Inspect `broker_health` in `list_inference_models` or open **Capacity**. The private state directory stores only timestamp and status under a hashed filename. The server and dashboard need access to the worker's reports for matching advice. Each worker gates its own claims. Use one endpoint per backend for direct selection. A shared proxy chooses the individual backend behind its URL. Only configure multiple probes for a proxy with its own healthy-backend routing.

## Snapshot sync

Create an inspection-only workspace with a new, dedicated target directory. The source must already exist locally. The command never fetches a remote, copies working-tree edits or publishes a repository.

```toml
[workspaces.manuals]
path = "./snapshots/manuals"
endpoints = ["local"]
include = ["src/*.py", "docs/*.md"]
exclude = ["src/private/*", "docs/internal/*"]
writable = false
```

```sh
mkdir -p snapshots
uv run agentrelay --config agentrelay.toml sync-snapshot manuals --source ../approved-source --branch main --interval 60
```

Omit `--interval` for one refresh. Polling accepts 15 to 86400 seconds. The command follows fast-forward changes on the exact local branch. Run under the same operator account as the worker. Use an explicitly reviewed source and include list. Wildcards also match nested paths. Filename and private-key checks offer limited protection. Review source content for secrets before granting access.

The destination stores filtered Git objects and a snapshot branch without a working-tree checkout. Each update prints the source and snapshot commits. The snapshot commit subject records the source SHA. Queued and running jobs retain their previous commit. Scope changes require a fresh destination. Older snapshots remain in the private history. Sync stops on a policy or Git error and leaves the previous snapshot available. Use a separate approval process for distributing snapshots between machines.
