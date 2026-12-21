# Delegate read-only MCP tools

Tool access starts disabled. A profile job needs a workspace grant, an approved model and an explicit `assignment.mcp` object. Ordinary text jobs, temporary checkouts, OpenCode runners and embedding roles have no access to these tools.

## Configure one lookup

Start with the `local` endpoint in [agentrelay.example.toml](../agentrelay.example.toml). Add these tables to the listener and worker configuration. Replace the fictional URL and tool name with a trusted Streamable HTTP MCP server or gateway. Keep live settings outside source control.

```toml
[profiles.guide]
role = "researcher"

[workspaces.reference]
text_only = true
retention_days = 1
profiles = ["guide"]
endpoints = ["local"]

[mcp_servers.manuals]
url = "https://docs.example.invalid/mcp"
token_env = "MANUALS_READ_TOKEN"
timeout_s = 15

[mcp_tools.find_manual]
server = "manuals"
name = "search_manuals"
description = "Search published product manuals for the approved topic."
bindings = { query = "topic" }
constants = { numResults = 3 }

[workspaces.reference.mcp]
max_calls = 2
max_seconds = 30
result_chars = 3000

[workspaces.reference.mcp.profiles]
guide = ["find_manual"]

[workspaces.reference.mcp.models]
local = ["local-coder"]
```

Grant the workspace and submission rights to the intended [remote clients](service-operations.md). Every submitter in a workspace shares the same profile grants. Use separate workspaces for different trust groups. Supply a dedicated read-only bearer token to the worker through the named environment variable. Omit `token_env` for a service with network-level authentication. Use HTTPS except for loopback development.

## Run a job

1. Use `list_agent_profiles` or `list_available_tools` to see aliases and required inputs. Check `get_tool_permissions` for the workspace's model and call limits. These tools read configuration. Downstream availability and quota require separate checks.
2. Optionally preview the selection through `request_tool_access` with `workspace`, `profile` and `mcp`. This preview makes no grant changes.
3. Call `submit_tool_enabled_job` or `submit_profile_job` with the following example.

```json
{
  "workspace": "reference",
  "task": "Check the reset procedure and cite the manual.",
  "assignment": {
    "profile": "guide",
    "mcp": {
      "inputs": {"topic": "Example thermostat factory reset"},
      "tools": ["find_manual"]
    }
  },
  "purpose": "test",
  "request_id": "test-manual-001"
}
```

4. Poll `get_job_status`. Verify `tool_history` or `get_job_tool_history` for evidence of a successful lookup. A completed answer alone proves no lookup. Use `get_tool_usage_report` for event counts by alias and outcome within your owner scope.

| Selection | Model access |
| --- | --- |
| Omit `mcp` | No delegated calls |
| Supply `mcp.inputs` alone | All granted aliases whose required inputs are present |
| Add `mcp.tools` | Only the named subset |
| Add `mcp.dynamic = true` | The model first requests individual aliases from the selected subset for this job |

Bindings map downstream argument names to caller input keys. Constants stay fixed. The model calls each lookup at most once with empty arguments. The worker rejects unapproved names, argument changes and unused inputs. A model-side request never expands the operator or caller grants. Each new job needs its own opt-in.

## Repository documentation

For mandatory evidence, see [required lookups and MCP health](operators.md#required-lookups). A researcher using delegated MCP must retrieve evidence before returning an answer.

For a permanent Git workspace, grant a `reasoner` or `architect` profile and public aliases only. Keep the existing checkout and file rules. Set `retention_days` and `profiles` on the workspace and configure the same MCP tables as above. Submit through `submit_workspace_job` with the built-in runner.

```json
{
  "workspace": "demo",
  "mode": "inspect",
  "task": "Compare the implementation with the published reference.",
  "assignment": {
    "profile": "architect",
    "mcp": {"inputs": {"topic": "published API reference"}, "tools": ["find_manual"]}
  }
}
```

The worker keeps local file calls separate from downstream lookups. File contents never become lookup arguments. The approved model sees both. Tool-enabled jobs skip overflow routes. Omit `assignment` for standard repository work. Use `url_hosts = ["docs.example.org"]` on a URL tool to restrict caller URLs to exact DNS names. Require redirect and address controls at the fetch service too.

## Private services

Bind a private service to an owner-only Unix socket with `url = "http://localhost/mcp"` and `unix_socket = "/run/example.sock"`. Socket permissions control access. The worker refuses a bearer token on this transport.

For project memory, dedicate a workspace and read-only service to each bank. Fix the bank on the service side. Expose a single query binding, keep the service credential outside the worker, disable sessions and restrict inference to approved local routes. Verify a cross-project alias fails before any upstream call. Leave automation tools ungranted until an operator verifies a specific workflow and its effects.

## Trust and limits

- A successful job means the model finished. Check `tool_history` for a `succeeded` event on each cited tool. When no delegated lookup succeeds, AgentRelay prefixes the answer with a warning. A local file read or an access grant alone does not count. Verify cited facts against the source even after a successful call.
- Review each downstream operation and restrict its credentials. The worker checks exact tool names, required and supplied argument names and read-only annotations at call time. Annotations are server claims. Grant only verified read operations. Keep shell, writes, further delegation and unrestricted history outside the allowlist. Use `allow_unannotated = true` only for an individually reviewed tool without a read-only hint. Explicit write or destructive hints still block calls.
- Keep public and private aliases in separate profiles with `visibility = "public"` or `"private"`. Choose model routes approved for every profile in the workspace. Visibility is a grouping rule. The operator controls where data goes.
- Only send approved lookup values. The worker sends bindings and constants to the tool. The model receives the job context, lookup inputs and bounded untrusted text. URL arguments ending in `url` require HTTPS DNS names. Enforce destination, DNS and redirect rules at the fetch service and network boundary.
- `counts_only = true` accepts a first line like `Devices: 3 total, 2 online, 1 offline.` and returns only the three validated numbers. Other formats fail closed.
- The worker limits time across calls and caps each response at 2 MB before text truncation. Job runtime, turn count and model budgets also apply. External service charges need separate provider-side controls.
- Tool events record aliases, timestamps and outcomes. Job inputs and answers follow workspace retention. Answers might quote results. Downstream services have independent logging policies.
- AgentRelay sends `User-Agent: AgentRelay/<version>` on HTTP requests and reports the package version during MCP initialization. Never use the header as proof of identity.
