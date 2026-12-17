# AgentRelay

AgentRelay lets an MCP client delegate coding tasks and text completions to several model APIs at once. A separate worker runs jobs, applies routing and concurrency limits, and records results in SQLite. Coding jobs inspect an approved Git commit or return a patch for review.

See [AgentRelay 0.2.0](docs/release-0.2.md) for combined patch verification, benchmark routing, workspace limits, retention, authenticated Streamable HTTP, and descriptive MCP tool names.

## Start

Requires Git, Python 3.12–3.15, and macOS or Linux. The following commands use uv.

```sh
uv sync --locked
cp agentrelay.example.toml agentrelay.toml
# Edit the API roots, exact model IDs and approved workspace paths.
uv run agentrelay --config agentrelay.toml check
uv run agentrelay --config agentrelay.toml worker
```

Keep the worker running while clients submit jobs. To register the stdio MCP server, put the following entry in your client's MCP configuration. Adjust the configuration format for your client, and use absolute paths.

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

Codex uses TOML for the same entry.

```toml
[mcp_servers.agentrelay]
command = "/absolute/path/to/agentrelay/.venv/bin/agentrelay"
args = ["--config", "/absolute/path/to/agentrelay/agentrelay.toml", "mcp"]
```

Configure the worker and MCP clients with the same file. Restart both after updating settings. Queued work created under a different configuration fails explicitly. Submit a new job after checking the revised settings.

## Route jobs

Each endpoint describes a protocol, API root, exact model IDs, and a slot count. `openai` sends Chat Completions function calls. `anthropic` sends Messages tool calls. The root includes the version path, such as `http://127.0.0.1:8080/v1`. For OpenAI-compatible servers expecting `max_completion_tokens`, set `openai_token_field` to that value.

- An explicit `endpoint` pins a job. An explicit `model` matches the same exact ID across eligible endpoints.
- With no pin, the worker favors the lowest configured priority number, then the least occupied fraction of capacity. Stable endpoint and model names break ties. A full endpoint does not block eligible work on another endpoint.
- Set `capacity` per endpoint and `max_active` for the worker. Assign endpoints sharing a GPU or quota to a named pool for a combined limit. These limits count AgentRelay jobs, so leave space for other clients.
- Workspace code goes only to endpoints listed under the workspace alias. Configure the workspace and its endpoint allowlist together. Use `tools = false` for models offering text completion only.
- `check` and `probe_endpoint` use the live model catalog. Some compatible servers lack a catalog or return a subset. The configured catalog governs eligibility. `context_tokens` is operator metadata. `max_request_bytes` enforces a wire-size budget separately.
- Short endpoint cooldowns follow timeouts, connection failures, HTTP 408/429 and server failures. Started jobs neither replay automatically nor switch provider. Cancellation closes the local request. Remote execution and billing depend on the provider.

## Delegate and review

Use `list_models` and `list_workspaces` to choose a route. Call `run_agent` with a task and workspace. Use `mode="inspect"` for read-only analysis or `mode="propose"` to request a patch from a writable workspace. Use `local_complete` for a task with no workspace access. Continuation uses `job_status` or `wait_job`. Send a stable `request_id` so a retried submission returns the existing job.

Use `submit_batch` to queue independent jobs against one commit. `batch_status` reports shared-file and path collisions before review. `endpoint_scorecards` compares measured outcomes by model, and `job_status` records the routing decision. [MCP tools and batch guide](docs/batches-and-scorecards.md)

The CLI supports the same workflow.

```sh
uv run agentrelay monitor
uv run agentrelay submit --mode complete --endpoint local 'Explain an idempotency key.'
uv run agentrelay submit --workspace demo --mode propose 'Add input validation and a unit test.'
uv run agentrelay status <JOB_ID>
uv run agentrelay patch <JOB_ID> > proposal.patch
```

In a clean review checkout of the reported base commit, inspect the patch, run the Git applicability check, and apply after review.

```sh
git apply --stat -p2 /absolute/path/to/proposal.patch
git apply --check -p2 /absolute/path/to/proposal.patch
git apply -p2 /absolute/path/to/proposal.patch
```

Use the optional [sandboxed OpenCode runner](docs/opencode.md) to run configured checks in Docker and attach their results to proposals. Review the patch and its check evidence. Job status reports provider usage when supplied. A successful job means the model returned a final result within its limits.

## Data and scope

Each coding job reads committed text at the HEAD captured on submission. Limit `include` and `exclude` to paths fit for the configured model providers. Patterns match against repository-relative paths, with `*` matching across directory separators. The built-in runner omits untracked files, symlinks, submodules, binaries, and paths outside scope. It lets models list and read files and, in proposal mode, stage text edits in memory. The optional OpenCode runner works on a disposable snapshot and runs configured verification commands in a separate container.

Job state and artifacts live in a user-owned local directory with mode `0700`. The database retains task text, results and patches. Use a local disk and treat its backups as source data. Provider keys come from environment variables. A worker sends a key only to its configured API root using the selected protocol. TLS is required outside loopback unless the operator explicitly allows HTTP. MCP supports local stdio and opt-in authenticated Streamable HTTP.

See [Architecture and upstream analysis](docs/architecture.md) for the diagrams, design decisions and roadmap.

## Verify

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

The tests cover the MCP wire interface, simultaneous endpoint dispatch, independent and shared capacity, authentication, both tool-call formats, patch review, and job lifecycle. They use simulated inference endpoints, so they run without provider credentials.
