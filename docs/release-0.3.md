# AgentRelay 0.3.0

- Run the MCP listener as a non-root container for Linux AMD64 or ARM64. The listener and worker run separately. GitHub Actions publishes version, development, and stable image tags with build provenance and an SBOM.
- Check listener, database, worker, and queue health with `/livez` and `/readyz`.
- Use `watch_job` to follow queue position, routing decisions, and check outcomes. HTTP progress requires `stream_progress = true` and a client or gateway that exposes the tool and forwards MCP progress notifications.
- Authenticate with OIDC for per-user job and patch ownership within workspace grants. The service records the caller in the audit history.
- Connect workers to a shared PostgreSQL queue. Route jobs by worker capability, enforce shared capacity limits, and reject results written after a lease expires.

## Upgrade

1. Drain running jobs and back up the queue.
2. Upgrade the MCP listener and workers together. The SQLite schema migrates on startup and preserves existing jobs and request IDs.
3. Keep SQLite for a single Linux host or configure a dedicated PostgreSQL database for workers on separate hosts. PostgreSQL starts with its own job history.
4. Configure OIDC and HTTP progress in [service operations](service-operations.md). See the [container guide](mcp-container.md) for image tags and deployment settings.
