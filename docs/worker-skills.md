# Worker skills

A skill adds a short procedure to an agent's system instructions. The orchestrator still supplies the task, evidence and constraints. The server checks grants, versions, context and budget. A skill grants no model, tool, network or filesystem access.

## Try a bundled skill

Add these entries to a configuration with an existing `local` endpoint. Merge existing tables instead of declaring them twice.

```toml
[profiles.critic]
role = "reviewer"

[workspaces.general]
text_only = true
endpoints = ["local"]
profiles = ["critic"]
skills.critic = ["opsec-review", "code-review", "research-verification"]
skill_endpoints = ["local"]
```

Run `agentrelay --config agentrelay.toml check-skills` before restarting the worker and MCP listener. The command checks configuration and prints each approved version without opening a database. Refresh the client tool catalog.

| Bundled skill | Use for |
| --- | --- |
| [opsec-review](../src/agentrelay/builtin_skills/opsec-review/SKILL.md) | Check publication material for disclosure risks without echoing private values. |
| [code-review](../src/agentrelay/builtin_skills/code-review/SKILL.md) | Identify defects, triggering inputs and regression tests. |
| [research-verification](../src/agentrelay/builtin_skills/research-verification/SKILL.md) | Compare claims with supplied evidence and flag conflicts or gaps. |

Call `submit_profile_job` with a fresh request ID for each distinct job. For example, try this synthetic test.

```json
{
  "workspace": "general",
  "task": "Review this function for boundary errors.",
  "purpose": "test",
  "request_id": "test-3de243bf32e04d169eb5130503a2ef83",
  "assignment": {
    "profile": "critic",
    "skills": ["code-review"],
    "skill_variant": "compact",
    "review_text": "def mean(values): return sum(values) / len(values)"
  }
}
```

## Add a private skill

1. From the configuration directory, run `agentrelay skill-init check-units --directory ../private-skills`. The command creates a new folder and refuses to overwrite an existing one.
2. Edit `../private-skills/check-units/SKILL.md`. Keep essential checks above the optional marker. Full mode includes both sections.
3. Set `skills_dir = "../private-skills"` at the top of the TOML file, before any tables. Add `"check-units"` to the existing `skills.critic` array. Files without a grant stay unloaded.
4. Run `agentrelay check-skills`. Drain queued work and restart matching services with the same files. In Docker, mount the private folder read-only for each process loading this configuration. Keep private skills outside source trees, images and writable checkouts.

```markdown
---
name: check-units
description: Check measurement units and conversions in supplied tables.
---
Report inconsistent units and cite the affected row. Never guess a missing unit.
<!-- detail -->
Recalculate each conversion. State the rounding precision and source units.
```

Use a dedicated trusted directory. Paths are relative to the config file. The loader accepts a restricted SKILL.md format with required single-line fields `name` and `description` and optional single-line `license` and `attribution` (240 characters each). Use a lowercase letter followed by up to 62 lowercase letters, digits, underscores or hyphens. The name must match the folder. Bundled names are reserved. Keep descriptions under 241 characters, the body within 4,096 characters and the UTF-8 file within 8,192 bytes. The loader rejects links and non-regular files. No scripts, imports, templates or auxiliary files run.

Treat skill authors as trusted prompt authors. Review content before granting access. Names, descriptions, license and attribution are visible to authorized clients. Instructions reach the selected model and might appear in model output. Never include secrets. Set `skill_endpoints` to restrict these jobs to specific approved endpoints. Otherwise normal workspace routes apply. Tool, model, input and permission checks still apply.

## Import a reviewed bundle

Use a private, operator-owned directory for installed versions. Only the operator CLI reads the source. Workers load the active snapshot at startup. No polling, network fetch, package installation or server-side import tool runs.

For a first trial, use the [ten example procedures](../examples/worker-skills/README.md) from a source checkout. Add these top-level keys before any tables. Merge the final line into the existing workspace in the example above.

```toml
skills_dir = "../private-skills"
skill_sources.reviews.path = "examples/worker-skills"
skill_sources.reviews.names = ["verify-agent-work", "testing-patterns"]
# Optional for a trusted local Git checkout, including a subdirectory.
# skill_sources.reviews.revision = "<full lowercase Git commit ID>"

[workspaces.general]
# Keep the rest of the workspace settings.
skills.critic = ["code-review", "verify-agent-work", "testing-patterns"]
```

1. Review the source directory, permissions, provenance, licensing and instructions. Paths resolve from the config directory. A Git pin reads committed blobs only. Without a pin, the importer reads current files, including uncommitted changes. Use trusted checkouts and protect the path and its parent directories against other writers.
2. Run the preview below. Compare each printed file SHA-256 with the exact bytes you reviewed. The final bundle digest covers the source alias, revision and complete set of file contents. A mismatch on apply stops activation.
3. Apply the reviewed bundle, validate the configuration and restart all processes after the queue drains. In containers, mount the private store read-only. Source checkout access stays with the operator.

```sh
agentrelay --config agentrelay.toml skill-import reviews
agentrelay --config agentrelay.toml skill-import reviews --apply "$REVIEWED_SHA256"
agentrelay --config agentrelay.toml check-skills
```

Use one source alias per independent set of grants. Up to 64 names per source and 256 unique managed names total. Imports preserve each SKILL.md, including optional license and attribution fields. The importer ignores passive README, LICENSE, LICENSE.md, NOTICE and agents/openai.yaml files. Keep any required license texts and notices separately. Never distribute third-party materials without permission.

The preview rejects unknown metadata, scripts, executable files, links, extra resources, dependency declarations and common references to external commands. Static checks do not prove safety or compatibility. Review prose for hidden requirements and instructions outside the assignment. Adapt complex skills into standalone procedures before import.

## Update or roll back

Keep the same source alias and name list. For a pinned checkout, review a new commit and update the pin first. A successful sync changes one atomic pointer for the entire source. Running workers keep their loaded instructions. Drain the queue, compare versions and restart the worker, listener and dashboard together.

```sh
agentrelay --config agentrelay.toml skill-sync reviews
agentrelay --config agentrelay.toml skill-sync reviews --apply "$NEW_REVIEWED_SHA256"
agentrelay --config agentrelay.toml skill-history reviews
agentrelay --config agentrelay.toml skill-rollback reviews "$PREVIOUS_SHA256"
agentrelay --config agentrelay.toml check-skills
```

Rollback verifies saved bytes and the configured names without consulting the source. Restore the corresponding Git pin before a future refresh. Keep backups of the private directory and config. Saved versions persist until the operator removes them. New skill versions invalidate prior pins. Refresh catalog entries before submitting more work.

## Share a skill with a host

Use [Skills over MCP](skills-over-mcp.md) to publish an exact reviewed version. Skip publication for worker-only instructions.

## Orchestrator workflow

| Call | Inputs and behavior |
| --- | --- |
| `recommend_delegation` | Add a short sanitized `task` to receive an optional `suggested_skill` with name, version, variant and token estimate. Input estimates should exclude skill overhead. Check the returned profile and route before accepting. |
| `list_available_skills` | Pass `workspace` and `profile`. Returns names, descriptions, SHA-256 versions, estimated prompt tokens, endpoint scope and preset status. |
| `get_skill_details` | Add `skill` to inspect one grant. The API omits instruction bodies. |
| `recommend_skills` | Add `task` for local keyword matching. Empty results mean no match. Recommendations never modify jobs. |
| `get_skill_performance` | Add optional `days` (default 7) and `purpose` (default work). Returns up to 100 groups, largest first. |

Select up to three distinct names in `assignment.skills`. Models configured with `preferred_for = "simple"` use compact instructions by default. Other models use full instructions. Set `skill_variant` to `full` or `compact` for an explicit override. Without a detail marker both variants use identical text. For reproducibility, pass `assignment.skill_versions` mapping every selected name to the exact digest from discovery. A mismatch fails before submission. The worker snapshots approved files at startup. Changing a granted file changes the worker configuration fingerprint. Drain first to avoid stranded jobs or invalidated linked sessions.

For a dedicated, opt-in profile, set `preset_skill = "code-review"` in its profile table and grant the same name to that profile in each workspace. Selecting this profile always applies the preset. Keep a separate plain profile for baseline runs. Ordinary profiles never infer skill selection from task text. Repeat selection on each linked turn.

Use `submit_profile_job`, `submit_tool_enabled_job` or `submit_workspace_job` on permanent built-in repository jobs. Repository skills require an architect or reasoner profile. Temporary grants, OpenCode, embeddings and plain text completions do not load skills. For required retrieval, supply [explicit tool grants and required aliases](delegated-tools.md) separately.

Inspect `get_job_status` under `routing` for `skill_versions`, `skill_variant` and `skill_input_tokens_estimate`. Estimates describe one copy of the instructions. Provider token totals include the full request and any retries. Performance groups count routed successes and failures by profile, endpoint, model, mode, version bundle and variant. Empty versions denote an unskilled baseline. Cancelled or interrupted jobs and pre-dispatch failures do not count. Compare matched tasks using `purpose="test"` on the same route. Score evidence and correctness independently. A completed job alone does not establish accuracy.

## Compare two answers

Choose one plain profile. Run two standalone `purpose="test"` jobs with identical inputs, model pins and settings. Give each a distinct request ID. Add a skill only to the second job. Grade both answers against the same rubric before recording scores. For example, assign 40 points for correctness, 40 for supporting evidence and 20 for completeness.

```sh
agentrelay --config agentrelay.toml skill-score "$BASELINE_ID" "$SKILLED_ID" --baseline-score 60 --score 80
```

Only an operator records integer scores from 0 to 100. Both jobs must have succeeded, retain their results and match on owner, configuration, commit, route, task and profile. Live lookups, retries, continuations, evaluation batches and reused jobs are excluded. The scores do not affect routing.

Open **Skills** in the [dashboard](operators.md#activity-dashboard). Select **Tests only** to see paired scores. Each pair counts once under the skilled job's date. The table shows the 100 largest skilled groups. Adoption uses all routed successes and failures in the selected window. Added tokens estimate a single copy of the instructions. Unrated means no matched scores. Repeat with representative cases before drawing quality conclusions.

[Profiles](profiles.md) · [Client-side skills](../README.md#agent-instructions-and-skills) · [Release guide](release-0.13.md)
