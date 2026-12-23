# Agent profiles and temporary repositories

A workspace controls data access, model routes, budgets and retention. A profile adds a role and an input format. The same role supports many named profiles with different operator instructions. Neither a prompt nor an assignment opens extra permissions.

| Role | Required first-turn input besides `task` and `profile` | Processing |
| --- | --- | --- |
| `reasoner` | None | Analyze a question and identify uncertainty |
| `architect` | None | Compare design options and propose verification |
| `reviewer` | `review_text` | Critique a supplied draft independently, up to 32,000 characters |
| `researcher` | `public_query` and `source`, or an approved [MCP request](delegated-tools.md) | Search public records or consult approved tools |
| `document` | `document_text` or `pdf_base64` | Read supplied text or extract a PDF text layer |
| `vision` | `image_base64` | Normalize one PNG or JPEG offline, then send the pixels and task to an approved model |
| [Embedding roles](embeddings.md) | Texts or query, depending on role | Return vectors or rank snippets and recent plain-text jobs |
| `analyst` | `values` | Calculate statistics on 1 to 5,000 finite numbers, then interpret the results |

## Configure a workspace

Start from the [sample configuration](../agentrelay.example.toml) with an approved `local` endpoint. Merge these tables into the server and worker configuration. Set the profile image ID before enabling PDF or numeric processing.

```toml
[profiles.reasoner]
role = "reasoner"
[profiles.architect]
role = "architect"
[profiles.reviewer]
role = "reviewer"
instructions = "Rank findings by impact and cite supporting evidence."
[profiles.researcher]
role = "researcher"
[profiles.document]
role = "document"
[profiles.analyst]
role = "analyst"

[profile_sandbox]
image = "sha256:<local-image-id>"
cpus = 1
memory_mb = 512
pids = 32

[workspaces.general]
text_only = true
endpoints = ["local"]
profiles = ["reasoner", "architect", "reviewer", "researcher", "document", "analyst"]
research_sources = ["wikipedia", "crossref"]
allow_pdf = true
allow_analysis = true
session_turns = 4
retention_days = 1

[workspaces.general.budget]
max_concurrent = 1
daily_tokens = 250000
```

Grant only intended [authenticated clients](service-operations.md#text-only-delegation) access to `general` and `can_submit`. Gateway users sharing credentials share the same identity. Grant different workspaces to separate trust groups. Omit `research_sources` to disable public search. Omit all `allow_` flags and `profile_sandbox` for text processing alone. All features start disabled. Plain `submit_text_completion` retains its tool-free behavior.

The profile image uses Pillow for image normalization and Poppler's `pdftotext` for PDF extraction. See the [security update](release-0.10.md#profile-sandbox-security-update) for the temporary source pin. Rebuild the image when upgrading. The base image and Python build inputs use fixed hashes. Alpine packages receive repository security updates at build time, so record the resulting image ID on every build.

Build on the worker host and copy the full second command's output into `profile_sandbox.image`.

```sh
docker build -f Dockerfile.profiles -t agentrelay-profiles:local .
docker image inspect --format '{{.Id}}' agentrelay-profiles:local
```

Use a non-root worker with a local Docker socket. Keep the socket away from the MCP listener. The worker starts an offline, read-only container with an empty workspace, a fixed entry point and resource limits. Only fixed Python functions run. A missing image or parser fails the job. The repository sandbox stays separate.

## Submit a profile job

1. Check `list_allowed_workspaces` and `list_inference_models`. Check `list_agent_profiles` with `{"workspace":"general"}` for permitted roles and public sources.
2. Call `submit_profile_job` with a stable request ID. Use `purpose="test"` for synthetic checks.
3. Poll `get_job_status` with the returned `job_id`. Verify sources, calculations and conclusions. Recover a lost response with `find_submission`.

```json
{
  "workspace": "general",
  "task": "Compare the available evidence. Identify any missing publication details.",
  "assignment": {
    "profile": "researcher",
    "source": "crossref",
    "public_query": "solar energy storage"
  },
  "request_id": "sample-001"
}
```

Replace the `assignment` object and task to switch roles.

```json
{"profile": "analyst", "values": [12, 14, 16, 18]}
```

```json
{"profile": "reviewer", "review_text": "The sample proves demand will rise every month."}
```

- **Research.** Only the explicit query (up to 256 characters) and fixed API parameters go to the selected public service. The model receives the task and retrieved metadata or snippets. The worker numbers records before inference and attaches links, titles and available excerpts separately from model output. Verify each claim against its numbered record. Search providers see the worker's network address. No redirects, user-supplied URLs or web crawling. Keep private details out of the query.
- **Document.** Supply up to 48,000 text characters or up to 2,800,000 base64 characters. PDFs need an extractable text layer of at most 48,000 characters. No OCR. Gateway body and model context limits still apply.
- **Analysis.** Python computes count, sum, mean, median, range endpoints and population standard deviation. For two or more values, results include inclusive quartiles, linear slope per sample index and an outlier count using fences 1.5 interquartile ranges beyond the outer quartiles. The model receives the statistics. The worker appends exact results. No arbitrary Python input.
- **Privacy.** Requests, including supplied attachments, reside in the queue until retention expires. Exclude secrets. Retention covers stored job payloads, excluding provider logs and backups. Read source links as untrusted evidence.

## Vision

Rebuild and pin the profile sandbox above. Merge the following settings into existing tables on the listener and worker. Select a verified multimodal model with OpenAI Chat Completions or Anthropic Messages support. A model name alone grants no image access.

```toml
[endpoints.local.models."local-coder"]
vision = true

[profiles.vision]
role = "vision"

[workspaces.general]
text_only = true
endpoints = ["local"]
profiles = ["reasoner", "vision"]  # Keep other intended profiles.
allow_images = true
retention_days = 1
```

In this configuration, `text_only` means no repository access. Check `accepts_images` in `list_agent_profiles` and `vision` in `list_inference_models`. Automatic routing, fallback and explicit pins exclude models without the vision flag. Use a separate workspace for clients with different image permissions.

Call `submit_profile_job` with a raw base64 string replacing the placeholder.

```json
{
  "workspace": "general",
  "task": "Read the chart labels. Flag any unclear values.",
  "assignment": {"profile": "vision", "image_base64": "<base64 of one PNG or JPEG>"},
  "request_id": "sample-chart-001"
}
```

- One still image per turn, up to 2,000,000 bytes before base64, 12 million pixels and 8,192 pixels per side. No paths, URLs or data URI prefixes.
- The original upload, including metadata, follows queue retention. Remove sensitive content before submission. The offline worker applies orientation, flattens transparency onto white and strips metadata. The provider receives a JPEG up to 1,536 pixels per side and 60,000 bytes. Crop small text before submission to preserve detail.
- Gateway, provider and budget limits still apply. The reservation includes the base64 request bytes. A full-size normalized image adds up to 80,000 bytes. Check provider-specific image charges separately.
- Follow-ups receive prior questions and answers. Supply a fresh image when the model needs to inspect pixels again.

## Continue a session

Supply the last successful job ID as `assignment.parent_job_id`. Reuse the profile, workspace, caller and purpose. Automatic routes inherit the parent endpoint and model. Explicit routes require both pins again. Conflicting pins fail before submission. Use a new request ID for each new turn. Branching from a previous successful job creates an independent continuation.

```json
{
  "workspace": "general",
  "task": "Which claim has the weakest evidence?",
  "assignment": {
    "profile": "researcher",
    "parent_job_id": "0123456789abcdef0123456789abcdef"
  },
  "request_id": "sample-002"
}
```

History includes earlier questions and answers, without reattaching original documents, values or search snippets. Supply fresh role inputs for a new calculation or search. The configured limit counts prior turns, up to 12 and 48,000 characters total. Start fresh after expiry, a policy fingerprint change or the history limit. No prompt copies enter child requests.

## Health before routing

Use `list_inference_models` with the destination `workspace` for routing advice. Omitting the filter returns results for authorized workspaces. Inspect these fields before pinning a model.

| Field | Meaning |
| --- | --- |
| `active`, `capacity`, `pool_active`, `pool_capacity` | Current aggregate relay load and configured concurrency. External GPU users are outside these counters. |
| `gpu_admission` | Optional local observation. `busy` means another runtime holds a required GPU. `unleased` and `resident` describe leases only. `unknown` means there is no reliable observation. |
| `workspace_health` | Recent caller-visible successes, transient failures, mean runtime, last completion time in Unix seconds and remaining pause seconds, keyed by workspace. |
| `advice` | Favor `prefer` or `available`. Avoid `avoid`, `missing_credential` or `capacity`. Respect `opt_in` and `scheduler_only`. Treat `unknown` and `insufficient_evidence` as uncertainty. |

Health uses the latest three provider outcomes in 24 hours by default, including tests. Backoff settings override this window. A health snapshot neither reserves a slot nor proves answer quality. The worker rechecks resource evidence at dispatch. Model discovery sends no inference requests. The static operator guidance expresses preference under normal conditions.

A Linux worker and listener sharing the host PID namespace may read local JSON lease files. Enable only on endpoints with known fixed GPU requirements and a trusted, read-only directory. Leave unconfigured for remote hosts or isolated PID namespaces.

```toml
[endpoints.primary.gpu_admission]
directory = "/run/example/leases"
gpu_ids = [0, 1]
runtime_id = "example-dual"
```

The operator writes `gpu-<id>.json` with `gpu_id`, `owner_pid`, `owner_start_ticks` (Linux process start ticks) and `runtime_id`. AgentRelay ignores stale owners and rejects symlinks. The catalog omits paths, PIDs and runtime names. A busy observation permits early selection of a proven alternative under the policy below, with reason `gpu_contention`. Unknown admission leaves history-based selection unchanged.

## Routing around repeated failures

An optional text workspace policy changes automatic selection for new jobs. Supply an approved automatic endpoint in the same workspace. For example, with automatic endpoints named `primary` and `backup`, add this table.

```toml
[workspaces.general.provider_backoff]
fallback_endpoints = ["backup"]
samples = 3
window_s = 86400
pause_s = 3600
```

The worker compares each caller's latest provider outcomes for the same workspace, endpoint and model. Both work and tests supply availability evidence. Only transport failures, timeouts, HTTP 408, 429 and server errors count toward consecutive failures. Other provider errors break the streak. Sandbox and budget failures supply no provider evidence.

After three consecutive transient failures in the example window, the worker pauses automatic selection of the failing route. An available listed alternative with three consecutive successes receives preference. Eligible work probes recovery after the pause. Pins and linked turns stay fixed. [Local recovery](operators.md#local-recovery) requires a separate opt-in. Keep fallback endpoints within the same data and billing permissions.

## Temporary repository access

Configure a separate inspection workspace once. Keep grants narrow. Every client with submission rights on this workspace shares the active checkout scope. Job results stay private to each authenticated identity.

```toml
[workspaces.temporary]
temporary = true
endpoints = ["local"]
include = ["src/*.py", "tests/*.py", "README.md"]
exclude = ["*.env", "*secret*", "*credential*"]
retention_days = 1
```

On the worker host, an operator grants a trusted Git root for 1 to 1,440 minutes (default 30). Inspect the file patterns first. The command replaces any previous grant for this workspace. The pinned HEAD excludes untracked files and uncommitted changes.

```sh
agentrelay --config agentrelay.toml grant-repository temporary /path/to/checkout --minutes 30
```

1. Call `get_repository_grant` for `temporary`. Check the commit, visible file count and expiry. The server withholds the filesystem path.
2. Call `submit_workspace_job` with `workspace="temporary"`, the returned `grant_id`, `mode="inspect"` and a task. Only the built-in read-only tools are available.
3. Revoke early with `agentrelay --config agentrelay.toml revoke-repository temporary`.

Grants use private local state shared by the listener and worker on SQLite. PostgreSQL workers reject this option. Expiry, replacement or revocation blocks further model turns and repository reads. Already transmitted content cannot be withdrawn. Completed results follow workspace retention. Expiry blocks use of the local grant file. Revocation removes the file.
