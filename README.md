# AgentRelay

Delegate coding, research, analysis and review across AI endpoints through MCP. Workspaces set permissions. [Agent profiles](docs/profiles.md) define roles and inputs.

[Quick start](#quick-start) · [Demos](#demos) · [MCP tools](#mcp-tools) · [Docker service](docs/mcp-container.md) · [Release notes](docs/release-0.5.md)

[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/simeononsecurity/agentrelay)

## Demos

The demos show real AgentRelay MCP and Docker runs using a synthetic shipping repository and simulated inference. The screens show selected results from the runs.

### Run two proposals in parallel

Two OpenCode jobs start on different inference routes from one Git commit. Each job returns a patch, and the batch flags their shared file for review.

![AgentRelay submits two proposals, shows both inference routes active, and flags src/shipping.py for review.](docs/demo/parallel-proposals.gif)

### Combine patches and verify

AgentRelay merges edits to separate lines, runs the same protected check on the base and candidate in offline Docker containers, and returns a combined patch.

![AgentRelay combines two proposals. The base fails the protected check, the candidate passes, and Git confirms the patch applies.](docs/demo/combined-verification.gif)

## What you get

| Capability | What AgentRelay does |
| --- | --- |
| [Agent profiles](docs/profiles.md) | Search public sources, read supplied documents, calculate statistics or critique drafts. |
| [Vision](docs/profiles.md#vision) | Analyze a supplied PNG or JPEG with an approved multimodal model. |
| [Embeddings and semantic search](docs/embeddings.md) | Generate vectors, rank snippets or find similar private tasks without a vector database. |
| [Persistent sessions](docs/profiles.md#continue-a-session) | Continue a completed assignment under the same identity, workspace, profile and model. |
| [Temporary repositories](docs/profiles.md#temporary-repository-access) | Authorize read-only inspection of a single commit for a limited time. |
| Multiple inference endpoints | Routes jobs across OpenAI-compatible and Anthropic-compatible APIs. Set capacity per endpoint or shared pool. |
| [Model selection and costs](docs/service-operations.md#choosing-a-model) | Publish routing guidance, pin a specialist and compare estimated job costs against reference prices. |
| Parallel jobs and batches | Queues independent jobs against one commit and flags overlapping paths for review. |
| Sandboxed OpenCode | Runs on a disposable snapshot and returns a Git patch. A separate offline container runs verification. |
| Protected checks | Compares the base and candidate using checks supplied by a trusted image. |
| Model scorecards | Reports queue time, run time, provider-reported tokens, failures, and check pass rates. Optional benchmark routing uses matched rounds. |
| Workspace controls | Scopes paths and endpoints, limits concurrent jobs and daily budgets, and expires configured payloads. |
| [OpenRouter overflow](docs/service-operations.md#openrouter-overflow) | Optional per-workspace model allowlists and spending limits for queued jobs when all primary routes are busy. Off by default. |
| MCP transports | Serves local stdio or opt-in Streamable HTTP with per-client workspace permissions and audit history. |
| MCP service image | Run the HTTP listener in Docker with a shared local queue and a separate worker. |

## Quick start

Requires Git, Python 3.12–3.15, and uv on macOS or Linux. OpenCode and protected checks also require Docker.

1. Install the project and create a local configuration.

   ```sh
   uv sync --locked
   cp agentrelay.example.toml agentrelay.toml
   ```

2. Set the API root, exact model ID, and permitted Git workspace in `agentrelay.toml`. Probe a configured endpoint and start the worker.

   ```sh
   uv run agentrelay --config agentrelay.toml check --endpoint local
   uv run agentrelay --config agentrelay.toml worker
   ```

3. Connect an MCP client using the same configuration. The client starts the stdio process while the worker runs in a separate terminal.

<details>
<summary>MCP client configuration (JSON)</summary>

```json
{
  "mcpServers": {
    "agentrelay": {
      "command": "/absolute/path/to/agentrelay/.venv/bin/agentrelay",
      "args": ["--config", "/absolute/path/to/agentrelay/agentrelay.toml", "mcp"]
    }
  }
}
```

</details>

<details>
<summary>Codex configuration (TOML)</summary>

```toml
[mcp_servers.agentrelay]
command = "/absolute/path/to/agentrelay/.venv/bin/agentrelay"
args = ["--config", "/absolute/path/to/agentrelay/agentrelay.toml", "mcp"]
```

</details>

<details>
<summary>CLI examples for submitting and reviewing a proposal</summary>

Use a writable workspace alias from your configuration. Replace `<JOB_ID>` with the ID from the submission. Review and apply the patch in a clean checkout of the reported base commit.

```sh
uv run agentrelay submit --workspace demo --mode propose 'Add input validation.'
uv run agentrelay status <JOB_ID>
uv run agentrelay patch <JOB_ID> > proposal.patch
git apply --check -p2 proposal.patch
```

Add `--runner opencode` for a workspace configured with the [OpenCode runner and checks](docs/opencode.md).

</details>

## How a job moves

```mermaid
flowchart LR
    Client["MCP client or CLI"] --> Queue[("SQLite job queue")]
    Queue --> Worker["Worker"]
    Worker --> Routes["Configured model endpoints"]
    Worker --> Snapshot["Scoped Git snapshot"]
    Snapshot --> Checks["Offline checks"]
    Checks --> Review["Patch and check evidence"]
```

- A repository workspace sets the checkout, allowed paths and inference endpoints.
- Submission pins a Git commit. The worker schedules jobs within workspace, endpoint, and pool limits.
- A proposal returns a patch and any configured check evidence. Review the patch in a clean checkout before applying it.

## MCP tools

| Task | Tools |
| --- | --- |
| [Check load and recent failures](docs/profiles.md#health-before-routing) | `list_inference_models` with a workspace. Inspect `gpu_admission` and `workspace_health`. |
| Find a route | `list_allowed_workspaces`, `list_inference_models`, `check_inference_endpoint` |
| Choose a role and delegate | `list_agent_profiles`, `submit_profile_job` |
| Embed text or rank matches | `create_embeddings`, `semantic_search`, `find_similar_jobs` |
| Inspect a temporary repository | `get_repository_grant`, then `submit_workspace_job` with `grant_id` |
| Delegate a coding job | `submit_workspace_job`, `wait_for_job`, `get_job_patch` |
| Follow progress | `get_job_progress` for polling, `watch_job` for live updates |
| Recover a lost reply | `find_submission` with the original workspace and request ID |
| Manage jobs | `list_recent_jobs`, `cancel_agent_job` |
| Manage a batch | `submit_job_batch`, `get_job_batch_status`, `submit_combined_patch_verification` |
| Inspect routing and usage | `get_job_status`, `get_endpoint_scorecards`, `get_workspace_budget` |
| Compare models | `submit_evaluation_batch`, `get_evaluation_results` |

Use a stable `request_id` for safe submission retries. For tool-free text jobs, use
`submit_text_completion` locally or with an approved [text-only workspace](docs/service-operations.md#text-only-delegation).
Use `record_delegation_skip` for a reason code and `get_delegation_report` for work, test and skip counts.

Add `--canonical-only` after `mcp` or `mcp-http` to advertise 28 tools. The default retains 13 compatibility aliases. [Setup and recovery examples](docs/release-0.4.md)

## Data boundaries

- Jobs read allowed text files from the pinned commit. The snapshot excludes untracked files, symlinks, submodules, binaries, and paths outside scope.
- Configured inference endpoints receive the job prompt and code the model reads. Keep API keys in environment variables.
- SQLite stores job state and artifacts in a private local directory. Use workspace retention to expire prompts, patches, and check output.

## Guides and development

| Guide | Covers |
| --- | --- |
| [Docker service](docs/mcp-container.md) | Run the authenticated HTTP listener and choose a GHCR tag. |
| [Service operations](docs/service-operations.md) | Configure health probes, live progress, OIDC, and distributed workers. |
| [OpenCode setup](docs/opencode.md) | Build the sandbox image and run repository or protected checks. |
| [Batches and scorecards](docs/batches-and-scorecards.md) | Compare routes, review overlaps, and read benchmark results. |
| [0.5 release notes](docs/release-0.5.md) | Configure model pricing, routing guidance and opt-in overflow. |
| [0.4 release notes](docs/release-0.4.md) | Recover submissions, poll progress and match provider model IDs. |
| [Research and compatibility](docs/research-0.4.md) | Compare MCP behavior, provider conventions and security checks. |
| [0.3 release notes](docs/release-0.3.md) | Review service and worker changes and plan an upgrade. |
| [0.2 release guide](docs/release-0.2.md) | Combine patches, configure budgets and retention, or enable remote MCP. |
| [Architecture](docs/architecture.md) | Review components, design decisions, and the LocalAgents comparison. |

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```
