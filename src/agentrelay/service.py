import asyncio
import time
from dataclasses import dataclass

from . import admission, embeddings, grants, tool_access
from .config import Endpoint, ModelConfig, Settings
from .domain import (
    JobDetail,
    JobRequest,
    ProbeInfo,
    RelayError,
    RouteInfo,
    WorkspaceInfo,
)
from .providers import Provider, endpoint_client
from .retention import expire_payloads
from .store import Store
from .workspace import current_commit

TERMINAL_STATES = {"succeeded", "failed", "cancelled", "interrupted"}


@dataclass(frozen=True)
class Route:
    endpoint: str
    model: str
    config: Endpoint
    model_config: ModelConfig


class Relay:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self.fingerprint = settings.fingerprint()
        self._retention_due = 0.0

    def sweep_retention(self) -> None:
        now = time.monotonic()
        if now >= self._retention_due:
            expire_payloads(self.store, self.settings)
            self._retention_due = now + 60

    def routes(self, request: JobRequest) -> list[Route]:
        profile = (
            self.settings.profiles.get(request.assignment.profile) if request.assignment else None
        )
        needs_vision = profile is not None and profile.role == "vision"
        use_mcp = request.assignment is not None and request.assignment.mcp is not None
        policy = None
        workspace = None
        needs_embeddings = profile is not None and profile.role in embeddings.ROLES
        allowed = self.settings.endpoints.keys()
        requires_prices = False
        if request.workspace:
            workspace = self.settings.workspaces.get(request.workspace)
            if workspace is None:
                raise RelayError("unknown workspace; use list_workspaces")
            if workspace.temporary != bool(request.grant_id):
                raise RelayError("temporary repository inspection requires a current grant_id")
            if workspace.text_only != (request.mode == "complete"):
                raise RelayError("text completions require a text-only workspace and vice versa")
            if request.mode == "propose" and not workspace.writable:
                raise RelayError("workspace is configured for inspection only")
            if (
                request.mode == "propose"
                and workspace.protected_checks
                and request.runner != "opencode"
            ):
                raise RelayError(
                    "workspace protected checks require runner='opencode' for proposals"
                )
            if request.runner == "opencode":
                if self.settings.sandbox is None or not workspace.opencode:
                    raise RelayError("OpenCode runner is disabled for this workspace")
                if request.mode == "propose" and not (
                    workspace.checks or workspace.protected_checks
                ):
                    raise RelayError("OpenCode proposals require at least one configured check")
            allowed = self.settings.endpoints.keys() & set(workspace.endpoints)
            policy = workspace.mcp
            if (
                workspace.skill_endpoints
                and request.assignment
                and (request.assignment.skills or (profile and profile.preset_skill))
            ):
                allowed &= set(workspace.skill_endpoints)
            if needs_embeddings:
                allowed = allowed & {workspace.embedding_endpoint}
            requires_prices = workspace.budget.daily_spend_micros is not None
        return [
            Route(name, model, config, model_config)
            for name, config in sorted(self.settings.endpoints.items())
            if name in allowed
            and (
                not config.replica_only
                or (admission.can_isolate(request, workspace) and name in workspace.local_recovery)
            )
            and (request.endpoint is None or name == request.endpoint)
            and (
                config.selection == "auto"
                or (config.selection == "explicit" and request.endpoint == name)
            )
            if not config.require_model_pin or request.model is not None
            for model, model_config in sorted(config.models.items())
            if (
                not request.preferred_model
                or request.endpoint
                or request.model
                or (
                    config.local
                    and not config.billing
                    and not config.public_only
                    and not model_config.input_micros_per_million
                    and not model_config.output_micros_per_million
                )
            )
            and (request.model is None or model == request.model)
            and (not use_mcp or (policy and model in policy.models.get(name, [])))
            and (not needs_vision or model_config.vision)
            and (needs_embeddings == bool(model_config.embedding_dimensions))
            and (request.mode == "complete" or model_config.tools)
            and (
                not requires_prices
                or (
                    model_config.input_micros_per_million is not None
                    and model_config.output_micros_per_million is not None
                )
            )
        ]

    def model_catalog(
        self,
        *,
        endpoint: str | None = None,
        grants: set[str] | None = None,
        overflow: set[tuple[str, str]] | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[RouteInfo]:
        # Page after filtering grants and before constructing route health objects.
        from itertools import islice

        entries = (
            (name, config, model, model_config)
            for name, config in sorted(self.settings.endpoints.items())
            if endpoint is None or endpoint == name
            for model, model_config in sorted(config.models.items())
            if grants is None or name in grants or (overflow and (name, model) in overflow)
        )
        return [
            RouteInfo(
                provider=config.provider,
                local=config.local,
                public_only=config.public_only,
                billing=config.billing,
                require_model_pin=config.require_model_pin,
                pricing=model_config.pricing(),
                endpoint=name,
                model=model,
                protocol=config.protocol,
                capacity=config.capacity,
                priority=config.priority,
                selection=config.selection,
                preferred_for=model_config.preferred_for,
                guidance=model_config.guidance,
                pool=config.pool,
                pool_capacity=self.settings.pools[config.pool].capacity if config.pool else None,
                context_tokens=model_config.context_tokens,
                tools=model_config.tools,
                vision=model_config.vision,
                embedding_dimensions=model_config.embedding_dimensions,
                credential_ready=config.key_env is None or bool(config.key()),
            )
            for name, config, model, model_config in islice(
                entries, offset, None if limit is None else offset + limit
            )
        ]

    def workspaces(self) -> list[WorkspaceInfo]:
        from .profiles import catalog

        return [
            WorkspaceInfo(
                name=name,
                text_only=workspace.text_only,
                temporary=workspace.temporary,
                profiles=[x.name for x in catalog(self.settings, name)]
                if workspace.text_only or workspace.mcp
                else [],
                overflow=workspace.overflow,
                endpoints=workspace.endpoints,
                writable=workspace.writable,
                opencode=workspace.opencode,
                checks=[check.name for check in workspace.checks],
                protected_checks=[check.name for check in workspace.protected_checks],
            )
            for name, workspace in sorted(self.settings.workspaces.items())
        ]

    async def probe(self, endpoint: str | None = None) -> list[ProbeInfo]:
        configs = self.settings.endpoints
        if endpoint is not None:
            if endpoint not in configs:
                raise RelayError("unknown endpoint; use list_models")
            configs = {endpoint: configs[endpoint]}

        slots = asyncio.Semaphore(8)

        async def probe_one(name: str, config: Endpoint) -> ProbeInfo:
            async with slots, endpoint_client(config) as client:
                report = await Provider(client, config).models(name)
            # One completion record per endpoint. Never store upstream IDs or errors.
            with self.store.connect() as conn:
                conn.execute(
                    "INSERT INTO remote_audit(occurred_at,client_id,action,target,outcome,"
                    "latency_ms,issue) VALUES (?, 'relay', 'catalog_probe', ?, ?, ?, ?)",
                    (
                        time.time(),
                        name,
                        "succeeded" if report.reachable else "failed",
                        report.latency_ms,
                        "missing_models" if report.missing_models else None,
                    ),
                )
            return report

        return await asyncio.gather(
            *(probe_one(name, cfg) for name, cfg in sorted(configs.items()))
        )

    async def submit(self, request: JobRequest, *, owner: str | None = None) -> JobDetail:
        if request.assignment:
            from .profiles import history, inherit_route, validate

            request = inherit_route(self.store, self.settings, request, owner)
        existing = self.store.existing(request, owner=owner)
        if existing is not None:
            return self.store.job(existing)
        if not self.routes(request):
            raise RelayError("no configured route matches; check model, endpoint and workspace")
        commit = None
        if request.assignment:
            validate(self.settings, request)
            history(self.store, self.settings, request, owner)
            if request.purpose == "work" and not request.evaluation and request.assignment.mcp:
                for alias in request.assignment.mcp.required or ():
                    if tool_access.pause_until(
                        self.store, self.settings, request.workspace, alias, owner
                    ):
                        raise RelayError("required lookup paused. Check get_mcp_health")
        if request.grant_id:
            commit = grants.read(self, request.workspace, request.grant_id).commit
        elif request.workspace and request.mode != "complete":
            commit = await current_commit(self.settings.workspaces[request.workspace])
        job_id = self.store.submit(
            request,
            self.fingerprint,
            commit,
            self.settings.max_queue,
            owner=owner,
            settings=self.settings,
        )
        return self.store.job(job_id)

    def submit_combination(
        self,
        workspace: str,
        source_ids: list[str],
        request_id: str | None = None,
        *,
        owner: str | None = None,
    ) -> JobDetail:
        request = JobRequest(
            task="Verify selected proposals as one combined patch.",
            mode="combine",
            workspace=workspace,
            source_job_ids=source_ids,
            request_id=request_id,
        )
        existing = self.store.existing(request, owner=owner)
        if existing is not None:
            return self.store.job(existing)
        config = self.settings.workspaces.get(workspace)
        if (
            config is None
            or not config.writable
            or not config.protected_checks
            or not self.settings.sandbox
        ):
            raise RelayError(
                "combined verification requires a writable workspace with protected checks"
            )
        with self.store.connect() as conn:
            base = conn.execute(
                "SELECT commit_sha FROM jobs WHERE id = ? AND workspace = ? AND patch IS NOT NULL",
                (source_ids[0], workspace),
            ).fetchone()
        if base is None or base[0] is None:
            raise RelayError("source jobs must have available patches for one workspace and base")
        job_id = self.store.submit(
            request, self.fingerprint, base[0], self.settings.max_queue, owner=owner
        )
        return self.store.job(job_id)

    async def wait(self, job_id: str, timeout_s: float) -> JobDetail:
        deadline = time.monotonic() + timeout_s
        while True:
            job = self.store.job(job_id)
            remaining = deadline - time.monotonic()
            if job.status in TERMINAL_STATES or remaining <= 0:
                return job
            await asyncio.sleep(min(0.25, remaining))
