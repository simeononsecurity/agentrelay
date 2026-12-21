# AgentRelay 0.7.0

| Change | How to use the feature |
| --- | --- |
| Read-only MCP tools | Grant exact aliases and model routes per workspace. Bind inputs before submission. Enable lookups per profile job. |
| Permission preview | Inspect available tools and preview a restricted subset before queuing work. Dynamic requests stay within the approved subset. |
| Call history | Check tool outcomes in job status or request a usage report. Tool events omit arguments and responses. |
| HTTP identification | Outbound requests use `AgentRelay/<version>`. MCP clients and servers report the installed package version during initialization. |

## Upgrade

1. Drain jobs and back up the queue and configuration. Update the worker and listener together. Existing workspaces start with delegated tools disabled.
2. Refresh client discovery. Expect 34 canonical tools, plus 13 compatibility aliases in the default catalog.
3. For optional lookups, follow the [delegated tools guide](delegated-tools.md). Review upstream permissions and charges, set retention, and restrict models to approved destinations.
4. Submit a synthetic test with `purpose="test"`. Check the lookup outcome and confirm an ungranted alias fails before using real data.

[All release notes](releases.md)
