from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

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
            "against a pinned commit. Only run_agent and local_complete schedule inference. "
            "Use a stable request_id when retrying a submission."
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
        """Read a job's status, result, usage, changed paths and check results."""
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
