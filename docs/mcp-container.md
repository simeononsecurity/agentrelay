# Run the AgentRelay MCP service in Docker

The image runs the authenticated Streamable HTTP listener. The listener pins Git commits and queues jobs. A separate worker claims jobs, calls models, and runs configured sandbox checks.

The SQLite examples use a local filesystem on a Linux host shared by the listener and worker. Use [PostgreSQL](service-operations.md#run-workers-on-separate-hosts) for workers on separate hosts or when Docker Desktop and a host worker would share SQLite across the VM boundary.

## Image tags

Images publish to `ghcr.io/simeononsecurity/agentrelay-mcp` for `linux/amd64` and `linux/arm64`.

| Tag | Published when |
|---|---|
| `latest-dev` | A push to `main` passes the container smoke tests. |
| `vX.Y.Z` | A pushed stable Git tag passes the smoke tests. |
| `vX.Y.Z-rc.N` | A pushed prerelease tag passes the same tests. |
| `latest` | The highest stable version tag on GitHub passes the smoke tests. |

Use the version tag or registry digest for deployments. GitHub Packages manages package visibility separately. Sign in to GHCR before pulling if the package requires authentication.

Release tags need to point to a commit containing the publishing workflow.

The **Security scans and MCP service image** workflow checks source, locked dependencies including development packages, and both runtime images for vulnerabilities and secrets. Pull requests and Monday runs only verify. Publishing stages a multi-platform MCP image by digest. Trivy checks both platforms again before any version or development tag moves. A finding or scanner failure stops publication.

To retry publishing an existing tag, run the workflow from the Actions tab on `main` and enter the tag. Both smoke tests and image builds use the tagged source.

To try the image before publishing, run `docker build -f Dockerfile.mcp -t agentrelay-mcp:local .` and use `agentrelay-mcp:local` in the run command.

## Prepare the host

1. Install the same AgentRelay version for the worker and the listener. Set absolute paths for `state_dir` and each configured workspace. Mount them at the same paths in the listener container. Both processes must see the same Git commit. For a linked worktree, mount the referenced Git metadata at its original path too.
2. Keep the queue on a local disk. Own the state directory with the account running the worker and set mode `0700`. Run the listener as that same numeric UID and GID.
3. Configure each remote client with a workspace allowlist and a distinct bearer token. Put the token in a mode-`0600` Docker environment file. Set the environment variable name in `token_env`. Model credentials belong in the worker environment. The listener needs a model credential only for an endpoint visibility check or an authenticated provider probe.

Start the worker with the same configuration. Add its provider environment as required by your endpoint settings.

```sh
uv run --locked agentrelay --config /srv/agentrelay/agentrelay.toml worker
```

### Linux host with a private HTTPS proxy

Keep the listener on loopback and let a private HTTPS proxy terminate TLS. Set `allowed_hosts` to the exact authorities forwarded to the listener. Include the port when the client or proxy sends one.

```toml
[remote]
host = "127.0.0.1"
port = 8765
allowed_hosts = ["127.0.0.1:8765", "relay.example.test"]

[remote.clients.client]
token_env = "AGENTRELAY_MCP_TOKEN"
workspaces = ["demo"]
can_submit = true
can_cancel = true
```

```sh
docker run --name agentrelay-mcp --network host \
  --user "$(id -u):$(id -g)" --read-only --cap-drop=ALL \
  --security-opt no-new-privileges \
  --env-file /srv/agentrelay/remote.env \
  --mount type=bind,src=/srv/agentrelay/agentrelay.toml,dst=/etc/agentrelay/agentrelay.toml,readonly \
  --mount type=bind,src=/srv/agentrelay/state,dst=/srv/agentrelay/state \
  --mount type=bind,src=/srv/git/demo,dst=/srv/git/demo,readonly \
  ghcr.io/simeononsecurity/agentrelay-mcp:latest
```

Point the proxy to `http://127.0.0.1:8765/mcp`. Connect the client at the proxy's HTTPS `/mcp` URL with its bearer token. The listener container needs no Docker socket. Give the worker access to Docker only when its configured sandbox jobs require it.

### Bridge networking with TLS inside the container

Replace `--network host` with `--publish 127.0.0.1:8765:8765`. Mount a dedicated TLS directory read-only at `/etc/agentrelay/tls` and make the key readable to the listener UID. Set the listener to `0.0.0.0` and set `tls_cert` and `tls_key` to the container paths. The `allowed_hosts` list must match the client's Host header. Use a certificate trusted by the MCP client and whose name matches the connection URL.

Endpoint probes run inside the listener. Use a model endpoint address reachable from the container and the worker if you need both to access it. On a bridge network, a container's loopback address belongs to the container.

For PostgreSQL, omit the SQLite state mount and supply the DSN in each process's environment. Mount the database CA certificate if your deployment uses a private CA.

## Verify and roll back

Open an authenticated MCP session and call `list_allowed_workspaces`. Submit a read-only job and follow `get_job_status` until the worker finishes. Before upgrading, drain active jobs and back up the shared SQLite state using a SQLite-aware tool. Use the previous image digest and its matching worker version for rollback. Review schema compatibility before reusing a database written by a newer release.
