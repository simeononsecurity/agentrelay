import asyncio
import time
from hashlib import sha256
from typing import Annotated, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, grants, profiles, skills, tool_access
from .batches import BatchId, BatchItem, BatchReport, BatchRequest, BatchService
from .config import MAX_ENDPOINTS, MAX_MODELS, Complexity, ModelId, Name
from .controls import BudgetStatus, budget_status
from .delegation import (
    DelegationReport,
    ReportDays,
    SkipReason,
    SkipReceipt,
    delegation_report,
    record_skip,
)
from .domain import (
    Assignment,
    EmbeddingText,
    EmbeddingTexts,
    JobDetail,
    JobId,
    JobProgress,
    JobRequest,
    JobsPage,
    Orchestrator,
    Patch,
    ProbeInfo,
    Purpose,
    RelayError,
    RequestId,
    RouteInfo,
    Runner,
    Status,
    SubmissionLookup,
    Task,
    TaskClass,
    ToolEvent,
    ToolRequest,
    TopK,
    WorkspaceInfo,
)
from .evidence import EvaluationReport, evaluation_report, submit_evaluation
from .planning import Recommendation, recommend
from .remote import audit, current_client
from .routing import catalog_health
from .scorecards import (
    ScorecardDays,
    ScorecardLimit,
    ScorecardPageToken,
    ScorecardReport,
    scorecards,
)
from .service import Relay
from .workspace import current_commit

READ_LOCAL = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
READ_PROVIDER = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
QUEUE_JOB = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
CANCEL_JOB = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=True,
    openWorldHint=False,
)


def create_server(relay: Relay, *, remote: bool = False, canonical_only: bool = False) -> FastMCP:
    server = FastMCP(
        "AgentRelay",
        stateless_http=remote,
        json_response=remote,
        instructions=(
            "Check list_allowed_workspaces and list_inference_models for scope and guidance. "
            "Check workspace_health and gpu_admission first. Avoid busy or failing routes. "
            "Use recommend_delegation for task-specific estimates. Check get_mcp_health "
            "and set assignment.mcp.required for mandatory lookups. "
            "Lower priority numbers win. Omit endpoint and model for automatic routing, "
            "or pin both to choose a specific approved route. "
            "Use submit_workspace_job, then get_job_status or wait_for_job. "
            "For sanitized reasoning without repository access choose a text_only workspace "
            "and submit_text_completion. For specialized roles use list_agent_profiles then "
            "submit_profile_job. Use get_repository_grant before temporary inspection. "
            "For opt-in read-only MCP calls inspect list_available_tools, then supply "
            "assignment.mcp.inputs and optional tools. Only send approved lookup values. "
            "For embeddings or ranking check list_agent_profiles for create_embeddings, "
            "semantic_search and find_similar_jobs. All three return job IDs. "
            "Set orchestrator to your client type when available. Use purpose=test for "
            "validation. Report a skipped delegation with "
            "record_delegation_skip. Reuse an opaque assignment_id across resumed turns. "
            "Use submit_job_batch for independent jobs on one Git commit. "
            "Respect submit_slots, wait for completion when zero. Use preferred_model for "
            "interchangeable local tasks, endpoint and model for mandatory pins. "
            "Use get_job_patch to review a proposal and its checks. "
            "Use a stable request_id on retries and find_submission to recover lost IDs. "
            "Use get_job_progress for a compact status without model output."
        ),
    )

    # FastMCP 1.x otherwise announces the SDK version during initialization.
    server._mcp_server.version = __version__

    def register(name: str, annotations: ToolAnnotations):
        def decorate(function):
            title = name.replace("_", " ").capitalize()
            server.tool(name=name, title=title, annotations=annotations)(function)
            if not canonical_only and name != function.__name__:
                server.tool(
                    name=function.__name__,
                    title=f"{title} (compatibility alias)",
                    description=f"Compatibility alias for {name}. {function.__doc__}",
                    annotations=annotations,
                )(function)
            return function

        return decorate

    def authorize(
        action: str,
        *,
        workspace: str | None = None,
        target: str | None = None,
        scoped: bool = False,
        right: Literal["submit", "cancel", "local"] | None = None,
    ):
        if not remote:
            relay.sweep_retention()
            return None
        client = current_client()
        if client is None:
            raise RelayError("authenticated client context is required")
        allowed = (
            (not scoped or workspace in client.workspaces)
            and right != "local"
            and (right != "submit" or client.can_submit)
            and (right != "cancel" or client.can_cancel)
        )
        audit(
            relay.store,
            client,
            action,
            workspace if workspace in client.workspaces else None,
            target,
            "allowed" if allowed else "denied",
        )
        if not allowed:
            raise RelayError("client is not authorized for this operation")
        relay.sweep_retention()
        return client

    def owner_for(client, workspace: str | None) -> str | None:
        if client is None:
            return None
        config = relay.settings.workspaces.get(workspace) if workspace else None
        if config and (config.text_only or config.temporary):
            return client.owner or "text:" + client.id
        return client.owner

    def resource_workspace(table: Literal["jobs", "batches"], resource_id: str) -> str | None:
        client = current_client() if remote else None
        if client is None:
            return None
        with relay.store.connect() as conn:
            row = conn.execute(
                f"SELECT workspace, owner FROM {table} WHERE id = ?",
                (resource_id,),
            ).fetchone()
        return row[0] if row and row[1] == owner_for(client, row[0]) else None

    def purpose_for(request_id: str | None, purpose: Purpose) -> Purpose:
        # Older gateways can label validation before they refresh their argument schema.
        return "test" if request_id and request_id.startswith("test-") else purpose

    def endpoints_for(client) -> frozenset[str]:
        return frozenset(
            endpoint
            for workspace in client.workspaces
            for endpoint in relay.settings.workspaces[workspace].endpoints
        )

    def scoped_key(client, workspace: str, request_id: str | None) -> str | None:
        if client is None or request_id is None:
            return request_id
        identity = client.owner or client.id
        digest = sha256(f"{identity}\0{workspace}\0{request_id}".encode()).hexdigest()
        return "remote:" + digest

    @register("list_inference_models", READ_LOCAL)
    def list_models(
        endpoint: Name | None = None,
        offset: Annotated[int, Field(ge=0, le=MAX_ENDPOINTS * MAX_MODELS)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        workspace: Name | None = None,
    ) -> list[RouteInfo]:
        """Check workspace_health, broker_health and gpu_admission before routing.
        Match preferred_profiles before preferred_for on healthy models.
        Broker checks require one ready alias. Compare global_active with global_capacity.
        gpu_conflict marks overlapping pool resources. Eligible unpinned text jobs
        may use an isolated replica. Check recommend_delegation for placement.

        Prefer proven alternatives or leave both pins unset. Unknown is not ready evidence.
        Recent samples measure provider availability, not answer quality. Pins override advice.

        Compare pricing in USD microdollars per million tokens. Null means unknown.
        Reference prices are for comparison only. Explicit routes require an endpoint pin.
        When require_model_pin is true, pin both endpoint and model. Respect public_only.
        Overflow routes are scheduler-only. Only vision=true accepts image profile jobs.
        Non-null embedding_dimensions marks embedding-only models. Never use them for chat.
        Check workspace scope, overflow rules and context first.
        Increase offset to page through results.
        """
        client = authorize(
            "list_inference_models", workspace=workspace, scoped=workspace is not None
        )
        endpoints = overflow = None
        scopes = client.workspaces if client else relay.settings.workspaces.keys()
        if workspace is not None:
            if workspace not in scopes:
                raise RelayError("unknown workspace")
            scopes = [workspace]
        if client is not None or workspace is not None:
            endpoints = {n for w in scopes for n in relay.settings.workspaces[w].endpoints}
            overflow = {
                (policy.endpoint, model)
                for name in scopes
                if (policy := relay.settings.workspaces[name].overflow)
                for model in policy.models
            }
        routes = relay.model_catalog(
            endpoint=endpoint, grants=endpoints, overflow=overflow, offset=offset, limit=limit
        )
        if routes:
            catalog_health(
                relay.store, relay.settings, routes, {w: owner_for(client, w) for w in scopes}
            )
        return routes

    discovery_slots = asyncio.Semaphore(4)

    async def resolve_head(item: WorkspaceInfo) -> None:
        # Bound the entire lookup, including time spent waiting for a Git slot.
        try:
            async with asyncio.timeout(3), discovery_slots:
                item.commit = await current_commit(relay.settings.workspaces[item.name])
        except (RelayError, OSError, ValueError):
            # Keep other workspaces visible without disclosing paths or Git errors.
            item.commit = None

    @register("list_allowed_workspaces", READ_LOCAL)
    async def list_workspaces() -> list[WorkspaceInfo]:
        """List permissions. Text-only workspaces have no repository. Check profile grants."""
        client = await asyncio.to_thread(authorize, "list_allowed_workspaces")
        visible = [
            item for item in relay.workspaces() if client is None or item.name in client.workspaces
        ]
        await asyncio.gather(
            *(resolve_head(item) for item in visible if not item.text_only and not item.temporary)
        )
        return visible

    @register("recommend_delegation", READ_LOCAL)
    def recommend_delegation(
        category: TaskClass,
        workspace: Name | None = None,
        profile: Name | None = None,
        tool: Name | None = None,
        input_tokens: Annotated[int, Field(ge=0, le=10_000_000)] | None = None,
        output_tokens: Annotated[int, Field(ge=0, le=10_000_000)] | None = None,
        complexity: Complexity | None = None,
        task: Task | None = None,
        preferred_model: ModelId | None = None,
    ) -> list[Recommendation]:
        """Suggest approved automatic routes. No inference. Supply both token counts for USD
        microdollar estimates. Null means unknown. Verify project identity before submission.
        For tools, pass category=tools and an alias. For reviewer, document or analyst,
        pass category=reasoning and the explicit profile. Supply complexity for simple
        extraction or complex reasoning. Pass a sanitized task for a local suggested_skill.
        Samples measure first attempts. A null sample_profile means category history.
        estimated_timeout_s covers a reasoning request before attachment or queue adjustments.
        submit_slots is remaining workspace submission room. Zero means wait for completion.
        Exclude skill tokens from input_tokens. Advice never attaches skills or reserves capacity.
        """
        client = authorize(
            "recommend_delegation", workspace=workspace, scoped=workspace is not None
        )
        names = client.workspaces if client else relay.settings.workspaces.keys()
        owners = {w: owner_for(client, w) for w in names if not workspace or workspace == w}
        can_suggest = not client or client.can_submit
        choices = recommend(
            relay,
            owners,
            category,
            profile,
            tool,
            input_tokens,
            output_tokens,
            complexity,
            task if can_suggest else None,
            preferred_model,
        )
        if not can_suggest:
            for choice in choices:
                choice.suggested_skill = None
        return choices

    @register("get_mcp_health", READ_LOCAL)
    def get_mcp_health(workspace: Name, days: ReportDays = 1) -> list[tool_access.ToolHealth]:
        """Read lookup outcomes and latency. Zero calls means unknown.
        empty_pause_until and circuit_open_until are UTC Unix expiries for this caller.
        """
        client = authorize("get_mcp_health", workspace=workspace, scoped=True)
        ws = relay.settings.workspaces.get(workspace)
        if not ws or not ws.mcp:
            return []
        aliases = {alias for group in ws.mcp.profiles.values() for alias in group}
        with relay.store.connect() as conn:
            now = relay.store.database_now(conn)
            rows = tool_access.health_rows(
                conn, workspace, now - days * 86400, now, owner_for(client, workspace)
            )
        results = tool_access.summarize_health(aliases, rows)
        for item in results:
            item.empty_pause_until, item.circuit_open_until = tool_access.pause_status(
                relay.store, relay.settings, workspace, item.tool, owner_for(client, workspace)
            )
        return results

    @register("check_inference_endpoint", READ_PROVIDER)
    async def probe_endpoint(endpoint: Name) -> ProbeInfo:
        """Check the selected endpoint's live model catalog and list missing configured models."""
        client = current_client() if remote else None
        if client is not None and endpoint not in endpoints_for(client):
            authorize("check_inference_endpoint", target=endpoint, right="local")
        authorize("check_inference_endpoint", target=endpoint)
        report = (await relay.probe(endpoint))[0]
        if client is not None:
            configured = relay.settings.endpoints[endpoint].models
            report.served_models = [model for model in report.served_models if model in configured]
        return report

    batches = BatchService(relay)

    @register("submit_job_batch", QUEUE_JOB)
    async def submit_batch(
        workspace: Name,
        items: Annotated[list[BatchItem], Field(min_length=2, max_length=12)],
        request_id: RequestId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
    ) -> BatchReport:
        """Queue independent jobs against one pinned commit. Each item may select its own route."""
        client = authorize("submit_job_batch", workspace=workspace, scoped=True, right="submit")
        return await batches.submit(
            BatchRequest(
                workspace=workspace,
                items=items,
                purpose=purpose_for(request_id, purpose),
                orchestrator=orchestrator,
                request_id=scoped_key(client, workspace, request_id),
            ),
            owner=client.owner if client else None,
        )

    @register("get_job_batch_status", READ_LOCAL)
    def batch_status(batch_id: BatchId) -> BatchReport:
        """Read batch job results and file-level risks before reviewing individual patches."""
        authorize(
            "get_job_batch_status",
            workspace=resource_workspace("batches", batch_id),
            target=batch_id,
            scoped=True,
        )
        return batches.status(batch_id)

    @register("get_endpoint_scorecards", READ_LOCAL)
    def endpoint_scorecards(
        days: ScorecardDays = 30,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        workspace: Name | None = None,
        limit: ScorecardLimit = 50,
        before: ScorecardPageToken | None = None,
    ) -> ScorecardReport:
        """Compare measured latency, token usage, failures and verification by inference route."""
        client = authorize("get_endpoint_scorecards", workspace=workspace, scoped=True)
        return scorecards(
            relay.store,
            days=days,
            endpoint=endpoint,
            model=model,
            workspace=workspace,
            limit=limit,
            before=before,
            restrict_owner=client is not None,
            owner=owner_for(client, workspace),
        )

    @register("submit_workspace_job", QUEUE_JOB)
    async def run_agent(
        task: Task,
        workspace: Name,
        mode: Literal["inspect", "propose"] = "inspect",
        endpoint: Name | None = None,
        model: ModelId | None = None,
        request_id: RequestId | None = None,
        runner: Runner = "builtin",
        grant_id: JobId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
        assignment: Assignment | None = None,
        complexity: Complexity | None = None,
        preferred_model: ModelId | None = None,
    ) -> JobDetail:
        """Inspect or propose a patch. Temporary workspaces require grant_id and inspect mode.

        For approved review skills use assignment.profile and assignment.skills.
        For public lookups on a permanent built-in job, pass assignment.profile and
        assignment.mcp with caller-approved public inputs.
        preferred_model is a soft local hint. Hard pins always take precedence.
        """
        client = authorize("submit_workspace_job", workspace=workspace, scoped=True, right="submit")
        return await relay.submit(
            JobRequest(
                task=task,
                complexity=complexity,
                preferred_model=preferred_model,
                workspace=workspace,
                mode=mode,
                runner=runner,
                grant_id=grant_id,
                assignment=assignment,
                purpose=purpose_for(request_id, purpose),
                orchestrator=orchestrator,
                endpoint=endpoint,
                model=model,
                request_id=scoped_key(client, workspace, request_id),
            ),
            owner=owner_for(client, workspace),
        )

    @register("get_repository_grant", READ_LOCAL)
    def get_repository_grant(workspace: Name) -> grants.GrantInfo:
        """Read a temporary inspection grant, pinned commit and expiry. No local paths."""
        authorize("get_repository_grant", workspace=workspace, scoped=True)
        return grants.read(relay, workspace).public()

    @register("list_agent_profiles", READ_LOCAL)
    def list_agent_profiles(workspace: Name) -> list[profiles.ProfileInfo]:
        """List permitted roles, sources, attachments, approved MCP tools and history limits."""
        authorize("list_agent_profiles", workspace=workspace, scoped=True)
        return profiles.catalog(relay.settings, workspace)

    def skill_catalog(action, workspace, profile):
        client = authorize(action, workspace=workspace, scoped=True, right="submit")
        return client, skills.catalog(relay.settings, workspace, profile)

    @register("list_available_skills", READ_LOCAL)
    def list_available_skills(workspace: Name, profile: Name) -> list[skills.SkillInfo]:
        """List approved procedures and versions. Select up to three in assignment.skills."""
        return skill_catalog("list_available_skills", workspace, profile)[1]

    @register("get_skill_details", READ_LOCAL)
    def get_skill_details(workspace: Name, profile: Name, skill: Name) -> skills.SkillInfo:
        """Read metadata, version and token estimates without disclosing instruction text."""
        _, items = skill_catalog("get_skill_details", workspace, profile)
        for item in items:
            if item.name == skill:
                return item
        raise RelayError("skill unavailable for this profile")

    @register("recommend_skills", READ_LOCAL)
    def recommend_skills(workspace: Name, profile: Name, task: Task) -> list[skills.SkillInfo]:
        """Match task keywords locally against approved names and descriptions. Advice only."""
        _, items = skill_catalog("recommend_skills", workspace, profile)
        return skills.recommend(items, task)

    @register("get_skill_performance", READ_LOCAL)
    def get_skill_performance(
        workspace: Name, profile: Name, days: ReportDays = 7, purpose: Purpose = "work"
    ) -> list[skills.Performance]:
        """Compare up to 100 model and skill cohorts. Empty versions denote no skill.
        Counts completed runs, not answer correctness. Request tests separately.
        """
        client, items = skill_catalog("get_skill_performance", workspace, profile)
        return skills.performance(
            relay.store,
            workspace,
            profile,
            days,
            purpose,
            owner=owner_for(client, workspace),
            operator=client is None,
            allowed={i.name for i in items},
        )

    @register("list_available_tools", READ_LOCAL)
    def list_available_tools(workspace: Name, profile: Name) -> list[tool_access.ToolInfo]:
        """List configured read-only tool aliases and required inputs for a profile."""
        authorize("list_available_tools", workspace=workspace, scoped=True, right="submit")
        return tool_access.catalog(relay.settings, workspace, profile)

    @register("get_tool_permissions", READ_LOCAL)
    def get_tool_permissions(workspace: Name, profile: Name) -> tool_access.Permissions:
        """Check approved models, aliases and limits without contacting downstream servers."""
        authorize("get_tool_permissions", workspace=workspace, scoped=True, right="submit")
        return tool_access.permissions(relay.settings, workspace, profile)

    @register("request_tool_access", READ_LOCAL)
    def request_tool_access(
        workspace: Name, profile: Name, mcp: ToolRequest
    ) -> list[tool_access.ToolInfo]:
        """Preview a job's effective tools. Reject ungranted aliases. No persistent changes."""
        authorize("request_tool_access", workspace=workspace, scoped=True, right="submit")
        return tool_access.resolve(relay.settings, workspace, profile, mcp)

    @register("get_job_tool_history", READ_LOCAL)
    def get_job_tool_history(job_id: JobId) -> list[ToolEvent]:
        """Read job tool names, times and outcomes without arguments or responses."""
        authorize(
            "get_job_tool_history",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
        )
        return tool_access.history(relay.store, job_id)

    @register("get_tool_usage_report", READ_LOCAL)
    def get_tool_usage_report(workspace: Name, days: ReportDays = 7) -> list[tool_access.ToolUsage]:
        """Count your profile tool events by alias and outcome over the selected days."""
        client = authorize("get_tool_usage_report", workspace=workspace, scoped=True)
        return tool_access.report(relay.store, workspace, owner_for(client, workspace), days)

    @register("submit_tool_enabled_job", QUEUE_JOB)
    async def submit_tool_enabled_job(
        workspace: Name,
        task: Task,
        assignment: Assignment,
        request_id: RequestId | None = None,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
        complexity: Complexity | None = None,
        preferred_model: ModelId | None = None,
    ) -> JobDetail:
        """Run a profile with assignment.mcp. List tools first. Use only approved inputs.

        Omit tools for inherited access, narrow with tools, or use dynamic=true for
        in-job access requests. This never expands server permissions.
        preferred_model is a soft local hint. Hard pins always take precedence.
        """
        if assignment.mcp is None:
            raise RelayError("supply assignment.mcp for a tool-enabled job")
        return await submit_profile_job(
            workspace,
            task,
            assignment,
            request_id,
            endpoint,
            model,
            purpose,
            orchestrator,
            complexity,
            preferred_model,
        )

    @register("submit_profile_job", QUEUE_JOB)
    async def submit_profile_job(
        workspace: Name,
        task: Task,
        assignment: Assignment,
        request_id: RequestId | None = None,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
        complexity: Complexity | None = None,
        preferred_model: ModelId | None = None,
    ) -> JobDetail:
        """Run a listed profile. Supply assignment.profile and the role's input.

        Researcher sends public_query to the approved source. Document accepts document_text
        or pdf_base64. Analyst processes numeric values. Reviewer critiques review_text.
        Vision takes image_base64 (one PNG or JPEG up to 2 MB) on a vision-enabled model.
        Call list_available_skills before setting assignment.skills. Optional skill_variant
        is compact or full. Pin every selected version in assignment.skill_versions or omit.
        Architect and reasoner use task alone. To continue, set assignment.parent_job_id,
        reuse the profile and purpose. Automatic routes inherit the parent endpoint and model.
        For opt-in routes pin both again. Attachments are not replayed.
        Opt in to MCP with assignment.mcp.inputs and optional tools after checking profile grants.
        preferred_model is a soft local hint. Hard pins always take precedence.
        """
        client = authorize("submit_profile_job", workspace=workspace, scoped=True, right="submit")
        return await relay.submit(
            JobRequest(
                task=task,
                complexity=complexity,
                preferred_model=preferred_model,
                mode="complete",
                workspace=workspace,
                assignment=assignment,
                purpose=purpose_for(request_id, purpose),
                orchestrator=orchestrator,
                endpoint=endpoint,
                model=model,
                request_id=scoped_key(client, workspace, request_id),
            ),
            owner=owner_for(client, workspace),
        )

    async def submit_vectors(
        action, workspace, task, texts, top_k, request_id, purpose, orchestrator
    ):
        client = authorize(action, workspace=workspace, scoped=True, right="submit")
        if not any(
            p.name == action and p.role == action
            for p in profiles.catalog(relay.settings, workspace)
        ):
            raise RelayError("enable the matching embedding profile in this workspace")
        return await relay.submit(
            JobRequest(
                task=task,
                mode="complete",
                workspace=workspace,
                assignment=Assignment(profile=action, texts=texts, top_k=top_k),
                purpose=purpose_for(request_id, purpose),
                orchestrator=orchestrator,
                request_id=scoped_key(client, workspace, request_id),
            ),
            owner=owner_for(client, workspace),
        )

    @register("create_embeddings", QUEUE_JOB)
    async def create_embeddings(
        workspace: Name,
        texts: EmbeddingTexts,
        request_id: RequestId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
    ) -> JobDetail:
        """Queue 1-8 texts for embedding. Read ordered vectors in get_job_status result JSON.

        Up to 4096 characters each and 8192 total vector elements. Use semantic_search
        when only rankings are needed. Inputs and results follow workspace retention.
        """
        return await submit_vectors(
            "create_embeddings",
            workspace,
            texts[0],
            texts[1:] or None,
            None,
            request_id,
            purpose,
            orchestrator,
        )

    @register("semantic_search", QUEUE_JOB)
    async def semantic_search(
        workspace: Name,
        query: EmbeddingText,
        texts: EmbeddingTexts,
        top_k: TopK = 3,
        request_id: RequestId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
    ) -> JobDetail:
        """Rank supplied texts by cosine. Read zero-based indexes and scores via get_job_status."""
        return await submit_vectors(
            "semantic_search", workspace, query, texts, top_k, request_id, purpose, orchestrator
        )

    @register("find_similar_jobs", QUEUE_JOB)
    async def find_similar_jobs(
        workspace: Name,
        query: EmbeddingText,
        top_k: TopK = 3,
        request_id: RequestId | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
    ) -> JobDetail:
        """Rank up to eight of your recent successful plain-text tasks for the same purpose.

        Sends task prefixes to the configured embedder. Read IDs and scores via get_job_status.
        """
        return await submit_vectors(
            "find_similar_jobs", workspace, query, None, top_k, request_id, purpose, orchestrator
        )

    @register("submit_text_completion", QUEUE_JOB)
    async def local_complete(
        task: Task,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        request_id: RequestId | None = None,
        workspace: Name | None = None,
        purpose: Purpose = "work",
        orchestrator: Orchestrator | None = None,
        complexity: Complexity | None = None,
        preferred_model: ModelId | None = None,
    ) -> JobDetail:
        """Delegate sanitized reasoning or source review with no files, shell, network or tools.

        Remote clients need submit permission on a text-only workspace. Omit workspace
        only when exactly one is authorized. Mark connectivity checks with purpose=test.
        preferred_model is a soft local hint. Hard pins always take precedence.
        """
        if remote and workspace is None:
            principal = current_client()
            choices = [
                name
                for name in (principal.workspaces if principal else ())
                if relay.settings.workspaces[name].text_only
            ]
            if len(choices) == 1:
                workspace = choices[0]
        client = authorize(
            "submit_text_completion", workspace=workspace, scoped=True, right="submit"
        )
        if workspace is not None:
            config = relay.settings.workspaces.get(workspace)
            if config is None or not config.text_only:
                raise RelayError("choose a text-only workspace")
        return await relay.submit(
            JobRequest(
                task=task,
                complexity=complexity,
                preferred_model=preferred_model,
                mode="complete",
                workspace=workspace,
                purpose=purpose_for(request_id, purpose),
                orchestrator=orchestrator,
                endpoint=endpoint,
                model=model,
                request_id=scoped_key(client, workspace, request_id) if workspace else request_id,
            ),
            owner=owner_for(client, workspace),
        )

    @register(
        "record_delegation_skip",
        ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def record_delegation_skip(
        workspace: Name,
        reason: SkipReason,
        request_id: RequestId,
        assignment_id: RequestId | None = None,
        orchestrator: Orchestrator | None = None,
    ) -> SkipReceipt:
        """Record one skip per assignment. Keep assignment_id across continuations.
        Reuse request_id for retries. Without assignment_id, request_id identifies the assignment.
        Distinguish pin_unavailable, capacity_busy, capability_missing and connectivity_failure.
        Report connectivity failures after reconnecting only if the assignment stayed skipped.

        For mismatches or privacy restrictions use an authorized text workspace.
        Do not include task details, repository names or private identifiers.
        """
        client = authorize(
            "record_delegation_skip", workspace=workspace, scoped=True, right="submit"
        )
        if workspace not in relay.settings.workspaces:
            raise RelayError("unknown workspace")
        return record_skip(
            relay.store,
            client.id if client else "stdio.local",
            workspace,
            reason,
            request_id,
            assignment_id=assignment_id,
            orchestrator=orchestrator,
        )

    @register("get_delegation_report", READ_LOCAL)
    def get_delegation_report(workspace: Name, days: ReportDays = 1) -> DelegationReport:
        """Count work, tests, unclassified jobs and reported skips for a rolling window.

        skip_breakdown groups reason by self-reported orchestrator.
        Client discovery and catalog probe counts span workspaces. Never sum them across reports.
        """
        client = authorize("get_delegation_report", workspace=workspace, scoped=True)
        if workspace not in relay.settings.workspaces:
            raise RelayError("unknown workspace")
        return delegation_report(
            relay.store,
            workspace,
            days,
            identity=client.id if client else None,
            owner=owner_for(client, workspace),
        )

    @register("find_submission", READ_LOCAL)
    def find_submission(workspace: Name, request_id: RequestId) -> SubmissionLookup:
        """Recover workspace job and batch IDs after a lost response. Null means no match."""
        client = authorize("find_submission", workspace=workspace, scoped=True)
        if workspace not in relay.settings.workspaces:
            raise RelayError("unknown workspace")
        key = scoped_key(client, workspace, request_id)
        owner = owner_for(client, workspace)
        # Job and batch keys are independent. Never return another owner's ID,
        # even if a local caller supplies a remote key verbatim.
        with relay.store.connect() as conn:
            row = conn.execute(
                "SELECT (SELECT id FROM jobs WHERE workspace = ? AND request_id = ? "
                "AND owner IS NOT DISTINCT FROM ?) AS job_id, "
                "(SELECT id FROM batches WHERE workspace = ? AND request_id = ? "
                "AND owner IS NOT DISTINCT FROM ?) AS batch_id",
                (workspace, key, owner, workspace, key, owner),
            ).fetchone()
        return SubmissionLookup(job_id=row["job_id"], batch_id=row["batch_id"])

    @register("get_job_status", READ_LOCAL)
    def job_status(job_id: JobId) -> JobDetail:
        """Read result, checks, usage, routing and cost estimates in USD microdollars.

        Null means unknown. Reference cost is a comparison, never a charge.
        """
        authorize(
            "get_job_status",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
        )
        job = relay.store.job(job_id)
        if job.profile:
            job.tool_history = tool_access.history(relay.store, job_id)
        return job

    @register("wait_for_job", READ_LOCAL)
    async def wait_job(
        job_id: JobId,
        timeout_s: Annotated[float, Field(ge=0, le=20)] = 10,
    ) -> JobDetail:
        """Wait briefly for a job to finish and return its current status."""
        authorize(
            "wait_for_job",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
        )
        return await relay.wait(job_id, timeout_s)

    def progress(job: JobDetail, client) -> JobProgress:
        position = None
        if job.status == "queued":
            position = relay.store.queue_position(
                job, scoped=client is not None, owner=owner_for(client, job.workspace)
            )
        return JobProgress(
            status=job.status,
            queue_position=position,
            endpoint=job.endpoint,
            model=job.model,
            routing_reason=job.routing.reason if job.routing else None,
            checks={check.name: check.outcome for check in job.checks},
            protected_checks={check.name: check.comparison for check in job.protected_checks},
            failure_kind=job.failure_kind,
            cancel_requested=job.cancel_requested,
            has_patch=job.has_patch,
            artifact_expired=job.artifact_expired,
        )

    @register("get_job_progress", READ_LOCAL)
    def get_job_progress(job_id: JobId) -> JobProgress:
        """Poll queue position, route and check outcomes without output, paths or logs."""
        client = authorize(
            "get_job_progress",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
        )
        return progress(relay.store.job(job_id), client)

    @register("watch_job", READ_LOCAL)
    async def watch_job(
        job_id: JobId,
        ctx: Context,
        timeout_s: Annotated[float, Field(gt=0, le=20)] = 15,
    ) -> JobDetail:
        """Watch a job for up to 20 seconds and report changes to an MCP progress callback."""
        client = authorize(
            "watch_job", workspace=resource_workspace("jobs", job_id), target=job_id, scoped=True
        )
        deadline = time.monotonic() + timeout_s
        previous = None
        sequence = 0
        while True:
            job = await asyncio.to_thread(relay.store.job, job_id)
            message = (await asyncio.to_thread(progress, job, client)).model_dump_json()
            if message != previous:
                await ctx.report_progress(sequence, message=message)
                previous = message
                sequence += 1
            remaining = deadline - time.monotonic()
            if job.status not in {"queued", "running"} or remaining <= 0:
                return job
            await asyncio.sleep(min(0.25, remaining))

    @register("list_recent_jobs", READ_LOCAL)
    def list_jobs(
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        before: JobId | None = None,
        status: Status | None = None,
    ) -> JobsPage:
        """List recent jobs including profile and parent. Pass next_before as before to continue."""
        client = authorize("list_recent_jobs")
        return relay.store.jobs(
            limit,
            before,
            status,
            workspaces=client.workspaces if client is not None else None,
            owner=client.owner if client else None,
            private_owners={
                name: owner_for(client, name)
                for name in client.workspaces
                if relay.settings.workspaces[name].text_only
                or relay.settings.workspaces[name].temporary
            }
            if client
            else None,
        )

    @register("cancel_agent_job", CANCEL_JOB)
    def cancel_job(job_id: JobId) -> JobDetail:
        """Cancel queued work or ask the worker to stop a running job."""
        authorize(
            "cancel_agent_job",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
            right="cancel",
        )
        return relay.store.cancel(job_id)

    @register("get_job_patch", READ_LOCAL)
    def get_patch(job_id: JobId) -> Patch:
        """Read a completed proposal patch and its base commit for human review."""
        authorize(
            "get_job_patch",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
        )
        return relay.store.get_patch(job_id)

    @register("submit_combined_patch_verification", QUEUE_JOB)
    def submit_combined_patch_verification(
        workspace: Name,
        job_ids: Annotated[list[JobId], Field(min_length=2, max_length=12)],
        request_id: RequestId | None = None,
    ) -> JobDetail:
        """Queue a three-way merge and protected checks for proposals from the same Git commit."""
        allowed = not remote or all(
            resource_workspace("jobs", job_id) == workspace for job_id in job_ids
        )
        client = authorize(
            "submit_combined_patch_verification",
            workspace=workspace if allowed else None,
            scoped=True,
            right="submit",
        )
        return relay.submit_combination(
            workspace,
            job_ids,
            scoped_key(client, workspace, request_id),
            owner=client.owner if client else None,
        )

    @register("submit_evaluation_batch", QUEUE_JOB)
    async def submit_evaluation_batch(workspace: Name, evaluation: Name) -> BatchReport:
        """Run an operator-defined benchmark once on each eligible endpoint and model."""
        authorize("submit_evaluation_batch", workspace=workspace, scoped=True, right="local")
        return await submit_evaluation(relay, workspace, evaluation)

    @register("get_evaluation_results", READ_LOCAL)
    async def get_evaluation_results(workspace: Name, evaluation: Name) -> EvaluationReport:
        """Read matched benchmark rounds, passes, and the sample threshold for routing."""
        authorize("get_evaluation_results", workspace=workspace, scoped=True)
        return await evaluation_report(relay, workspace, evaluation)

    @register("get_workspace_budget", READ_LOCAL)
    def get_workspace_budget(workspace: Name) -> BudgetStatus:
        """Read today's accounted tokens, estimated spend, and configured workspace limits."""
        authorize("get_workspace_budget", workspace=workspace, scoped=True)
        config = relay.settings.workspaces.get(workspace)
        if config is None:
            raise RelayError("unknown workspace")
        return budget_status(relay.store, workspace, config.budget)

    return server
