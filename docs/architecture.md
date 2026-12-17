# AgentRelay architecture and upstream analysis

## LocalAgents at the reviewed revision

LocalAgents takes a brief from a coordinating coding agent, runs a headless Claude Code or OpenCode session against a local model, and returns the result to the coordinator. The upstream checkout was pinned at `c47181a0e6883cf6cf3fc1773a0f6b322950030b`. [Source revision](https://github.com/ccebelenski/localagents/tree/c47181a0e6883cf6cf3fc1773a0f6b322950030b)

```mermaid
flowchart LR
    Client["Coordinating MCP client"] --> Server["MCP server and job admission"]
    Config["YAML endpoints and defaults"] --> Registry["Model and capacity probes"]
    Registry --> Router["Capacity, scorecards and routing"]
    Server --> Router
    Server --> Runner["Job runner and optional worktree"]
    Router --> Runner
    Runner --> Claude["Claude Code harness"]
    Runner --> OpenCode["OpenCode harness"]
    Claude --> Shim["In-process inference shim"]
    OpenCode --> Shim
    Shim --> Models["Local inference endpoints"]
    Registry <--> Models
    Runner --> DB[("SQLite jobs, events and metrics")]
    Shim --> DB
    Router <--> DB
    Models --> Collector["Monitor collector"]
    Collector --> DB
    DB --> Monitor["Web monitor and status line"]
```

| Upstream boundary | What the source shows | Design implication |
| --- | --- | --- |
| MCP and admission | MCP handles discovery, submission, polling and wait behavior. Routing draws on live capacity, queue state, shared pools and calibrated scorecards. | Preserve explicit selection and shared capacity. Keep submission available when an inference service is down. |
| Harness and shim | The runner starts Claude Code or OpenCode sessions. The shim isolates provider credentials, records requests and adapts backend-specific behaviors. | Separate workspace capabilities from provider protocol so provider compatibility changes stay in the adapter. |
| Workspace | Jobs support the live tree and optional Git worktrees. Upstream tracks changed files and supports resumed sessions. | Pin an immutable base commit for each new job and return an artifact with a specific review boundary. |
| Monitoring | A shared SQLite database feeds monitor collectors, session history, endpoint pages and telemetry. | Keep job status and operator probes in the core. Rich fleet telemetry fits a separate reader of normalized events. |

Sources for the upstream map. [MCP server](https://github.com/ccebelenski/localagents/blob/c47181a0e6883cf6cf3fc1773a0f6b322950030b/src/localagents/server.py) · [Runner](https://github.com/ccebelenski/localagents/blob/c47181a0e6883cf6cf3fc1773a0f6b322950030b/src/localagents/runner.py) · [Routing](https://github.com/ccebelenski/localagents/blob/c47181a0e6883cf6cf3fc1773a0f6b322950030b/src/localagents/router/dispatch.py) · [Shim documentation](https://github.com/ccebelenski/localagents/blob/c47181a0e6883cf6cf3fc1773a0f6b322950030b/docs/shim.md) · [Monitoring](https://github.com/ccebelenski/localagents/blob/c47181a0e6883cf6cf3fc1773a0f6b322950030b/docs/monitor.md)

## Implemented design

```mermaid
flowchart LR
    MCP["MCP clients over stdio"] --> Service["Validate request and pin commit"]
    CLI["Local CLI"] --> Service
    Config["Operator-owned TOML"] --> Service
    Service <--> DB[("SQLite queue and artifacts")]
    DB <--> Worker["Worker with one owner lock"]
    Config --> Worker
    Worker --> Scheduler["Route by scope, capacity, pool and priority"]
    Scheduler --> Loop["Bounded coding or completion runner"]
    Loop <--> Git["Approved commit and in-memory edits"]
    Loop --> A["OpenAI-compatible adapter"]
    Loop --> B["Anthropic-compatible adapter"]
    A --> E1["Endpoint A"]
    B --> E2["Endpoint B"]
    Loop --> DB
    DB --> Monitor["Terminal monitor"]
    DB --> Patch["Patch and base commit"]
```

```mermaid
stateDiagram-v2
    [*] --> Queued
    Queued --> Running: claimed
    Queued --> Cancelled: cancelled before claim
    Queued --> Failed: route policy unavailable
    Running --> Succeeded: result committed
    Running --> Failed: timeout, turn limit or backend error
    Running --> Cancelled: cancellation wins settlement
    Running --> Interrupted: worker stopped or crashed
```

### Durable queue and one scheduler

MCP and CLI share a local SQLite database. A transaction checks the idempotency key and queue limit before inserting a job. An OS lock admits one worker per database. A disconnected MCP client leaves its queued work available. The worker claims a job before calling inference. On restart, the worker marks abandoned claims interrupted and keeps queued jobs eligible. This gives recovery a clear outcome without replaying a request with uncertain provider billing. Horizontal workers would need leases, fencing and a shared queue service.

### Concurrent endpoint adapters

Each endpoint owns its HTTP client, credentials, connection budget and cooldown. Multiple endpoints run at the same time within global, endpoint and shared-pool limits. The scheduler checks workspace policy and functional tool support before accepting work. The queue skips temporarily ineligible jobs so a full endpoint cannot block another one. The two provider adapters translate the same workspace tools. Calibrated routing and inference-server-specific metrics belong behind additional observations and tested policies.

### Isolated, reviewable changes

The worker reads Git objects for the pinned commit. It never gives a path, process or credential handle to the model. The only tools list eligible files, read UTF-8 content, or stage text edits within scope. The service validates every invocation and bounds turn count, wire size, patch size and wall time. A finished patch records its base commit alongside the diff. This restricts host access and gives reviewers reproducible input. It also limits the size and type of work a job can finish.

### Exposure and support boundaries

This release supports local stdio MCP, terminal monitoring and a built-in repository runner. Upstream Claude Code and OpenCode child harnesses, direct worktree editing, shell execution, session resume, calibrated routing, backend telemetry dashboards and remote MCP are outside this first implementation. Configuration and job history use separate formats. Agents see only the configured tools and these tools don't execute shell commands. Configured inference providers still receive the submitted task and any code the tools return. A public provider must belong to the workspace's explicit allowlist to see its files.

## Expansion priorities

| Priority | Feature | Acceptance condition |
| --- | --- | --- |
| 1 | Isolated OpenCode or other harness runners | A per-job container uses an explicit mount, resource limits, network allowlist, and expiring credentials. Tests run inside the worker. A reviewer receives only the patch and test evidence. |
| 2 | Shared fleet scheduling and routing evidence | Report queue wait, cooldowns, first-token latency, and provider health. Route against real evaluation results and keep an auditable reason for every choice. |
| 3 | Parallel task batches and evaluation | Submit independent briefs against one base commit, detect overlapping patches, and compare quality and token usage across model routes on repeatable fixtures. |
| 4 | Authenticated remote MCP and fleet UI | Use Streamable HTTP with identity-bound workspace permissions, rate limits, auditable authorization, and read-only fleet views. Keep local stdio for desktop use. |
| 5 | Lifecycle and budget controls | Add configurable completed-job retention, explicit artifact export, per-route budgets, and operator-controlled cleanup with documented idempotency expiry. |

## Independent architecture review

A local Qwen3.6-35B subagent reviewed the design from a public upstream summary.
Its review recommended separating MCP from the worker, using SQLite for local recovery,
allowlisting workspaces, treating interrupted provider calls as terminal, and testing provider
loss. The implementation uses a stable request ID for deduplication to preserve intentional
repeat runs with identical prompts. The review also identified task dependencies, budget
enforcement, normalized metrics and multi-worker recovery as later additions.

## Validation

Automated tests open a real MCP stdio session, hold two simulated providers open concurrently, prove endpoint and shared-pool admission, exercise both tool-call formats, cancel running work, recover interrupted state, and verify provider failure without replay. A Git fixture confirms that a proposal applies to the reported base and that dirty, untracked, excluded, and symlink contents stay outside the snapshot. A separate loopback smoke test exercised real HTTP and stdio with two simulated providers simultaneously. Live model-provider quality and compatibility require a separate test against your configured endpoints.
