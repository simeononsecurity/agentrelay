# AgentRelay 0.12.0

Add optional, reusable instructions to delegated jobs. Existing configurations keep their current behavior.

| Feature | Getting started |
| --- | --- |
| [Three bundled skills](worker-skills.md#try-a-bundled-skill) | Enable OPSEC review, code review or research verification per workspace and profile. |
| [Private skills](worker-skills.md#add-a-private-skill) | Create a SKILL.md with `agentrelay skill-init` and validate grants with `agentrelay check-skills`. |
| [Four MCP tools](worker-skills.md#orchestrator-workflow) | List, inspect and recommend skills. Compare routed outcomes by model, version and variant. |
| Reproducible assignments | Choose compact or full instructions, pin versions and check the recorded routing metadata. |

## Upgrade

1. Drain the queue and back up configuration, private skills and database. Schema 7 stays unchanged from 0.11.0. Earlier releases need the [schema 7 upgrade](release-0.11.md#upgrade).
2. Upgrade the worker, listener and dashboard together. Mount the same reviewed skill files read-only wherever configuration loads. Run `agentrelay check-skills` on each host and compare versions.
3. Start the worker first. Verify readiness, refresh MCP tool discovery and run a test assignment. A skill adds no permissions. Keep sensitive instructions off external routes.
4. For rollback, drain jobs before stopping services. Restore matching configuration, code and skill files. Preserve a consistent snapshot of new jobs before restoring older state.

[Release history](releases.md)
