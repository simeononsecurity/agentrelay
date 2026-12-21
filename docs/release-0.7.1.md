# AgentRelay 0.7.1

Repository agents now support opt-in public reference lookups. A warning flags answers when no delegated lookup succeeded.

| Change | Operator guidance |
| --- | --- |
| Repository lookups | Use `assignment.profile` and `assignment.mcp` on built-in inspection and proposal jobs in permanent workspaces. Only public reference tools qualify. |
| URL restrictions | Set `url_hosts` for exact DNS names on bound URL inputs. Keep redirect and address controls on the downstream fetch service. |
| Local MCP services | Use an absolute `unix_socket` path with `http://localhost/mcp`. Restrict access through socket permissions and omit bearer tokens. |
| Source verification | Check `tool_history` for each required lookup. One successful lookup suppresses the warning even when other calls fail. |

## Upgrade

1. Rename any delegated aliases named `list_files`, `read_file`, `write_file` or `delete_file`. These names now belong exclusively to repository tools. Update grants and client requests together.
2. Drain jobs, back up configuration and queue data, and update the worker and listener together. Refresh the MCP client catalog.
3. Keep existing grants or [configure repository lookups](delegated-tools.md#repository-documentation). Test one approved lookup and one denied request before enabling real workloads.

[All release notes](releases.md)
