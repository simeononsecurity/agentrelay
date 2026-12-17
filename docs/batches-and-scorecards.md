# Batch jobs, protected checks, and endpoint scorecards

## MCP interface

Start local MCP over stdio. For authenticated Streamable HTTP and the descriptive tool names, see the release guide. [AgentRelay 0.2.0](release-0.2.md)

```sh
agentrelay --config /absolute/path/to/agentrelay.toml mcp
```

| Use | Tools |
| --- | --- |
| Discover routes and workspaces | `list_models`, `list_workspaces`, `probe_endpoint` |
| Submit work | `run_agent`, `local_complete`, `submit_batch` |
| Read progress and evidence | `job_status`, `wait_job`, `list_jobs`, `batch_status`, `get_patch` |
| Manage jobs | `cancel_job` |
| Compare route history | `endpoint_scorecards` |

## Submit and review a batch

Use `submit_batch(workspace, items, request_id)` to queue 2–12 independent jobs in one workspace. Each item takes a task, an optional label, a runner, a mode, and optional endpoint and model pins. The batch validates every request, resolves Git HEAD once, and inserts all jobs in a single transaction. A stable `request_id` returns the original batch and commit when a submission repeats.

```json
{
  "workspace": "demo",
  "request_id": "compare-validation-01",
  "items": [
    {
      "label": "local proposal",
      "task": "Validate empty input and add a unit test.",
      "runner": "opencode",
      "mode": "propose",
      "endpoint": "local"
    },
    {
      "label": "alternate proposal",
      "task": "Validate empty input and add a unit test.",
      "runner": "opencode",
      "mode": "propose",
      "endpoint": "alternate"
    }
  ]
}
```

Retrieve `batch_status(batch_id)` for member statuses, compact check outcomes, and the total overlap count. The report flags shared file paths, case collisions, and file/directory conflicts. Same-file findings include disjoint edits and serve as prompts for review. The report includes up to 64 findings. Use `get_patch(job_id)` for an individual diff and its full check evidence. A batch reaches `completed` when every member settles. Read the member statuses for success or failure.

```sh
uv run agentrelay batch-submit comparison.json
uv run agentrelay batch-status <BATCH_ID>
```

## Compare endpoint history

Call `endpoint_scorecards` with `days` from 1 to 365. Optional endpoint, model, and workspace filters focus the report. Pass the returned `next_before` as `before` with the same filters to read the next page. The window uses the job's start time, so queue-only rejections fall outside route statistics.

```sh
uv run agentrelay scorecards --days 14 --workspace demo
```

Each route reports job outcomes, provider failures, average queue and run times, and measured input and output tokens. Token sample counts identify coverage. OpenCode reads usage from compatible streaming responses. Set `openai_stream_usage = true` on an endpoint that supports the OpenAI Chat Completions usage option. Anthropic-compatible routes use reported usage events. When any request lacks a token count, the corresponding job total is unknown.

Repository and protected candidate pass rates use separate denominators. A job contributes to a pass rate when its checks produced conclusive outcomes. Protected regressions count once per job with at least one base-pass and candidate-fail comparison. Compare similar tasks, and use sample counts when interpreting rates.

`job_status` and `wait_job` record the selected endpoint and model, explicit pins, available alternatives, and the selection reason. Scheduler criteria are configured priority, current capacity and utilization, and stable endpoint and model names. The decision records cooldowns, shared-pool saturation, and missing credentials as applicable. Jobs started before this upgrade have historical results and an empty routing decision.

## Protected checks

An OpenCode workspace may define repository checks, image-provided protected checks, or both. Workspaces with protected checks require the OpenCode runner for proposals. Package protected checks and their dependencies in a trusted Docker image under `/opt/agentrelay-checks/`. Keep the image's checker directory read-only and use isolated imports. A checker that runs candidate code should run the code in a subprocess so the checker's own assertions stay outside the proposal. [OpenCode setup and examples](opencode.md)

AgentRelay pins one local image ID per job and runs each protected checker separately on the base commit and patched snapshot. Containers mount each tree read-only and run without an external network. The patch and job results record both outcomes and the image ID.

| Comparison | Meaning |
| --- | --- |
| `passed_both` | Both snapshots passed. |
| `fixed` | The base failed and the candidate passed. |
| `regression` | The base passed and the candidate failed. |
| `fails_on_both` | Both snapshots failed. The failures may have different causes. |
| `inconclusive` | At least one check timed out or could not start. |

Jobs retain their patches when verification fails. `regression`, `fails_on_both`, and `inconclusive` all prevent a successful verification status.

## Further features

1. **Workspace budgets and automatic retention.** Set token or spend ceilings, cap concurrent jobs per workspace, and expire stored prompts and patches on a configurable schedule.
2. **Evidence-aware routing.** Use representative evaluation tasks, set minimum sample sizes, and trial new models within a defined budget. Record the evidence behind each decision.
3. **Dependent jobs and review bundles.** Let one task consume an approved patch from another, replay independent patches together, and run protected checks on the combined tree.
4. **Remote fleet view.** Surface per-workspace queues, budgets, and audit history to authorized operators.
5. **Patch review and acceptance feedback.** Record whether a reviewer accepted, revised, or rejected each proposal. Use this evidence alongside verification outcomes in scorecards.
