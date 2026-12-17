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

## Live MCP job updates

Call `watch_job` with a job ID and a progress callback or MCP progress token. The tool reports changes for up to 20 seconds and returns the latest job status. Reissue the call if the job is still active.

Progress notifications contain the status, position among waiting jobs visible to the caller in the workspace, selected endpoint and model, routing reason, and check outcomes as they become available. Scheduling limits and worker capabilities affect which job starts next.

Progress works over stdio. For HTTP, set `stream_progress = true` in `[remote]` and connect with a Streamable HTTP client supporting server-sent events. Keep using `get_job_status` or `wait_for_job` for JSON-only clients.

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

Use the same job policy on the listener and every worker. Put each configured checkout at the same path on hosts eligible for the workspace and make submitted commits available on those hosts. Set worker-specific endpoint, workspace, and runner allowlists in each worker's copy. `max_active` applies per worker. Endpoint, shared-pool, and workspace limits apply across workers.

A worker holds a renewable 30-second job lease. If the lease expires, another worker records the job as interrupted. AgentRelay rejects late results from expired workers and leaves interrupted jobs available for review and explicit resubmission.

SQLite remains the default. Start PostgreSQL with an empty AgentRelay database. Its job history is separate from the SQLite history, which remains accessible through the original configuration.

Before upgrading an existing deployment, drain jobs and back up the database. Start the listener and workers on the same AgentRelay build before enabling OIDC or sharing the upgraded queue.
