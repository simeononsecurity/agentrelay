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

Use a dedicated trusted directory. Paths are relative to the config file. The loader accepts a restricted SKILL.md format with two single-line front matter fields, `name` and `description`. Use a lowercase letter followed by up to 62 lowercase letters, digits, underscores or hyphens. The name must match the folder. Bundled names are reserved. Keep descriptions under 241 characters, the body within 4,096 characters and the UTF-8 file within 8,192 bytes. The loader rejects links and non-regular files. No scripts, imports, templates or auxiliary files run.

Treat skill authors as trusted prompt authors. Review content before granting access. Names and descriptions are visible to authorized clients. Instructions reach the selected model and might appear in model output. Never include secrets. Set `skill_endpoints` to restrict these jobs to specific approved endpoints. Otherwise normal workspace routes apply. Tool, model, input and permission checks still apply.

## Orchestrator workflow

| Call | Inputs and behavior |
| --- | --- |
| `list_available_skills` | Pass `workspace` and `profile`. Returns names, descriptions, SHA-256 versions, estimated prompt tokens, endpoint scope and preset status. |
| `get_skill_details` | Add `skill` to inspect one grant. The API omits instruction bodies. |
| `recommend_skills` | Add `task` for local keyword matching. Empty results mean no match. Recommendations never modify jobs. |
| `get_skill_performance` | Add optional `days` (default 7) and `purpose` (default work). Returns up to 100 groups, largest first. |

Select up to three distinct names in `assignment.skills`. Use `skill_variant` of `full` (default) or `compact`. For reproducibility, pass `assignment.skill_versions` mapping every selected name to the exact digest from discovery. A mismatch fails before submission. The worker snapshots approved files at startup. Changing a granted file changes the worker configuration fingerprint. Drain first to avoid stranded jobs or invalidated linked sessions.

For a dedicated, opt-in profile, set `preset_skill = "code-review"` in its profile table and grant the same name to that profile in each workspace. Selecting this profile always applies the preset. Keep a separate plain profile for baseline runs. Ordinary profiles never infer skill selection from task text. Repeat selection on each linked turn.

Use `submit_profile_job`, `submit_tool_enabled_job` or `submit_workspace_job` on permanent built-in repository jobs. Repository skills require an architect or reasoner profile. Temporary grants, OpenCode, embeddings and plain text completions do not load skills. For required retrieval, supply [explicit tool grants and required aliases](delegated-tools.md) separately.

Inspect `get_job_status` under `routing` for `skill_versions`, `skill_variant` and `skill_input_tokens_estimate`. Estimates describe one copy of the instructions. Provider token totals include the full request and any retries. Performance groups count routed successes and failures by profile, endpoint, model, mode, version bundle and variant. Empty versions denote an unskilled baseline. Cancelled or interrupted jobs and pre-dispatch failures do not count. Compare matched tasks using `purpose="test"` on the same route. Score evidence and correctness independently. A completed job alone does not establish accuracy.

[Profiles](profiles.md) · [Client-side skills](../README.md#agent-instructions-and-skills) · [Release guide](release-0.12.md)
