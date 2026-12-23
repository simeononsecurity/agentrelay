# AgentRelay 0.10.0

Find out whether a failed job stopped at retrieval, inference or verification. The dashboard now shows counts and success rates for each stage. Answers without recorded checks stay unscored for verification.

| Change | Behavior |
| --- | --- |
| [Task routing](operators.md#adaptive-output-and-recovery) | Prefer different local models for simple and complex work. Model pins, permissions and capability filters still apply. |
| [Output limits](operators.md#adaptive-output-and-recovery) | Allow one same-route continuation after an eligible length stop on OpenAI-compatible endpoints. Each call needs room in the original budget and deadline. |
| [Recovery and vision](operators.md#adaptive-output-and-recovery) | Retry the first transient model failure once using existing evidence or a sanitized image. Vision estimates include processing, GPU availability and model load. |
| [Broker status](operators.md#broker-health) | Probe configured backends before dispatch. View individual states in the model catalog and Capacity table. |
| [Empty lookups](operators.md#adaptive-output-and-recovery) | Pause an alias after three consecutive empty work results in ten minutes for one caller and workspace. Required evidence stays mandatory. |
| [Dashboard](operators.md#success-by-stage) | Compare retrieval, inference and verified answers across workspaces. Filter production work separately from tests. |

## Profile sandbox security update

Rebuild the optional [profile sandbox](profiles.md) and update its pinned image ID. The build uses the [upstream Pillow fix](https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08) for [CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9). The affected ImageMath operations are unused by AgentRelay. The build pins a development revision pending a patched stable wheel. Compilation runs offline in a separate build stage.

## Upgrade

1. Drain the queue and back up configuration and state. Version 0.9.0 uses the same database schema.
2. Upgrade the worker, listener and dashboard together. Refresh MCP tool discovery. Strict clients should accept the new route reason and broker state.
3. Review the [configuration example](../agentrelay.example.toml). Routing preferences, extra calls, broker probes and lookup pauses require explicit configuration. Restrict retries to trusted local endpoints with matching data permissions and no marginal charge.
4. Verify readiness, a small delegation and the dashboard. For a shared proxy, confirm the proxy excludes unhealthy backends. AgentRelay controls selection at the endpoint level.

[All release notes](releases.md)
