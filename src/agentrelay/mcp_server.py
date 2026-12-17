from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .batches import BatchId, BatchItem, BatchReport, BatchRequest, BatchService
from .config import ModelId, Name
from .domain import (
    JobDetail,
    JobId,
    JobRequest,
    JobsPage,
    Patch,
    ProbeInfo,
    RequestId,
    RouteInfo,
    Runner,
    Status,
    Task,
    WorkspaceInfo,
)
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


def create_server(relay: Relay) -> FastMCP:
    server = FastMCP(
        "AgentRelay",
        instructions=(
            "Delegate a bounded task using run_agent, then inspect job_status or wait_job. "
            "List workspaces and models before choosing a route. Proposals are reviewable patches "
            "against a pinned commit. Use submit_batch for independent tasks on the same base. "
            "Use a stable request_id when retrying. Read endpoint_scorecards for measured history."
        ),
    )

    @server.tool(annotations=READ_LOCAL)
    def list_models(
        endpoint: Name | None = None,
        offset: Annotated[int, Field(ge=0, le=3200)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[RouteInfo]:
        """List routes by endpoint and model. Increase offset to page through results."""
        routes = relay.model_catalog()
        if endpoint is not None:
            routes = [route for route in routes if route.endpoint == endpoint]
        return routes[offset : offset + limit]

    @server.tool(annotations=READ_LOCAL)
    def list_workspaces() -> list[WorkspaceInfo]:
        """List approved repository aliases and their endpoint and proposal permissions."""
        return relay.workspaces()

    @server.tool(annotations=READ_PROVIDER)
    async def probe_endpoint(endpoint: Name) -> ProbeInfo:
        """Check the selected endpoint's live model catalog and list missing configured models."""
        return (await relay.probe(endpoint))[0]

    batches = BatchService(relay)

    @server.tool(annotations=QUEUE_JOB)
    async def submit_batch(
        workspace: Name,
        items: Annotated[list[BatchItem], Field(min_length=2, max_length=12)],
        request_id: RequestId | None = None,
    ) -> BatchReport:
        """Queue independent jobs against one pinned commit. Each item may select its own route."""
        return await batches.submit(
            BatchRequest(workspace=workspace, items=items, request_id=request_id)
        )

    @server.tool(annotations=READ_LOCAL)
    def batch_status(batch_id: BatchId) -> BatchReport:
        """Read batch job results and file-level risks before reviewing individual patches."""
        return batches.status(batch_id)

    @server.tool(annotations=READ_LOCAL)
    def endpoint_scorecards(
        days: ScorecardDays = 30,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        workspace: Name | None = None,
        limit: ScorecardLimit = 50,
        before: ScorecardPageToken | None = None,
    ) -> ScorecardReport:
        """Compare measured latency, token usage, failures and verification by inference route."""
        return scorecards(
            relay.store,
            days=days,
            endpoint=endpoint,
            model=model,
            workspace=workspace,
            limit=limit,
            before=before,
        )

    @server.tool(annotations=QUEUE_JOB)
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
        return await relay.submit(
            JobRequest(
                task=task,
                workspace=workspace,
                mode=mode,
                runner=runner,
                endpoint=endpoint,
                model=model,
                request_id=request_id,
            )
        )

    @server.tool(annotations=QUEUE_JOB)
    async def local_complete(
        task: Task,
        endpoint: Name | None = None,
        model: ModelId | None = None,
        request_id: RequestId | None = None,
    ) -> JobDetail:
        """Queue a single text completion with no workspace files or tools."""
        return await relay.submit(
            JobRequest(
                task=task,
                mode="complete",
                endpoint=endpoint,
                model=model,
                request_id=request_id,
            )
        )

    @server.tool(annotations=READ_LOCAL)
    def job_status(job_id: JobId) -> JobDetail:
        """Read result, check evidence, usage and why the worker chose the endpoint and model."""
        return relay.store.job(job_id)

    @server.tool(annotations=READ_LOCAL)
    async def wait_job(
        job_id: JobId,
        timeout_s: Annotated[float, Field(ge=0, le=20)] = 10,
    ) -> JobDetail:
        """Wait briefly for a job to finish and return its current status."""
        return await relay.wait(job_id, timeout_s)

    @server.tool(annotations=READ_LOCAL)
    def list_jobs(
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        before: JobId | None = None,
        status: Status | None = None,
    ) -> JobsPage:
        """List recent job summaries. Pass next_before as before to continue."""
        return relay.store.jobs(limit, before, status)

    @server.tool(annotations=CANCEL_JOB)
    def cancel_job(job_id: JobId) -> JobDetail:
        """Cancel queued work or ask the worker to stop a running job."""
        return relay.store.cancel(job_id)

    @server.tool(annotations=READ_LOCAL)
    def get_patch(job_id: JobId) -> Patch:
        """Read a completed proposal patch and its base commit for human review."""
        return relay.store.get_patch(job_id)

    return server
