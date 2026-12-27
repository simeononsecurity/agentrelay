# AgentRelay 0.14.0

Share reviewed worker instructions with hosts supporting [Skills over MCP](skills-over-mcp.md). Publication defaults to off. Existing job clients keep using `/mcp` and the `mcp` command.

| Feature | Behavior |
| --- | --- |
| Local stdio | `agentrelay mcp-skills` serves the published skills from your configuration. |
| Streamable HTTP | `POST /mcp/skills` requires a static bearer client with `can_read_skills = true`. Each client sees published skills from its assigned workspaces. |
| Version control | Pin a document by SHA-256. A changed file stays hidden after reload until you approve the new digest. |
| Integrity | `skills/list` and `skills/get` return matching manifests. Verify the bytes from `resources/read` against the digest and size. |

The extension uses MCP revision `2026-07-28`. Hosts need support for the Skills extension. Each publication shares the full SKILL.md, including the detail section. This release serves single-file documents only. OIDC credentials for the job endpoint do not grant access to the skills endpoint.

## Upgrade

1. Drain jobs and back up configuration, state and private skills. Schema 7 stays unchanged from 0.11.0. Earlier versions need the [schema 7 upgrade](release-0.11.md#upgrade).
2. Upgrade the worker, listener and dashboard together. Keep the existing configuration for worker-only use.
3. For host access, [review and pin one document](skills-over-mcp.md#publish-one-exact-version). Run `agentrelay check-skills` and restart the listener. Grant HTTP access only to intended clients.
4. Verify readiness and run the [discovery and read checks](skills-over-mcp.md#wire-check). Confirm unauthorized clients receive no content.

To stop sharing, remove publication pins and restart the server. For software rollback, drain jobs and restore the prior code and configuration, including removal of the new settings. Hosts retain previously downloaded documents.

[Release history](releases.md)
