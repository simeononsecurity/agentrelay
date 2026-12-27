# AgentRelay 0.13.0

Review, select and measure worker skills independently of software releases.

| Feature | How to use |
| --- | --- |
| [Import and compatibility checks](worker-skills.md#import-a-reviewed-bundle) | Preview approved directories or pinned local Git trees. Review dependencies, permissions and file versions before applying the bundle digest. |
| [Ten examples](../examples/worker-skills/README.md) | Choose individual procedures for troubleshooting, design, tests, evidence, comparisons and privacy. |
| [Route advice](worker-skills.md#orchestrator-workflow) | Include a sanitized task in `recommend_delegation`. Review the optional skill, profile, version and token estimate. |
| Compact instructions | Models marked `preferred_for = "simple"` use the short checklist unless the request specifies a variant. |
| [Skills dashboard](worker-skills.md#compare-two-answers) | Compare adoption, success, prompt overhead and operator scores on matched tests. |
| [Private updates](worker-skills.md#update-or-roll-back) | Review a new bundle with `skill-sync`, inspect saved digests and restore an earlier version with `skill-rollback`. |

## Upgrade

1. Drain the queue. Back up the database, private skill store and configuration. Schema 7 stays unchanged from 0.11.0. Older versions require the [schema 7 upgrade](release-0.11.md#upgrade).
2. Upgrade the worker, listener and optional dashboard together. Existing grants stay in place. To keep full instructions on simple routes, set `assignment.skill_variant` to `full`.
3. Import only reviewed sources. Run `agentrelay check-skills` and compare digests on all hosts. The operator CLI manages private versions. No automatic updates or new model and tool permissions apply.
4. Start the worker first. Verify readiness, refresh MCP discovery and run a test job. Use [the client example](../examples/AGENTS.md) to update orchestration guidance.
5. For software rollback, drain jobs and restore matching configuration, code and private files. Preserve newly submitted work before restoring any database backup.

[Release history](releases.md)
