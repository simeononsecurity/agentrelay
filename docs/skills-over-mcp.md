# Skills over MCP

AgentRelay serves the [official Skills extension](https://modelcontextprotocol.io/extensions/skills/overview) as a separate read-only server. Use a host supporting the [beta specification](https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx) and MCP revision `2026-07-28`. Existing clients keep using `/mcp` or the `mcp` stdio command for job submission.

| Connection | Entry point | Visibility |
| --- | --- | --- |
| Local stdio | `agentrelay --config agentrelay.toml mcp-skills` | All explicitly published versions in this configuration. Use a separate config for a narrower local catalog. |
| Authenticated Streamable HTTP | `POST /mcp/skills` on the existing `mcp-http` listener | Only published versions in the static bearer client's workspaces. Requires `can_read_skills = true`. |
| Worker procedures | [Existing MCP tools](worker-skills.md#orchestrator-workflow) | Metadata, version pins and execution on a worker. No publication required. |

The extension transmits the full SKILL.md, including the detail section and attribution. Publish only material approved for every receiving host and its downstream processing. Worker endpoint limits do not follow a downloaded document. A read grants no execution privileges and submits no job.

## Publish one exact version

1. Configure a [workspace and profile grant](worker-skills.md#try-a-bundled-skill). Run `agentrelay --config agentrelay.toml check-skills` and review the exact file and SHA-256.
2. Merge the publication pin into the existing workspace. For HTTP, add a dedicated static client or opt in an existing one. The example uses the bundled `code-review` file. Verify the digest against your installation before enabling publication.

```toml
[workspaces.general]
# Keep existing workspace settings and grants.
skills.critic = ["code-review"]
published_skills.code-review = "d4a2942a053d77a87c235e01bcf4a32332c1d24518a5ea0ecb3c999ac9f18c11"

# Only for HTTP. Supply a separate random bearer token through the environment.
[remote.clients.reader]
token_env = "AGENTRELAY_SKILL_READER_TOKEN"
workspaces = ["general"]
can_read_skills = true
can_submit = false
can_cancel = false
```

3. Run `check-skills` again. Confirm the published digest. Restart the listener or stdio process to load the new snapshot. For HTTP, follow the [private listener setup](service-operations.md) and allow the new path only on the intended gateway. Existing OIDC tokens target `/mcp` and are excluded from the separate skills endpoint. An HTTP deployment without publication settings or opted-in clients returns 404.
4. After a private update, a changed version stays withheld on reload until you review the file and replace the publication pin. Remove the pin and restart to stop serving a document. Previously downloaded files stay with their recipients.

## Wire check

Send these requests individually. For HTTP, send a bearer token, `Content-Type: application/json`, `Accept: application/json, text/event-stream`, `MCP-Protocol-Version: 2026-07-28` and `Mcp-Method` matching each request. For `resources/read`, also send `Mcp-Name` matching the exact URI. For stdio, send one JSON object per line.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
{"jsonrpc":"2.0","id":2,"method":"skills/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
{"jsonrpc":"2.0","id":3,"method":"skills/get","params":{"uri":"skill://code-review/SKILL.md","_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
{"jsonrpc":"2.0","id":4,"method":"resources/read","params":{"uri":"skill://code-review/SKILL.md","_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
```

Expect `capabilities.extensions["io.modelcontextprotocol/skills"]` and the resources capability. The list and get results include matching frontmatter and one manifest entry. Check the returned text as UTF-8 bytes against both `size` and the `sha256:` digest before use. Verify the source separately. Keep cache entries private to each authorization context.

## Scope

- One static SKILL.md per skill, up to 256 unique published files in one page. No scripts, supporting assets, optional directory reads or remote skill installation.
- Use lowercase hyphen-separated names and unambiguous single-line string fields. Quote YAML scalar values such as `"true"`. The [worker format](worker-skills.md#add-a-private-skill) limits still apply.
- The extension supports `resources/list`, `resources/templates/list` (empty) and `ping`. Hidden and unknown URIs return the same invalid-parameters error. Audit records omit document text, URIs and bearer tokens.
- The extension uses modern per-request metadata. A host limited to the older `initialize` handshake should use the existing AgentRelay tools. No gateway translation or automatic skill activation is assumed.
