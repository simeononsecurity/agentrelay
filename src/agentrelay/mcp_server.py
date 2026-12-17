from hashlib import sha256
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .batches import BatchId, BatchItem, BatchReport, BatchRequest, BatchService
from .config import ModelId, Name
from .controls import BudgetStatus, budget_status
from .domain import (
    JobDetail,
    JobId,
    JobRequest,
    JobsPage,
    Patch,
    ProbeInfo,
    RelayError,
    RequestId,
    RouteInfo,
    Runner,
    Status,
    Task,
    WorkspaceInfo,
)
from .evidence import EvaluationReport, evaluation_report, submit_evaluation
from .remote import audit, current_client
from .scorecards import (
    ScorecardDays,
    ScorecardLimit,
    ScorecardPageToken,
    ScorecardReport,
    scorecards,
)
from .service import Relay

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


def create_server(relay: Relay, *, remote: bool = False) -> FastMCP:
    server = FastMCP(
        "AgentRelay",
        stateless_http=remote,
        json_response=remote,
        instructions=(
            "Use submit_workspace_job, then get_job_status or wait_for_job. "
            "Use submit_job_batch for independent jobs on one Git commit. "
            "Use get_job_patch to review a proposal and its checks. "
            "Use a stable request_id when retrying a submission."
        ),
    )

    def register(name: str, annotations: ToolAnnotations):
        def decorate(function):
            server.tool(name=name, annotations=annotations)(function)
            if name != function.__name__:
                server.tool(
                    name=function.__name__,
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

    def resource_workspace(table: Literal["jobs", "batches"], resource_id: str) -> str | None:
        if not remote:
            return None
        with relay.store.connect() as conn:
            row = conn.execute(
                f"SELECT workspace FROM {table} WHERE id = ?", (resource_id,)
            ).fetchone()
        return row[0] if row is not None else None

    def endpoints_for(client) -> frozenset[str]:
        return frozenset(
            endpoint
            for workspace in client.workspaces
            for endpoint in relay.settings.workspaces[workspace].endpoints
        )

    def scoped_key(client, workspace: str, request_id: str | None) -> str | None:
        if client is None or request_id is None:
            return request_id
        digest = sha256(f"{client.id}\0{workspace}\0{request_id}".encode()).hexdigest()
        return "remote:" + digest

    @register("list_inference_models", READ_LOCAL)
    def list_models(
        endpoint: Name | None = None,
        offset: Annotated[int, Field(ge=0, le=3200)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[RouteInfo]:
        """List routes by endpoint and model. Increase offset to page through results."""
        client = authorize("list_inference_models")
        routes = relay.model_catalog()
        if client is not None:
            endpoints = endpoints_for(client)
            routes = [route for route in routes if route.endpoint in endpoints]
        if endpoint is not None:
            routes = [route for route in routes if route.endpoint == endpoint]
        return routes[offset : offset + limit]

    @register("list_allowed_workspaces", READ_LOCAL)
    def list_workspaces() -> list[WorkspaceInfo]:
        """List approved repository aliases and their endpoint and proposal permissions."""
        client = authorize("list_allowed_workspaces")
        return [
            item for item in relay.workspaces() if client is None or item.name in client.workspaces
        ]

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
    ) -> BatchReport:
        """Queue independent jobs against one pinned commit. Each item may select its own route."""
        client = authorize("submit_job_batch", workspace=workspace, scoped=True, right="submit")
        return await batches.submit(
            BatchRequest(
                workspace=workspace,
                items=items,
                request_id=scoped_key(client, workspace, request_id),
            )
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
        authorize("get_endpoint_scorecards", workspace=workspace, scoped=True)
        return scorecards(
            relay.store,
            days=days,
            endpoint=endpoint,
            model=model,
            workspace=workspace,
            limit=limit,
            before=before,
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
    ) -> JobDetail:
        """Inspect or propose a patch using the built-in tools or approved OpenCode sandbox."""
        client = authorize("submit_workspace_job", workspace=workspace, scoped=True, right="submit")
        return await relay.submit(
            JobRequest(
                task=task,
                workspace=workspace,
                mode=mode,
                runner=runner,
                endpoint=endpoint,
                model=model,
                request_id=scoped_key(client, workspace, request_id),
            )
        )

    @register("submit_text_completion", QUEUE_JOB)
    async def local_complete(
        task: Task,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        request_id: RequestId | None = None,
    ) -> JobDetail:
        """Queue a single text completion with no workspace files or tools."""
        authorize("submit_text_completion", right="local")
        return await relay.submit(
            JobRequest(
                task=task,
                mode="complete",
                endpoint=endpoint,
                model=model,
                request_id=request_id,
            )
        )

    @register("get_job_status", READ_LOCAL)
    def job_status(job_id: JobId) -> JobDetail:
        """Read result, check evidence, usage and why the worker chose the endpoint and model."""
        authorize(
            "get_job_status",
            workspace=resource_workspace("jobs", job_id),
            target=job_id,
            scoped=True,
        )
        return relay.store.job(job_id)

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

    @register("list_recent_jobs", READ_LOCAL)
    def list_jobs(
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        before: JobId | None = None,
        status: Status | None = None,
    ) -> JobsPage:
        """List recent job summaries. Pass next_before as before to continue."""
        client = authorize("list_recent_jobs")
        return relay.store.jobs(
            limit,
            before,
            status,
            workspaces=client.workspaces if client is not None else None,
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
        client = authorize(
            "submit_combined_patch_verification", workspace=workspace, scoped=True, right="submit"
        )
        return relay.submit_combination(
            workspace, job_ids, scoped_key(client, workspace, request_id)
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
