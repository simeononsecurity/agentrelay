import hashlib
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationInfo, model_validator

from .remote_config import RemoteConfig, canonical_origin
from .skill_files import Skill, load_skill

MAX_ENDPOINTS = 512
MAX_MODELS = 100
Billing = Literal["metered", "subscription"]
ProviderLabel = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,62}$")]

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
ArgumentName = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_.-]{0,127}$")]
ModelId = Annotated[str, Field(min_length=1, max_length=160)]
EnvName = Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]*$")]
Complexity = Literal["simple", "complex"]
SelectionMode = Literal["auto", "explicit", "overflow"]
CheckArgument = Annotated[str, Field(min_length=1, max_length=2048)]
PROTECTED_CHECK_DIRECTORY = "/opt/agentrelay-checks"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TokenRates(StrictModel):
    """USD microdollars per million tokens. None means unknown, zero means free."""

    input_micros_per_million: int | None = Field(default=None, ge=0, le=1_000_000_000)
    output_micros_per_million: int | None = Field(default=None, ge=0, le=1_000_000_000)

    def estimate(self, inputs: int | None, outputs: int | None) -> int | None:
        incoming, outgoing = self.input_micros_per_million, self.output_micros_per_million
        if inputs is None or outputs is None or incoming is None or outgoing is None:
            return None
        # Round once for the whole job. Budget reservations round each request up.
        return (inputs * incoming + outputs * outgoing + 999_999) // 1_000_000


class ModelPricing(TokenRates):
    reference: TokenRates | None = None


class ModelConfig(ModelPricing):
    preferred_profiles: list[Name] = Field(default_factory=list, max_length=64)
    preferred_for: Complexity | None = None
    embedding_dimensions: int | None = Field(default=None, ge=1, le=8192)
    vision: bool = False
    guidance: str | None = Field(default=None, min_length=1, max_length=400)
    context_tokens: int | None = Field(default=None, ge=2048, le=10_000_000)
    tools: bool = True

    def pricing(self) -> ModelPricing:
        # Keep the public and persisted snapshot independent of operator metadata.
        return ModelPricing(
            input_micros_per_million=self.input_micros_per_million,
            output_micros_per_million=self.output_micros_per_million,
            reference=self.reference.model_copy() if self.reference else None,
        )


class GpuAdmission(StrictModel):
    """Optional local Linux lease records. All configured GPU IDs are required."""

    directory: str = Field(min_length=1, max_length=512)
    gpu_ids: list[Annotated[int, Field(ge=0, le=1023)]] = Field(min_length=1, max_length=32)
    runtime_id: Name
    capacity_file: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def check_lease_policy(self) -> "GpuAdmission":
        if self.capacity_file is not None and not Path(self.capacity_file).is_absolute():
            raise ValueError("use an absolute capacity file")
        if not Path(self.directory).is_absolute() or len(set(self.gpu_ids)) != len(self.gpu_ids):
            raise ValueError("use an absolute lease directory and unique GPU IDs")
        return self


class IsolatedBackend(StrictModel):
    """Operator-approved, same-model target with no fallback outside its resources."""

    model: ModelId
    resources: list[Name] = Field(min_length=1, max_length=32)
    broker: Name | None = None
    only_on_conflict: bool = False


class Endpoint(StrictModel):
    replica_only: bool = Field(default=False, exclude_if=lambda v: not v)
    breaker_samples: int | None = Field(default=None, ge=2, le=20, exclude_if=lambda v: v is None)
    gpu_resources: list[Name] = Field(default_factory=list, max_length=32)
    isolated_backend: IsolatedBackend | None = None
    provider: ProviderLabel | None = None
    local: bool = False
    public_only: bool = False
    billing: Billing | None = None
    require_model_pin: bool = False
    allow_insecure_broker_http: bool = False
    broker_health_urls: dict[Name, Annotated[str, Field(max_length=2048)]] = Field(
        default_factory=dict, max_length=16
    )
    adaptive_output_tokens: int | None = Field(default=None, ge=128, le=32768)
    vision_load_s: int = Field(default=30, ge=0, le=300)
    unix_socket: str | None = Field(default=None, min_length=1, max_length=512)
    gpu_admission: GpuAdmission | None = None
    base_url: str = Field(max_length=2048)
    protocol: Literal["openai", "anthropic"] = "openai"
    key_env: EnvName | None = None
    allow_insecure_http: bool = False
    capacity: int = Field(default=1, ge=1, le=32)
    pool: Name | None = None
    priority: int = Field(default=100, ge=0, le=1000)
    selection: SelectionMode = "auto"
    profile_timeout_floor_s: float | None = Field(default=None, gt=0, le=600)
    adaptive_timeout_s: float | None = Field(default=None, gt=0, le=600)
    timeout_s: float = Field(default=60, gt=0, le=600)
    max_output_tokens: int = Field(default=2048, ge=128, le=32768)
    max_request_bytes: int = Field(default=100_000, ge=8192, le=1_000_000)
    openai_token_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    models: dict[ModelId, ModelConfig] = Field(min_length=1, max_length=MAX_MODELS)
    openai_stream_usage: bool = False

    @model_validator(mode="after")
    def check_url(self) -> "Endpoint":
        if self.gpu_resources and (
            self.capacity != 1
            or len(set(self.gpu_resources)) != len(self.gpu_resources)
            or self.selection == "overflow"
        ):
            raise ValueError("exclusive GPU resources require unique names and capacity one")
        target = self.isolated_backend
        if self.replica_only and (
            not target or not target.broker or target.only_on_conflict or self.public_only
        ):
            raise ValueError("replica-only endpoints need a dedicated monitored backend")
        if target:
            model = next(iter(self.models.values()))
            if (
                len(self.models) != 1
                or self.selection != "auto"
                or self.protocol != "openai"
                or model.embedding_dimensions
                or self.billing
                or not self.local
                or model.input_micros_per_million
                or model.output_micros_per_million
                or target.model in self.models
                or not re.fullmatch(r"[a-zA-Z0-9._:/-]+", target.model)
                or len(set(target.resources)) != len(target.resources)
                or not set(target.resources) < set(self.gpu_resources)
                or (target.broker is not None and target.broker not in self.broker_health_urls)
            ):
                raise ValueError(
                    "isolated backend needs a local unmetered chat route, "
                    "an exact replica, a known probe and a strict resource subset"
                )
        if self.require_model_pin and self.selection != "explicit":
            raise ValueError("require_model_pin requires explicit selection")
        for address in self.broker_health_urls.values():
            probe = urlsplit(address)
            if (
                not probe.hostname
                or probe.scheme not in ("http", "https")
                or "@" in probe.netloc
                or probe.query
                or probe.fragment
                or any(ord(c) <= 32 or c == "\\" for c in address)
                or (
                    probe.scheme == "http"
                    and probe.hostname not in ("localhost", "127.0.0.1", "::1")
                    and not self.allow_insecure_broker_http
                    and not self.allow_insecure_http
                )
            ):
                raise ValueError(
                    "use a static HTTP(S) health URL without credentials, query or fragment"
                )
            _ = probe.port
        if self.adaptive_output_tokens and (
            self.adaptive_output_tokens < self.max_output_tokens
            or self.protocol != "openai"
            or self.selection != "auto"
        ):
            raise ValueError(
                "adaptive output requires auto OpenAI and ceiling >= max_output_tokens"
            )
        if self.profile_timeout_floor_s is not None and (
            not self.adaptive_timeout_s or self.profile_timeout_floor_s > self.timeout_s
        ):
            raise ValueError("profile timeout floor needs adaptive timeout and must fit timeout_s")
        if self.adaptive_timeout_s is not None and self.adaptive_timeout_s < self.timeout_s:
            raise ValueError("adaptive timeout ceiling must cover timeout_s")
        if self.unix_socket and (
            not Path(self.unix_socket).is_absolute()
            or self.base_url != "http://localhost/v1"
            or self.key_env
            or not all(m.embedding_dimensions for m in self.models.values())
        ):
            raise ValueError("use an absolute socket and http://localhost/v1 for local embeddings")
        for model in self.models.values():
            if model.embedding_dimensions:
                if self.protocol != "openai" or self.selection == "overflow" or model.vision:
                    raise ValueError("embeddings require a non-overflow OpenAI-compatible route")
                model.tools = False
        url = urlsplit(self.base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or "@" in url.netloc
            or url.query
            or url.fragment
            or any(ord(char) <= 32 for char in self.base_url)
        ):
            raise ValueError("base_url must be HTTP(S), without userinfo, query or fragment")
        _ = url.port
        if (
            url.scheme == "http"
            and url.hostname not in {"localhost", "127.0.0.1", "::1"}
            and not self.allow_insecure_http
        ):
            raise ValueError("HTTP outside loopback requires allow_insecure_http = true")
        if self.selection == "overflow":
            if self.protocol != "openai" or not self.key_env or url.scheme != "https":
                raise ValueError("overflow requires an HTTPS OpenAI-compatible API and key_env")
            if self.direct_openrouter and url.path.rstrip("/") != "/api/v1":
                raise ValueError("use the OpenRouter /api/v1 root for overflow")
            for model in self.models:
                # Require literal provider/model IDs. Never accept automatic model routers.
                if (
                    not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+(?::free)?", model, re.ASCII)
                    or (self.direct_openrouter and model.count("/") != 1)
                    or any(part in {".", ".."} for part in model.split("/"))
                    or model.lower().split("/")[-2] == "openrouter"
                ):
                    raise ValueError("overflow requires exact provider/model IDs")
        return self

    @property
    def direct_openrouter(self) -> bool:
        return (urlsplit(self.base_url).hostname or "").rstrip(".") == "openrouter.ai"

    def key(self) -> str | None:
        return os.environ.get(self.key_env) if self.key_env else None


def validate_check_args(argv: list[str]) -> None:
    if (
        argv[0].startswith("-")
        or any("\0" in arg for arg in argv)
        or sum(len(arg.encode("utf-8")) for arg in argv) > 16_000
    ):
        raise ValueError("check must start with an executable and use literal arguments")


class Check(StrictModel):
    name: Name
    argv: list[CheckArgument] = Field(min_length=1, max_length=32)
    timeout_s: int = Field(default=60, ge=1, le=600)

    @model_validator(mode="after")
    def check_arguments(self) -> "Check":
        validate_check_args(self.argv)
        return self


class ProtectedCheck(StrictModel):
    name: Name
    executable: Annotated[
        str, Field(pattern=r"^/opt/agentrelay-checks/[a-zA-Z0-9._/-]+$", max_length=240)
    ]
    args: list[CheckArgument] = Field(default_factory=list, max_length=31)
    timeout_s: int = Field(default=60, ge=1, le=600)

    @model_validator(mode="after")
    def check_arguments(self) -> "ProtectedCheck":
        path = self.executable.removeprefix(PROTECTED_CHECK_DIRECTORY + "/")
        if any(part in {"", ".", ".."} for part in path.split("/")):
            raise ValueError("protected check must name an executable under /opt/agentrelay-checks")
        validate_check_args(self.argv)
        return self

    @property
    def argv(self) -> list[str]:
        return [self.executable, *self.args]


class Sandbox(StrictModel):
    image: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,255}$")]
    cpus: float = Field(default=2, gt=0, le=16)
    memory_mb: int = Field(default=2048, ge=256, le=32768)
    pids: int = Field(default=128, ge=32, le=512)


class WorkspaceBudget(StrictModel):
    daily_tokens: int | None = Field(default=None, ge=1, le=10_000_000_000)
    daily_spend_micros: int | None = Field(default=None, ge=0, le=1_000_000_000_000)
    max_concurrent: int | None = Field(default=None, ge=1, le=64)


class Evaluation(StrictModel):
    task: str = Field(min_length=1, max_length=16_000)
    commit: Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")] | None = None


class EvidencePolicy(StrictModel):
    evaluation: Name
    min_samples: int = Field(default=3, ge=2, le=100)


class Overflow(StrictModel):
    endpoint: Name
    models: list[ModelId] = Field(min_length=1, max_length=100)
    after_s: int = Field(default=15, ge=0, le=3600)


EmbeddingRole = Literal["create_embeddings", "semantic_search", "find_similar_jobs"]
Role = Literal[
    "researcher",
    "document",
    "analyst",
    "reviewer",
    "architect",
    "reasoner",
    "vision",
    EmbeddingRole,
]
Source = Literal["wikipedia", "crossref"]


class Profile(StrictModel):
    preset_skill: Name | None = Field(default=None, exclude_if=lambda value: value is None)
    role: Role
    instructions: str = Field(default="", max_length=1500)


class MCPServer(StrictModel):
    unix_socket: str | None = Field(default=None, min_length=1, max_length=1024)
    url: str = Field(min_length=1, max_length=2048)
    token_env: EnvName | None = None
    timeout_s: float = Field(default=20, ge=1, le=90)

    @model_validator(mode="after")
    def validate_url(self) -> "MCPServer":
        if self.unix_socket and (
            not Path(self.unix_socket).is_absolute()
            or self.url != "http://localhost/mcp"
            or self.token_env
        ):
            raise ValueError("use an absolute socket and http://localhost/mcp without a token")
        u = urlsplit(self.url)
        if (
            not u.hostname
            or u.query
            or u.fragment
            or "@" in u.netloc
            or "\\" in self.url
            or any(not 33 <= ord(c) <= 126 for c in self.url)
        ):
            raise ValueError("use a fixed MCP URL without credentials, query or fragment")
        canonical_origin(f"{u.scheme}://{u.netloc}")
        return self


class MCPTool(StrictModel):
    circuit_pause_s: int | None = Field(default=None, ge=10, le=3600)
    empty_pause_s: int | None = Field(default=None, ge=10, le=3600)
    server: Name
    name: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")
    description: str = Field(min_length=1, max_length=320)
    bindings: dict[ArgumentName, Name] = Field(default_factory=dict, max_length=12)
    constants: dict[ArgumentName, str | int | bool] = Field(default_factory=dict, max_length=12)
    allow_unannotated: bool = False
    visibility: Literal["public", "private"] = "public"
    counts_only: bool = False
    url_hosts: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def validate_hosts(self) -> "MCPTool":
        if self.url_hosts and (
            not any(k.lower().endswith("url") for k in self.bindings)
            or any(not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", h) for h in self.url_hosts)
        ):
            raise ValueError("url_hosts requires bound URLs and exact lowercase DNS names")
        return self


class MCPPolicy(StrictModel):
    profiles: dict[Name, list[Name]] = Field(min_length=1, max_length=64)
    models: dict[Name, list[ModelId]] = Field(min_length=1, max_length=MAX_ENDPOINTS)
    max_calls: int = Field(default=3, ge=1, le=8)
    max_seconds: float = Field(default=45, ge=1, le=180)
    result_chars: int = Field(default=4000, ge=256, le=12000)


class ProviderBackoff(StrictModel):
    fallback_endpoints: list[Name] = Field(min_length=1, max_length=MAX_ENDPOINTS)
    samples: int = Field(default=3, ge=2, le=20)
    window_s: int = Field(default=86400, ge=60, le=604800)
    pause_s: int = Field(default=3600, ge=10, le=86400)


class Workspace(StrictModel):
    submission_waves: int | None = Field(default=None, ge=1, le=16, exclude_if=lambda v: v is None)
    published_skills: dict[Name, Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(
        default_factory=dict, max_length=64
    )
    skills: dict[Name, list[Name]] = Field(default_factory=dict, max_length=32)
    skill_endpoints: list[Name] | None = Field(default=None, min_length=1, max_length=MAX_ENDPOINTS)
    retry_prepared_inputs: bool = False
    adaptive_min_samples: int = Field(default=5, ge=3, le=100)
    local_recovery: list[Name] = Field(default_factory=list, max_length=MAX_ENDPOINTS)
    mcp: MCPPolicy | None = None
    embedding_endpoint: Name | None = None
    provider_backoff: ProviderBackoff | None = None
    profiles: list[Name] = Field(default_factory=list, max_length=32)
    research_sources: list[Source] = Field(default_factory=list, max_length=2)
    allow_pdf: bool = False
    allow_images: bool = False
    allow_analysis: bool = False
    session_turns: int = Field(default=0, ge=0, le=12)
    temporary: bool = False
    text_only: bool = False
    path: str | None = None
    endpoints: list[Name] = Field(min_length=1, max_length=MAX_ENDPOINTS)
    overflow: Overflow | None = None
    include: list[str] = Field(default_factory=list, max_length=64)
    exclude: list[str] = Field(default_factory=list, max_length=64)
    writable: bool = False
    opencode: bool = False
    checks: list[Check] = Field(default_factory=list, max_length=5)
    protected_checks: list[ProtectedCheck] = Field(default_factory=list, max_length=5)
    budget: WorkspaceBudget = Field(default_factory=WorkspaceBudget)
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    evaluations: dict[Name, Evaluation] = Field(default_factory=dict, max_length=32)
    evidence_routing: EvidencePolicy | None = None
    max_files: int = Field(default=500, ge=1, le=5000)
    max_file_bytes: int = Field(default=65_536, ge=1024, le=262_144)

    @model_validator(mode="after")
    def check_patterns(self) -> "Workspace":
        if len(set(self.profiles)) != len(self.profiles):
            raise ValueError("duplicate workspace profile")
        if self.session_turns and not self.retention_days:
            raise ValueError("sessions require a retention period")
        if self.allow_images and not self.retention_days:
            raise ValueError("image processing requires a retention period")
        if self.embedding_endpoint and not (self.text_only and self.retention_days):
            raise ValueError("embeddings require a text-only workspace with retention")
        if self.mcp and (self.temporary or not self.retention_days):
            raise ValueError("MCP profiles require a permanent workspace with retention")
        if self.text_only or self.temporary:
            if self.text_only and self.temporary:
                raise ValueError("temporary repositories cannot be text-only")
            if (
                self.path is not None
                or (self.text_only and (self.include or self.exclude))
                or (self.temporary and not self.include)
                or self.writable
                or self.opencode
                or self.checks
                or self.protected_checks
                or self.overflow
                or self.evaluations
                or self.evidence_routing
            ):
                raise ValueError("invalid text-only or temporary workspace permissions")
        elif not self.path or not self.include:
            raise ValueError("repository workspaces require path and include")
        if not self.text_only and (
            (
                self.profiles
                and (
                    self.temporary
                    or set(self.profiles)
                    != self.skills.keys() | (self.mcp.profiles.keys() if self.mcp else set())
                )
            )
            or self.research_sources
            or self.allow_pdf
            or self.allow_images
            or self.allow_analysis
            or self.session_turns
            or self.provider_backoff
        ):
            raise ValueError("agent profiles require a text-only workspace")
        for pattern in self.include + self.exclude:
            if (
                not pattern
                or len(pattern) > 160
                or pattern.startswith("/")
                or "\\" in pattern
                or ".." in pattern.split("/")
            ):
                raise ValueError("workspace patterns must be relative globs")
        names = [check.name for check in [*self.checks, *self.protected_checks]]
        if len(set(names)) != len(names):
            raise ValueError("workspace check names must be unique")
        return self


class Pool(StrictModel):
    capacity: int = Field(ge=1, le=64)


class SkillSource(StrictModel):
    path: str = Field(min_length=1, max_length=1024)
    names: list[Name] = Field(min_length=1, max_length=64)
    revision: str | None = Field(default=None, pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")


class Settings(StrictModel):
    endpoint_limit: int = Field(default=128, ge=1, le=MAX_ENDPOINTS)
    skill_sources: dict[Name, SkillSource] = Field(default_factory=dict, max_length=32)
    skills_dir: str | None = Field(default=None, min_length=1, max_length=1024)
    _skills: dict[str, Skill] = PrivateAttr(default_factory=dict)
    mcp_servers: dict[Name, MCPServer] = Field(default_factory=dict, max_length=64)
    mcp_tools: dict[Name, MCPTool] = Field(default_factory=dict, max_length=256)
    profiles: dict[Name, Profile] = Field(default_factory=dict, max_length=64)
    state_dir: str = ".agentrelay"
    max_active: int = Field(default=8, ge=1, le=64)
    global_max_active: int | None = Field(default=None, ge=1, le=4096)
    max_queue: int = Field(default=100, ge=1, le=1000)
    max_turns: int = Field(default=12, ge=1, le=40)
    max_runtime_s: float = Field(default=600, gt=0, le=3600)
    cooldown_s: float = Field(default=10, ge=0, le=300)
    endpoints: dict[Name, Endpoint] = Field(min_length=1, max_length=MAX_ENDPOINTS)
    sandbox: Sandbox | None = None
    profile_sandbox: Sandbox | None = None
    remote: RemoteConfig | None = None
    postgres_dsn_env: EnvName | None = None
    worker_endpoints: list[Name] | None = Field(default=None, max_length=MAX_ENDPOINTS)
    worker_workspaces: list[Name] | None = Field(default=None, max_length=64)
    worker_runners: list[Literal["builtin", "opencode"]] = Field(
        default_factory=lambda: ["builtin", "opencode"],
        min_length=1,
        max_length=2,
    )
    pools: dict[Name, Pool] = Field(default_factory=dict, max_length=128)
    workspaces: dict[Name, Workspace] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def check_links(self, info: ValidationInfo) -> "Settings":
        if len(self.endpoints) > self.endpoint_limit:
            raise ValueError("configured endpoints exceed endpoint_limit")
        for workspace in self.workspaces.values():
            if len(workspace.endpoints) > self.endpoint_limit:
                raise ValueError("workspace endpoints exceed endpoint_limit")
        for ep in self.endpoints.values():
            for model in ep.models.values():
                names = model.preferred_profiles
                if len(names) != len(set(names)) or set(names) - self.profiles.keys():
                    raise ValueError("unknown or duplicate preferred profile")
                if names and (
                    ep.selection != "auto"
                    or model.embedding_dimensions
                    or model.input_micros_per_million
                    or model.output_micros_per_million
                ):
                    raise ValueError("preferred profiles require automatic unmetered chat")
        for alias, tool in self.mcp_tools.items():
            if tool.server not in self.mcp_servers or tool.constants.keys() & tool.bindings.keys():
                raise ValueError("invalid MCP tool server or conflicting argument bindings")
            if alias in {
                "request_tool_access",
                "list_files",
                "read_file",
                "write_file",
                "delete_file",
            } or tool.name.lower().endswith(
                (
                    "submit_profile_job",
                    "submit_tool_enabled_job",
                    "submit_workspace_job",
                    "submit_text_completion",
                    "submit_job_batch",
                    "run_agent",
                    "local_complete",
                    "submit_batch",
                    "request_tool_access",
                )
            ):
                raise ValueError("recursive delegation is prohibited")
        secrets = {e.key_env for e in self.endpoints.values()} | {self.postgres_dsn_env}
        if self.remote:
            secrets.update(c.token_env for c in self.remote.clients.values())
        values = {os.getenv(k) for k in secrets if k} - {None, ""}
        for server in self.mcp_servers.values():
            key = server.token_env
            if key and (key in secrets or os.getenv(key) in values):
                raise ValueError("MCP servers require dedicated credentials")
        if self.postgres_dsn_env and (
            self.postgres_dsn_env in {endpoint.key_env for endpoint in self.endpoints.values()}
            or (
                self.remote
                and self.postgres_dsn_env
                in {client.token_env for client in self.remote.clients.values()}
            )
        ):
            raise ValueError("the PostgreSQL DSN environment variable must be dedicated")
        if self.worker_endpoints is not None and set(self.worker_endpoints) - self.endpoints.keys():
            raise ValueError("worker_endpoints includes an unknown endpoint")
        if (
            self.worker_workspaces is not None
            and set(self.worker_workspaces) - self.workspaces.keys()
        ):
            raise ValueError("worker_workspaces includes an unknown workspace")
        for name, endpoint in self.endpoints.items():
            if endpoint.pool is not None and endpoint.pool not in self.pools:
                raise ValueError(f"endpoint {name} has an unknown pool")
        if self.remote is not None:
            if self.remote.oidc and any(
                set(user.workspaces) - self.workspaces.keys()
                for user in self.remote.oidc.users.values()
            ):
                raise ValueError("an OIDC user has an unknown workspace")
            provider_envs = {config.key_env for config in self.endpoints.values() if config.key_env}
            provider_values = {os.getenv(name) for name in provider_envs} - {None, ""}
            for name, client in self.remote.clients.items():
                if set(client.workspaces) - self.workspaces.keys():
                    raise ValueError(f"remote client {name} has an unknown workspace")
                if (
                    client.token_env in provider_envs
                    or os.getenv(client.token_env) in provider_values
                ):
                    raise ValueError(
                        "remote bearer tokens and inference provider keys must be distinct"
                    )
        for name, workspace in self.workspaces.items():
            if set(workspace.profiles) - self.profiles.keys():
                raise ValueError("unknown agent profile")
            granted_names = {n for group in workspace.skills.values() for n in group}
            if set(workspace.published_skills) - granted_names:
                raise ValueError("published skills need a worker grant in the same workspace")
            if workspace.skill_endpoints and (
                not workspace.skills or set(workspace.skill_endpoints) - set(workspace.endpoints)
            ):
                raise ValueError("invalid skill endpoint restriction")
            if set(workspace.skills) - set(workspace.profiles):
                raise ValueError("unknown workspace skill profile")
            for key in workspace.profiles:
                profile_config = self.profiles[key]
                granted = workspace.skills.get(key, [])
                if profile_config.preset_skill and profile_config.preset_skill not in granted:
                    raise ValueError("preset skill requires a workspace grant")
                if key in workspace.skills and (
                    not 1 <= len(granted) <= 16
                    or len(set(granted)) != len(granted)
                    or profile_config.role
                    in {"create_embeddings", "semantic_search", "find_similar_jobs"}
                    or (
                        not workspace.text_only
                        and profile_config.role not in {"reasoner", "architect"}
                    )
                ):
                    raise ValueError("invalid skill grant")
            if workspace.mcp:
                for profile, aliases in workspace.mcp.profiles.items():
                    if (
                        profile not in workspace.profiles
                        or not 1 <= len(aliases) <= 16
                        or len(set(aliases)) != len(aliases)
                        or set(aliases) - self.mcp_tools.keys()
                        or self.profiles[profile].role
                        in {"create_embeddings", "semantic_search", "find_similar_jobs"}
                    ):
                        raise ValueError("invalid MCP profile or tool grant")
                    if not workspace.text_only and (
                        self.profiles[profile].role not in {"reasoner", "architect"}
                        or any(self.mcp_tools[a].visibility != "public" for a in aliases)
                    ):
                        raise ValueError("repository profiles support public reference tools only")
                    if len({self.mcp_tools[a].visibility for a in aliases}) != 1:
                        raise ValueError("separate public and private MCP tools by profile")
                for endpoint, models in workspace.mcp.models.items():
                    if (
                        endpoint not in workspace.endpoints
                        or endpoint not in self.endpoints
                        or not models
                        or any(
                            m not in self.endpoints[endpoint].models
                            or not self.endpoints[endpoint].models[m].tools
                            for m in models
                        )
                    ):
                        raise ValueError("MCP routes require granted tool-capable models")
            if workspace.temporary and self.postgres_dsn_env:
                raise ValueError("temporary repositories require local SQLite workers")
            if (workspace.allow_pdf or workspace.allow_analysis or workspace.allow_images) and (
                not self.profile_sandbox or not is_image_id(self.profile_sandbox.image)
            ):
                raise ValueError("profile processing requires a pinned sandbox image ID")
            if workspace.evaluations and not (workspace.protected_checks and workspace.writable):
                raise ValueError(
                    f"workspace {name} requires protected checks and proposals for evaluations"
                )
            if workspace.evidence_routing is not None:
                if workspace.evidence_routing.evaluation not in workspace.evaluations:
                    raise ValueError(f"workspace {name} has an unknown routing evaluation")
                if self.sandbox is None or not is_image_id(self.sandbox.image):
                    raise ValueError(
                        "evidence routing requires sandbox.image to pin a local sha256 image ID"
                    )
            if workspace.protected_checks and not workspace.opencode:
                raise ValueError(f"workspace {name} requires OpenCode to run its protected checks")
            if workspace.opencode and self.sandbox is None:
                raise ValueError(f"workspace {name} requires sandbox configuration")
            missing = set(workspace.endpoints) - self.endpoints.keys()
            if missing:
                raise ValueError(
                    f"workspace {name} has unknown endpoints: {', '.join(sorted(missing))}"
                )
            for target in workspace.local_recovery:
                if (
                    target not in workspace.endpoints
                    or self.endpoints[target].selection != "auto"
                    or any(
                        model.input_micros_per_million or model.output_micros_per_million
                        for model in self.endpoints[target].models.values()
                    )
                ):
                    raise ValueError(
                        "local recovery requires granted automatic, unmetered endpoints"
                    )
            policy = workspace.provider_backoff
            if workspace.embedding_endpoint:
                if workspace.embedding_endpoint not in workspace.endpoints:
                    raise ValueError("embedding endpoint must be granted in workspace endpoints")
                endpoint = self.endpoints[workspace.embedding_endpoint]
                if (
                    len(endpoint.models) != 1
                    or not next(iter(endpoint.models.values())).embedding_dimensions
                ):
                    raise ValueError("select a dedicated endpoint with one embedding model")
            if policy:
                if policy.pause_s > policy.window_s:
                    raise ValueError("provider pause must fit the sample window")
                if any(
                    route not in workspace.endpoints or self.endpoints[route].selection != "auto"
                    for route in policy.fallback_endpoints
                ):
                    raise ValueError("provider backoff requires allowed automatic endpoints")
            self.check_overflow(workspace)
        names = {
            skill
            for ws in self.workspaces.values()
            for group in ws.skills.values()
            for skill in group
        }
        if len(names) > 256:
            raise ValueError("too many granted skills")
        root = None
        if self.skills_dir:
            base = (info.context or {}).get("base", Path.cwd())
            root = base / Path(self.skills_dir).expanduser()
            resolved = root.resolve()
            for ws in self.workspaces.values():
                if ws.path:
                    checkout = (base / Path(ws.path).expanduser()).resolve()
                    if resolved.is_relative_to(checkout) or checkout.is_relative_to(resolved):
                        raise ValueError("keep skills outside repository workspaces")
        from . import skill_sync

        managed = skill_sync.validate_sources(root, self.skill_sources)
        if (info.context or {}).get("inspect_sources"):
            return self
        loaded = {}
        for source, entry in self.skill_sources.items():
            if names.intersection(entry.names):
                loaded.update(skill_sync.active(root, source, entry.names))
        self._skills = {
            name: loaded[name] if name in managed else load_skill(name, root)
            for name in sorted(names)
        }
        from .skill_extension import validate_publication

        for ws in self.workspaces.values():
            for name, digest in ws.published_skills.items():
                validate_publication(self.skill(name), digest)
        return self

    def skill(self, name: str) -> Skill:
        return self._skills[name]

    def check_overflow(self, workspace: Workspace) -> None:
        primary = [self.endpoints[name] for name in workspace.endpoints]
        if any(endpoint.selection == "overflow" for endpoint in primary):
            raise ValueError("put overflow endpoints in workspace.overflow only")
        policy = workspace.overflow
        if policy is None:
            return
        endpoint = self.endpoints.get(policy.endpoint)
        if endpoint is None or endpoint.selection != "overflow":
            raise ValueError("workspace overflow requires a dedicated overflow endpoint")
        if len(set(policy.models)) != len(policy.models) or any(
            name not in endpoint.models or not endpoint.models[name].tools for name in policy.models
        ):
            raise ValueError("overflow models must be unique configured tool-capable IDs")
        local = [
            model
            for route in primary
            if route.selection == "auto"
            for model in route.models.values()
            if model.tools
        ]
        if not local:
            raise ValueError("overflow requires an automatic tool-capable primary route")
        if workspace.budget.daily_spend_micros is None or any(
            m.input_micros_per_million is None or m.output_micros_per_million is None
            for m in [*local, *(endpoint.models[name] for name in policy.models)]
        ):
            raise ValueError("overflow requires daily_spend_micros and explicit model prices")

    def fingerprint(self) -> str:
        # Ignore mapping order but preserve the workspace overflow preference list.
        policy = self.model_dump(
            exclude={
                "endpoint_limit",
                "skill_sources",
                "skills_dir",
                "state_dir",
                "remote",
                "postgres_dsn_env",
                "worker_endpoints",
                "worker_workspaces",
                "worker_runners",
            }
        )
        if self.global_max_active is None:
            del policy["global_max_active"]
        if self._skills:
            policy["skill_versions"] = {k: v.version for k, v in self._skills.items()}
        if not policy["profile_sandbox"]:
            del policy["profile_sandbox"]
        if not policy["profiles"]:
            del policy["profiles"]
        for key in ("mcp_tools", "mcp_servers"):
            if not policy[key]:
                del policy[key]
        for server in policy.get("mcp_servers", {}).values():
            if server["unix_socket"] is None:
                del server["unix_socket"]
        for tool in policy.get("mcp_tools", {}).values():
            if tool["circuit_pause_s"] is None:
                del tool["circuit_pause_s"]
            if tool["empty_pause_s"] is None:
                del tool["empty_pause_s"]
            if not tool["url_hosts"]:
                del tool["url_hosts"]
        if policy["sandbox"] is None:
            del policy["sandbox"]
        for endpoint in policy["endpoints"].values():
            # Hash eligibility, not cosmetic labels. Preserve legacy non-local fingerprints.
            if endpoint["local"] and not endpoint["public_only"] and not endpoint["billing"]:
                endpoint["soft_local"] = True
            for field in ("provider", "local", "public_only", "billing"):
                del endpoint[field]
            if not endpoint["gpu_resources"]:
                del endpoint["gpu_resources"]
            if not endpoint["isolated_backend"]:
                del endpoint["isolated_backend"]
            if not endpoint["require_model_pin"]:
                del endpoint["require_model_pin"]
            if not endpoint["allow_insecure_broker_http"]:
                del endpoint["allow_insecure_broker_http"]
            if not endpoint["broker_health_urls"]:
                del endpoint["broker_health_urls"]
            if endpoint["adaptive_output_tokens"] is None:
                del endpoint["adaptive_output_tokens"]
            if endpoint["vision_load_s"] == 30:
                del endpoint["vision_load_s"]
            if endpoint["profile_timeout_floor_s"] is None:
                del endpoint["profile_timeout_floor_s"]
            if endpoint["adaptive_timeout_s"] is None:
                del endpoint["adaptive_timeout_s"]
            if endpoint["gpu_admission"] and endpoint["gpu_admission"]["capacity_file"] is None:
                del endpoint["gpu_admission"]["capacity_file"]
            if endpoint["unix_socket"] is None:
                del endpoint["unix_socket"]
            if endpoint["gpu_admission"] is None:
                del endpoint["gpu_admission"]
            if endpoint["selection"] == "auto":
                del endpoint["selection"]
            if not endpoint["openai_stream_usage"]:
                del endpoint["openai_stream_usage"]
            for model in endpoint["models"].values():
                if not model["preferred_profiles"]:
                    del model["preferred_profiles"]
                if not model["preferred_for"]:
                    del model["preferred_for"]
                if model["embedding_dimensions"] is None:
                    del model["embedding_dimensions"]
                if not model["vision"]:
                    del model["vision"]
                # Guidance and reference rates do not affect admission or billing limits.
                del model["guidance"]
                del model["reference"]
                for field in ("input_micros_per_million", "output_micros_per_million"):
                    if model[field] is None:
                        del model[field]
        for workspace in policy["workspaces"].values():
            workspace.pop("published_skills", None)
            if workspace["adaptive_min_samples"] == 5:
                del workspace["adaptive_min_samples"]
            if not workspace["retry_prepared_inputs"]:
                del workspace["retry_prepared_inputs"]
            if not workspace["local_recovery"]:
                del workspace["local_recovery"]
            for key in (
                "skills",
                "skill_endpoints",
                "profiles",
                "session_turns",
                "provider_backoff",
                "research_sources",
                "allow_pdf",
                "allow_images",
                "embedding_endpoint",
                "mcp",
                "allow_analysis",
                "temporary",
            ):
                if not workspace[key]:
                    del workspace[key]
            if not workspace["text_only"]:
                del workspace["text_only"]
            if not workspace["opencode"]:
                del workspace["opencode"]
            if not workspace["checks"]:
                del workspace["checks"]
            if not workspace["protected_checks"]:
                del workspace["protected_checks"]
            if not any(value is not None for value in workspace["budget"].values()):
                del workspace["budget"]
            for field in ("retention_days", "evaluations", "evidence_routing", "overflow"):
                if not workspace[field]:
                    del workspace[field]
        canonical = json.dumps(policy, sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()


def is_image_id(image: str) -> bool:
    prefix, _, digest = image.partition(":")
    return prefix == "sha256" and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)


def load_settings(path: Path) -> Settings:
    path = path.resolve(strict=True)
    with path.open("rb") as stream:
        settings = Settings.model_validate(tomllib.load(stream), context={"base": path.parent})
    settings.state_dir = str((path.parent / Path(settings.state_dir).expanduser()).resolve())
    if settings.remote:
        for field in ("tls_cert", "tls_key"):
            relative = getattr(settings.remote, field)
            if relative:
                setattr(settings.remote, field, str((path.parent / relative).resolve()))
    for workspace in settings.workspaces.values():
        if workspace.path is not None:
            workspace.path = str((path.parent / Path(workspace.path).expanduser()).resolve())
    return settings
