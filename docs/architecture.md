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
    HTTP["Authenticated Streamable HTTP"] --> ACL["Workspace ACL and local audit"]
    ACL --> Service
    MCP["MCP clients over stdio"] --> Service["Validate job or batch and pin commit"]
    CLI["Local CLI"] --> Service
    Config["Operator-owned TOML"] --> Service
    Service <--> DB[("SQLite queue and artifacts")]
    DB <--> Worker["Worker with one owner lock"]
    Config --> Worker
    Worker --> Scheduler["Route by scope, capacity, pool and priority"]
    Scheduler --> Loop["Bounded coding or completion runner"]
    Loop <--> Docker["OpenCode container and stdio inference bridge"]
    Docker --> Verification["Separate offline verification container"]
    Verification --> DB
    DB --> Scorecards["Endpoint scores and routing explanations"]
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

The repo supports local stdio MCP, terminal monitoring, a built-in repository runner, and optional OpenCode 2.0.24 jobs. OpenCode runs in a container without network access and uses a narrow stdio inference bridge. Proposals run configured checks in offline containers. Protected checks compare separate base and candidate snapshots, and the job stores the patch, check evidence, and routing explanation. Both runners send task text and requested code to the selected inference provider on the workspace allowlist. [OpenCode operation and boundaries](opencode.md)

## Expansion priorities

| Priority | Feature | Acceptance condition |
| --- | --- | --- |
| Shipped | Isolated OpenCode runner | A per-job container uses a disposable mount and resource limits. A narrow inference bridge holds provider keys on the host. A separate offline container verifies the patch. |
| Shipped | Route scorecards | Record queue and run times, token coverage, outcomes, and selection reasons. |
| Shipped | Parallel batches | Pin all members to one commit and report shared files and path conflicts. |
| Shipped | Protected acceptance checks | Run the same image-provided checker on the base and proposed tree and report the comparison. |
| 2 | Evidence-aware scheduling | Route against evaluation results from comparable tasks and record the selection evidence. |
| Shipped | Authenticated remote MCP | Streamable HTTP authenticates callers and enforces per-client workspace permissions. |
| 4 | Fleet UI | Show authorized operators read-only fleet views, queue activity, and workspace limits. |
| Shipped | Lifecycle and budget controls | Reserve workspace inference budgets, cap concurrency, and expire configured payloads while retaining retry identities. |

## Independent architecture review

A local Qwen3.6-35B subagent reviewed the design from a public upstream summary.
Its review recommended separating MCP from the worker, using SQLite for local recovery,
allowlisting workspaces, treating interrupted provider calls as terminal, and testing provider
loss. The implementation uses a stable request ID for deduplication to preserve intentional
repeat runs with identical prompts. The review also identified task dependencies, budget
enforcement, normalized metrics and multi-worker recovery as later additions.

## Validation

Automated tests open a real MCP stdio session, hold two simulated providers open concurrently, prove endpoint and shared-pool admission, exercise both tool-call formats, cancel running work, recover interrupted state, and verify provider failure without replay. A Git fixture confirms that a proposal applies to the reported base and that dirty, untracked, excluded, and symlink contents stay outside the snapshot. A separate loopback smoke test exercised real HTTP and stdio with two simulated providers simultaneously. Live model-provider quality and compatibility require a separate test against your configured endpoints.
