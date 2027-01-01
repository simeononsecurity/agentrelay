# AgentRelay

Delegate code reviews, research and other tasks to multiple model endpoints through one MCP server. Each workspace sets which files, models and tools an agent has permission to use.

[Quick start](#quick-start) · [Agent instructions and skills](#agent-instructions-and-skills) · [Upgrade to 0.15.0](#upgrade-to-0150) · [Dashboard](#dashboard) · [Demos](#demos) · [MCP tools](#mcp-tools) · [Docker](docs/mcp-container.md) · [Release notes](docs/releases.md) · [Latest release](https://github.com/simeononsecurity/agentrelay/releases/latest)

[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/simeononsecurity/agentrelay)

[![AgentRelay in dark mode. A seven-day activity chart sits beside model usage, with job counts and success rates for four sample workspaces below.](docs/demo/dashboard.png)](#dashboard)

*The optional read-only dashboard. All workspace names, model names, dates, costs and activity in the dashboard examples are synthetic.*

## Quick start

Requires Git, Python 3.12–3.15, and uv on macOS or Linux. OpenCode and protected checks also require Docker.

1. From the repository root, install the project and create a local configuration.

   ```sh
   uv sync --locked
   cp agentrelay.example.toml agentrelay.toml
   ```

2. Set the API root and exact model ID in [your configuration](agentrelay.example.toml). Uncomment a Git workspace or a [text-only workspace](docs/profiles.md#configure-a-workspace) and its referenced profiles. Probe a configured endpoint and start the worker.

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
uv run agentrelay status "<JOB_ID>"
uv run agentrelay patch "<JOB_ID>" > proposal.patch
git apply --check -p2 proposal.patch
```

Add `--runner opencode` for a workspace configured with the [OpenCode runner and checks](docs/opencode.md).

</details>

## Agent instructions and skills

Merge [the example AGENTS.md](examples/AGENTS.md) into your project instructions. Keep existing access rules and replace sample workspaces with grants returned by `list_allowed_workspaces`. For Codex, copy the selected skill folders into your project's `.agents/skills/` directory. Other clients should use their own skill directories. These examples do not grant permissions or configure endpoints.

| Skill | Try asking |
| --- | --- |
| [Text analysis](examples/skills/agentrelay-analyze/SKILL.md) | Suggest boundary tests from a short specification. |
| [Repository inspection](examples/skills/agentrelay-inspect/SKILL.md) | Trace a validation branch and identify one missing test. |
| [Research with required evidence](examples/skills/agentrelay-research/SKILL.md) | Check a procedure against the approved [manuals connector](docs/delegated-tools.md#configure-one-lookup). |
| [Delegation audit](examples/skills/agentrelay-audit/SKILL.md) | Compare three days of work, tests and skipped assignments. |

## Upgrade to 0.15.0

| For faster delegation | Action |
| --- | --- |
| Limit bursts | Check `submit_slots` in `recommend_delegation`. Wait when the submission window is full. |
| Keep work moving | Use `preferred_model` for interchangeable local jobs. Keep `endpoint` and `model` for hard pins. |
| Run independent copies | Configure [monitored replicas](docs/release-0.15.md#replicas) with disjoint GPU reservations. |
| Diagnose delays | Open Queue for observed constraints and Capacity for resident and unleased run times. |

[Routing and upgrade guide](docs/release-0.15.md) · [Release history](docs/releases.md)

### Worker skills

[Skills over MCP](docs/skills-over-mcp.md) lets a compatible host discover and read approved checklists. Start a local server with `agentrelay mcp-skills`, or grant a static bearer client read access to `/mcp/skills`. Pin each shared file by SHA-256. Existing worker skills stay private by default.

| Goal | Start here |
| --- | --- |
| Add a procedure | Choose a [bundled skill](docs/worker-skills.md#try-a-bundled-skill), [write one](docs/worker-skills.md#add-a-private-skill) or [import a reviewed bundle](docs/worker-skills.md#import-a-reviewed-bundle). |
| Pick a skill | Pass a sanitized task to `recommend_delegation`. Check the suggested profile, version and token estimate. Simple routes default to compact instructions. |
| Measure results | Open **Skills** in the dashboard. Compare adoption, success, added tokens and [paired quality scores](docs/worker-skills.md#compare-two-answers). |
| Update privately | Preview changes with `skill-sync`, apply a reviewed digest and [roll back](docs/worker-skills.md#update-or-roll-back) independently of a release. |

Schema 7 stays unchanged. Upgrade the worker, listener and dashboard together. Refresh MCP discovery.

[Upgrade guide](docs/release-0.15.md#upgrade) · [Ten sample skills](examples/worker-skills/README.md) · [Example settings](agentrelay.example.toml)

## Dashboard

With the worker running, open a second terminal and start the [read-only dashboard](docs/operators.md#activity-dashboard).

```sh
uv run agentrelay --config agentrelay.toml dashboard
```

Open [the local dashboard](http://127.0.0.1:8766/). The page refreshes every 30 seconds. Keep the port private. The dashboard has no login and shows aggregate activity across all configured workspaces and owners.

Select **Work only** to exclude tests. The [stage metrics](docs/operators.md#success-by-stage) answer three different questions.

| Metric | What counts as success? |
| --- | --- |
| Retrieval | An MCP lookup returned nonempty evidence. |
| Inference | A job with a model request produced a complete response, even if a later check failed. |
| Verified answers | All recorded checks passed. Unchecked answers stay out of the denominator. |

Use **Browse models** to search the [provider catalog](docs/operators.md#model-catalog-and-endpoint-slots), including unused routes. The slot meter counts configured endpoints. One endpoint supports up to 100 compatible models. The default limit is 128 endpoints, configurable up to 512.

Open **Model activity** for assigned jobs and **Capacity** for individual broker states and [GPU placement](docs/operators.md#gpu-aware-parallel-scheduling). Use **MCP health** to distinguish empty results from timeouts and permission failures.

Open **Skips** for a breakdown by reason and orchestrator. In this synthetic example, nine of 16 skipped assignments required a model outside the available catalog. None of the 16 reached inference.

![Skips table in dark mode with totals for Codex, OpenCode, Hermes and unclassified clients.](docs/demo/dashboard-skips.png)

## Demos

### Separate work from tests

Which failures affected real tasks? In this example, **30 of 35 failures came from tests**. Select **Work only** to see the five failures in `checkout`. Switch to **Tests only** to investigate the other 30.

![In light mode, the dashboard switches from all jobs to work, then the checkout workspace, then tests. Work succeeded 99.5% of the time and tests succeeded 85.7%.](docs/demo/dashboard-filters.gif)

### Trace timeouts and retries

With **Work only** selected, open **Errors** to find the five jobs still marked failed. **Retries** shows 25 other jobs recovered on alternate routes. **Reliability** counts all 30 failed attempts and shows latency by model.

![The dark dashboard moves from workspace totals to timeout errors, successful retry routes and model latency percentiles.](docs/demo/dashboard-retries.gif)

[How to read reliability metrics](docs/operators.md#reliability-targets) · [Configure local recovery](docs/operators.md#local-recovery)

### Review code changes

These two demos use real MCP and Docker runs with a synthetic shipping repository and simulated inference.

<details>
<summary>Run two proposals in parallel</summary>

Two OpenCode jobs start on different inference routes from one Git commit. Each job returns a patch, and the batch flags their shared file for review.

![AgentRelay submits two proposals, shows both inference routes active, and flags src/shipping.py for review.](docs/demo/parallel-proposals.gif)

</details>

<details>
<summary>Combine patches and verify</summary>

AgentRelay merges edits to separate lines, runs the same protected check on the base and candidate in offline Docker containers, and returns a combined patch.

![AgentRelay combines two proposals. The base fails the protected check, the candidate passes, and Git confirms the patch applies.](docs/demo/combined-verification.gif)

</details>

## Choose a workflow

| Goal | Start here |
| --- | --- |
| See usage, failures and model performance | [Optional read-only dashboard](docs/operators.md#activity-dashboard) |
| Diagnose failed jobs and tune retries | [Reliability targets](docs/operators.md#reliability-targets) · [Local recovery](docs/operators.md#local-recovery) |
| Plan a delegation or refresh a snapshot | [Recommendations and adaptive routing](docs/operators.md#recommendations) · [Local snapshot sync](docs/operators.md#snapshot-sync) |
| Review code and verify patches | [Sandboxed OpenCode](docs/opencode.md) · [Parallel jobs and protected checks](docs/batches-and-scorecards.md) |
| Delegate a task without a repository | [Agent profiles](docs/profiles.md) · [Sessions](docs/profiles.md#continue-a-session) · [Temporary checkout access](docs/profiles.md#temporary-repository-access) |
| Give an agent a read-only lookup | [Configure MCP grants](docs/delegated-tools.md) · [Profile jobs](docs/delegated-tools.md#run-a-job) · [Repository jobs](docs/delegated-tools.md#repository-documentation) |
| Analyze images or rank text | [Vision](docs/profiles.md#vision) · [Embeddings and semantic search](docs/embeddings.md) |
| Route jobs across models | [Health](docs/profiles.md#health-before-routing) · [Model selection](docs/service-operations.md#choosing-a-model) · [Costs](docs/service-operations.md#model-costs) · [Optional overflow](docs/service-operations.md#openrouter-overflow) |
| Operate a remote service | [Docker](docs/mcp-container.md) · [Authentication](docs/service-operations.md#oidc-access-and-job-ownership) · [Distributed workers](docs/service-operations.md#run-workers-on-separate-hosts) |

## How a job moves

```mermaid
flowchart LR
    Client["MCP client or CLI"] --> Queue[("SQLite or PostgreSQL")]
    Queue --> Worker["Worker"]
    Worker --> Routes["Configured model endpoints"]
    Worker --> Profile["Agent profile"]
    Profile -->|Optional| Tools["Approved MCP lookups"]
    Worker --> Snapshot["Scoped Git snapshot"]
    Snapshot --> Checks["Offline checks"]
    Checks --> Review["Patch and check evidence"]
```

- The worker schedules jobs within workspace, endpoint and pool limits.
- Profile jobs use supplied inputs. Delegated lookups require explicit opt-in.
- Repository jobs pin a Git commit and read only allowed paths.
- A proposal returns a patch and any configured check evidence. Review the patch in a clean checkout before applying it.

## MCP tools

Use `/mcp` for jobs. The optional [Skills extension](docs/skills-over-mcp.md#wire-check) serves documents on a separate read-only endpoint.

For a first text task, choose a text-only workspace with `list_allowed_workspaces`, check `recommend_delegation`, then call `submit_text_completion`. Pass the returned job ID to `get_job_status`.

<details>
<summary>Browse MCP tools by task</summary>

| Task | Tools |
| --- | --- |
| [Check load and recent failures](docs/profiles.md#health-before-routing) | `list_inference_models` with a workspace. Inspect `broker_health`, `gpu_admission` and `workspace_health`. |
| Find a route | Pass `category` and optional `complexity` to `recommend_delegation`. Check the model catalog with `check_inference_endpoint`. |
| [Select and measure worker skills](docs/worker-skills.md) | `list_available_skills`, `get_skill_details`, `recommend_skills`, `get_skill_performance` |
| Choose a role and delegate | `list_agent_profiles`, `submit_profile_job` |
| [Preview and use profile tools](docs/delegated-tools.md) | `list_available_tools`, `get_tool_permissions`, `request_tool_access`, `submit_tool_enabled_job` |
| Tune profile routing | [Set profile preferences, timeout floors and bounded recovery](docs/operators.md#adaptive-output-and-recovery). Check First attempts for success by original model and profile. |
| Check delegated calls | Inspect `circuit_open_until` and `empty_pause_until` in `get_mcp_health`. Verify required lookups with `get_job_tool_history` and review totals with `get_tool_usage_report`. |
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
Use [`record_delegation_skip`](docs/service-operations.md#delegation-reports) once per skipped assignment. Reuse its opaque ID across resumed turns. Open **Skips** on the dashboard or read `get_delegation_report` for reasons grouped by orchestrator.

Add `--canonical-only` after `mcp` or `mcp-http` to advertise 40 tools. The default retains 13 compatibility aliases. [Recover a submission](docs/release-0.4.md#recover-a-lost-reply)

</details>

Outbound model, embedding, research and MCP requests identify the installed package with `User-Agent: AgentRelay/<version>`. Proxies control headers on subsequent hops.

## Data boundaries

- Repository jobs read allowed text files from the pinned commit. The snapshot excludes untracked files, symlinks, submodules, binaries, and paths outside scope.
- Configured inference endpoints receive the job prompt and code the model reads. Keep API keys in environment variables.
- Tool-enabled jobs send approved lookup inputs and fixed arguments to downstream services. Models receive bounded results.
- SQLite or PostgreSQL stores job state. Use workspace retention to expire prompts, patches, and check output.

## Releases and development

[Release notes and upgrades](docs/releases.md) · [Published builds](https://github.com/simeononsecurity/agentrelay/releases) · [Container tags](docs/mcp-container.md#image-tags)

Read the [architecture](docs/architecture.md) and [service operations guide](docs/service-operations.md). Run these checks before submitting changes.

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```
