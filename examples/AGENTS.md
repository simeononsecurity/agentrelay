# Delegate independent work with AgentRelay

Use the configured AgentRelay MCP server for bounded, independent assignments. Keep edits, approvals and final verification with the coordinator. Respect the user's data boundaries and any request to work alone. Use the tool names and parameter schemas advertised by your client. Some clients add a server prefix.

## Choose a route

1. Call `list_allowed_workspaces` and `list_inference_models`. Check the workspace, commit, permissions, model capabilities, context limit, credentials, health and capacity. Read subsequent catalog pages if needed.
2. Apply each explicit model requirement only to its named assignment. If the requested reviewer is missing, report the gap without substituting a model. Continue independent research, validation and analysis on approved routes. Honor broader restrictions when explicitly requested.
3. Call `recommend_delegation` with the workspace, category and estimated input and output tokens. Check `get_workspace_budget` before parallel or costly work. A recommendation reserves no capacity. Unknown cost does not mean free.
4. Prefer automatic routing within approved boundaries. For a required model, verify and supply both endpoint and model. Never relax privacy, spend, evidence or capability requirements to get a route.

## Select a worker skill

Check `list_agent_profiles` and `list_available_skills` for the chosen workspace and profile. When supported, include a short sanitized `task` with `recommend_delegation`. Exclude skill overhead from the input estimate. Check `suggested_skill` and the proposed profile against your requirements. Use `recommend_skills` if advice is absent. Choose only relevant procedures. A preset profile already selects its named skill. For a reproducible review, use `get_skill_details` and pin all selected versions in `assignment.skill_versions`. Use `assignment.skills` with `submit_profile_job`, `submit_tool_enabled_job` or a permanent built-in repository job. Simple routes default to compact instructions. Set `assignment.skill_variant` to override. Keep plain completions, embeddings, temporary grants and OpenCode runners skill-free. Confirm the returned routing versions. Skills grant no additional access. Supply evidence and required tool inputs separately.

## Submit and verify

- For repository inspection, verify the revision and file scope. Use `category="coding"` without a profile and `submit_workspace_job` with `mode="inspect"`. Check `get_repository_grant` and supply `grant_id` for temporary checkouts. Never substitute an unrelated checkout.
- For a self-contained question, choose an authorized text-only workspace and use `category="reasoning"` with `submit_text_completion`. Include only the sanitized facts needed. A text job has no repository access.
- For a required lookup, check `list_agent_profiles`, `list_available_tools` and `get_tool_permissions`. Recommend with `category="tools"`, profile and tool alias. In `submit_tool_enabled_job`, bind approved inputs and include each mandatory alias in both `assignment.mcp.tools` and `assignment.mcp.required`. Leave dynamic discovery off.
- Use one opaque `request_id` per unchanged submission. Mark real jobs `purpose="work"`. Mark probes `purpose="test"` with a `test-` ID. Supply your actual `orchestrator` label when supported.
- Save the returned job ID. Use `find_submission` after a lost response. Follow `get_job_status` or `wait_for_job` to a terminal state. Verify the selected model, revision, findings and checks. For required lookups verify each success in `get_job_tool_history` and inspect the evidence. Report gaps even when the job succeeds.

## Record skips once

Assign each independent task a random opaque identifier. Preserve the identifier, workspace and receipt across retries, handoffs and resumed turns. Repeated polls or an unchanged blocker do not create a new assignment.

When authorized, use `record_delegation_skip` once for a decision to leave work undelegated. Use the identifier as `request_id` and, where supported, `assignment_id`. Include the reporting workspace and orchestrator. Never send prompts, model names, paths or private identifiers in skip telemetry.

Choose the closest supported reason. Distinguish `pin_unavailable`, `capacity_busy`, `capability_missing` and `connectivity_failure`. Older servers accept `no_suitable_model` for the first three and `service_unavailable` for connectivity. After an outage, report only assignments still skipped. Do not count failed jobs, pending submissions or successful redirects as skips.

## Scheduling in AgentRelay 0.15+

Use `recommend_delegation` before each group. When `submit_slots` is zero, wait for a completion and refresh. Split large groups before submission. A rejected batch inserts no jobs. Reuse the same opaque ID only for an unchanged retry.

Prefer `preferred_model` for interchangeable local work when exposed. Preserve explicit endpoint and model pins, required evidence, privacy and spending restrictions. For automatic replica routes leave hard pins unset. Never send provider backend identifiers.
