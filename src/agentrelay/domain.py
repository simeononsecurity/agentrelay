from typing import Annotated, Literal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from .config import (
    Billing,
    Complexity,
    ModelId,
    ModelPricing,
    Name,
    Overflow,
    ProviderLabel,
    SelectionMode,
    Source,
    StrictModel,
)

Mode = Literal["inspect", "propose", "complete", "combine"]
Runner = Literal["builtin", "opencode"]
Purpose = Literal["work", "test"]
Orchestrator = Literal["codex", "opencode", "hermes", "other"]
TaskClass = Literal["coding", "reasoning", "research", "tools", "vision", "embeddings"]
FailureKind = Literal[
    "empty_evidence",
    "tool",
    "model",
    "context",
    "provider",
    "verification",
    "timeout",
    "sandbox",
    "worker",
    "policy",
    "budget",
    "conflict",
]
Comparison = Literal["passed_both", "regression", "fails_on_both", "fixed", "inconclusive"]
RouteState = Literal[
    "available",
    "credential_missing",
    "capacity",
    "shared_pool_capacity",
    "gpu_conflict",
    "cooldown",
    "broker_unavailable",
]
RouteReason = Literal[
    "soft_preference",
    "resident_model",
    "profile_preference",
    "task_complexity",
    "endpoint_pinned",
    "only_available",
    "configured_priority",
    "lower_utilization",
    "stable_order",
    "benchmark_pass_rate",
    "capacity_overflow",
    "provider_backoff",
    "gpu_contention",
    "task_success",
    "estimated_runtime",
    "retry",
    "context_fit",
    "recovery_probe",
]
Status = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
JobId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
RequestId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Task = Annotated[str, Field(min_length=1, max_length=16_000)]
EmbeddingText = Annotated[str, Field(min_length=1, max_length=4096)]
EmbeddingTexts = Annotated[list[EmbeddingText], Field(min_length=1, max_length=8)]
TopK = Annotated[int, Field(ge=1, le=8)]


class RelayError(RuntimeError):
    """An actionable failure safe to display to a local MCP client."""


class ToolRequest(StrictModel):
    required: list[Name] | None = Field(
        default=None, min_length=1, max_length=8, exclude_if=lambda v: v is None
    )
    inputs: dict[Name, Annotated[str, Field(min_length=1, max_length=1024)]] = Field(
        default_factory=dict, max_length=16
    )
    tools: list[Name] | None = Field(default=None, min_length=1, max_length=16)
    dynamic: bool = False


SkillDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SkillVariant = Literal["compact", "full"]


class Assignment(StrictModel):
    skills: list[Name] = Field(default_factory=list, max_length=3, exclude_if=lambda v: not v)
    skill_versions: dict[Name, SkillDigest] = Field(
        default_factory=dict, max_length=3, exclude_if=lambda v: not v
    )
    skill_variant: SkillVariant | None = Field(default=None, exclude_if=lambda v: v is None)

    mcp: ToolRequest | None = Field(default=None, exclude_if=lambda v: v is None)
    texts: EmbeddingTexts | None = Field(default=None, exclude_if=lambda v: v is None)
    top_k: TopK | None = Field(default=None, exclude_if=lambda v: v is None)
    profile: Name
    parent_job_id: JobId | None = None
    document_text: str | None = Field(default=None, min_length=1, max_length=48000)
    pdf_base64: str | None = Field(default=None, min_length=8, max_length=2800000)
    image_base64: str | None = Field(
        default=None,
        min_length=8,
        max_length=2_666_668,
        exclude_if=lambda v: v is None,
        repr=False,
        description="Raw base64 of one PNG or JPEG up to 2 MB. No URL or path.",
    )
    review_text: str | None = Field(default=None, min_length=1, max_length=32000)
    public_query: str | None = Field(default=None, min_length=1, max_length=256)
    source: Source | None = None
    values: list[Annotated[float, Field(ge=-1e100, le=1e100, allow_inf_nan=False)]] | None = Field(
        default=None, min_length=1, max_length=5000
    )


class JobRequest(StrictModel):
    preferred_model: ModelId | None = Field(default=None, exclude_if=lambda v: v is None)
    orchestrator: Orchestrator | None = Field(default=None, exclude_if=lambda v: v is None)
    assignment: Assignment | None = Field(default=None, exclude_if=lambda v: v is None)
    grant_id: JobId | None = Field(default=None, exclude_if=lambda v: v is None)
    complexity: Complexity | None = Field(default=None, exclude_if=lambda v: v is None)
    task: Task
    purpose: Purpose = "work"
    runner: Runner = "builtin"
    mode: Mode = "inspect"
    workspace: Name | None = None
    endpoint: Name | None = None
    model: ModelId | None = None
    request_id: RequestId | None = None
    source_job_ids: list[JobId] = Field(default_factory=list, max_length=12)
    evaluation: Name | None = None
    evidence_key: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None

    @field_validator("task")
    @classmethod
    def check_task(cls, value: str) -> str:
        if not value.strip() or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ValueError("task must contain valid, nonblank Unicode text")
        return value

    @model_validator(mode="after")
    def check_workspace(self) -> "JobRequest":
        if self.assignment and not self.workspace:
            raise ValueError("profile jobs require a workspace")
        if (
            self.assignment
            and self.mode != "complete"
            and (
                self.mode not in {"inspect", "propose"}
                or self.grant_id
                or self.runner != "builtin"
                or not (self.assignment.mcp or self.assignment.skills)
                or set(self.assignment.model_dump(exclude_none=True))
                - {"profile", "mcp", "skills", "skill_versions", "skill_variant"}
            )
        ):
            raise ValueError(
                "repository lookups require a built-in job with only profile and mcp or skills"
            )
        if self.grant_id and (self.mode != "inspect" or self.runner != "builtin"):
            raise ValueError("temporary grants permit only built-in inspection")
        if self.workspace is None and self.mode != "complete":
            raise ValueError("repository jobs require a workspace")
        if self.mode == "combine":
            if (
                len(set(self.source_job_ids)) != len(self.source_job_ids)
                or len(self.source_job_ids) < 2
            ):
                raise ValueError("combined verification requires at least two distinct jobs")
            if self.runner != "builtin" or self.endpoint is not None or self.model is not None:
                raise ValueError("combined verification does not select an inference route")
        elif self.source_job_ids:
            raise ValueError("source jobs require combined verification")
        if (self.evaluation is None) != (self.evidence_key is None):
            raise ValueError("evaluation jobs require cohort evidence")
        if self.evaluation is not None and (self.mode != "propose" or self.runner != "opencode"):
            raise ValueError("evaluations require a protected OpenCode proposal")
        if self.runner == "opencode":
            if self.mode == "complete":
                raise ValueError("OpenCode runner requires a workspace")
            if "\0" in self.task:
                raise ValueError("OpenCode tasks must not contain NUL characters")
        return self


class Usage(BaseModel):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    requests: int = 0


class JobSummary(BaseModel):
    profile: Name | None = None
    parent_job_id: JobId | None = None
    purpose: Purpose | None = None
    id: JobId
    status: Status
    mode: Mode
    workspace: Name | None = None
    endpoint: Name | None = None
    model: ModelId | None = None
    commit: str | None = None
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    cancel_requested: bool = False
    has_patch: bool = False


class CheckResult(BaseModel):
    name: Name
    outcome: Literal["passed", "failed", "timed_out", "unavailable"]
    exit_code: int | None
    output: str = Field(max_length=4000)


class ProtectedCheckResult(BaseModel):
    name: Name
    base: CheckResult
    candidate: CheckResult
    comparison: Comparison
    image_id: str | None = None


class RouteCandidate(BaseModel):
    endpoint: Name
    model: ModelId
    eligible_models: int
    state: RouteState
    priority: int
    active: int
    capacity: int
    pool: Name | None = None
    pool_active: int | None = None
    pool_capacity: int | None = None
    cooldown_remaining_s: float | None = None


class EvidenceSample(BaseModel):
    endpoint: Name
    model: ModelId
    samples: int
    passed: int

    @computed_field
    @property
    def pass_rate(self) -> float | None:
        return self.passed / self.samples if self.samples else None


class Retry(BaseModel):
    endpoint: Name
    model: ModelId
    reason: RouteReason
    cause: Literal["http_500", "http_502", "http_503", "timeout"]
    failed_at: float
    latency_ms: int | None = None


class SkillRating(StrictModel):
    baseline: int = Field(ge=0, le=100)
    candidate: int = Field(ge=0, le=100)


Admission = Literal["unknown", "busy", "unleased", "resident"]


class RouteDecision(BaseModel):
    load_state: Admission = "unknown"
    startup_estimate_s: int = 0
    gpu_placement: Literal["shared", "isolated"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    skill_rating: SkillRating | None = Field(default=None, exclude_if=lambda v: v is None)
    skill_control: bool = Field(default=False, exclude_if=lambda v: not v)
    skill_versions: dict[Name, SkillDigest] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    skill_variant: SkillVariant | None = Field(default=None, exclude_if=lambda v: v is None)
    skill_input_tokens_estimate: int = Field(default=0, exclude_if=lambda v: not v)
    complexity: Complexity | None = None
    output_limit: int | None = None
    continuations: int = 0
    inference_completed: bool | None = None
    retry: Retry | None = None
    retry_started_at: float | None = None
    estimated_input_tokens: int | None = None
    profile_samples: int = 0
    timeout_s: float | None = None
    latency_ms: list[int] = Field(default_factory=list)
    segments: int = 0
    required_count: int = 0
    verified_count: int = 0
    pin_assessment: Literal["aligned", "different", "restricted"] | None = None
    task_class: TaskClass | None = None
    expected_run_s: float | None = None
    pricing: ModelPricing | None = None
    reason: RouteReason
    selected_endpoint: Name
    selected_model: ModelId
    requested_endpoint: Name | None
    requested_model: ModelId | None
    candidates: list[RouteCandidate]
    evidence: list[EvidenceSample] = Field(default_factory=list)


class ToolEvent(BaseModel):
    latency_ms: int | None = None
    issue: str | None = None
    tool: str
    outcome: str
    occurred_at: float


class JobDetail(JobSummary):
    tool_history: list[ToolEvent] = Field(default_factory=list)
    grant_id: JobId | None = None
    runner: Runner = "builtin"
    checks: list[CheckResult] = Field(default_factory=list)
    protected_checks: list[ProtectedCheckResult] = Field(default_factory=list)
    requested_endpoint: Name | None = None
    routing: RouteDecision | None = None
    failure_kind: FailureKind | None = None
    requested_model: ModelId | None = None
    result: str | None = None
    error: str | None = None
    usage: Usage = Field(default_factory=Usage)
    changed_paths: list[str] = Field(default_factory=list)
    source_job_ids: list[JobId] = Field(default_factory=list)
    merge_conflicts: list[str] = Field(default_factory=list)
    evaluation: Name | None = None
    artifact_expired: bool = False

    @computed_field
    @property
    def estimated_cost_micros(self) -> int | None:
        rates = self.routing.pricing if self.routing else None
        return rates.estimate(self.usage.input_tokens, self.usage.output_tokens) if rates else None

    @computed_field
    @property
    def reference_cost_micros(self) -> int | None:
        rates = self.routing.pricing if self.routing else None
        if rates and rates.reference:
            return rates.reference.estimate(self.usage.input_tokens, self.usage.output_tokens)
        return None


class JobsPage(BaseModel):
    jobs: list[JobSummary]
    next_before: JobId | None = None


class JobProgress(BaseModel):
    """A bounded status view without user text, paths, errors or check logs."""

    status: Status
    queue_position: int | None
    endpoint: Name | None
    model: ModelId | None
    routing_reason: RouteReason | None
    checks: dict[Name, str]
    protected_checks: dict[Name, Comparison]
    failure_kind: FailureKind | None
    cancel_requested: bool
    has_patch: bool
    artifact_expired: bool


class SubmissionLookup(BaseModel):
    job_id: JobId | None
    batch_id: JobId | None


class Patch(BaseModel):
    id: JobId
    commit: str
    patch: str
    checks: list[CheckResult] = Field(default_factory=list)
    protected_checks: list[ProtectedCheckResult] = Field(default_factory=list)


class ModelHealth(BaseModel):
    samples: int = 0
    successes: int = 0
    transient_failures: int = 0
    latest_at: float | None = None
    average_run_s: float | None = None
    pause_remaining_s: int = 0
    advice: Literal[
        "unknown",
        "available",
        "avoid",
        "prefer",
        "opt_in",
        "scheduler_only",
        "capacity",
        "missing_credential",
        "insufficient_evidence",
        "recovering",
    ] = "unknown"


class RouteInfo(BaseModel):
    gpu_conflict: bool = False
    global_active: int = 0
    global_capacity: int | None = None
    provider: ProviderLabel | None = None
    local: bool = False
    public_only: bool = False
    billing: Billing | None = None
    require_model_pin: bool = False
    preferred_profiles: list[Name] = Field(default_factory=list)
    preferred_for: Complexity | None = None
    broker_health: dict[Name, Literal["ready", "busy", "down", "unknown"]] = Field(
        default_factory=dict
    )
    embedding_dimensions: int | None = None
    vision: bool = False
    gpu_admission: Admission = "unknown"
    active: int = 0
    pool_active: int | None = None
    workspace_health: dict[Name, ModelHealth] = Field(default_factory=dict)
    pricing: ModelPricing = Field(default_factory=ModelPricing)
    selection: SelectionMode = "auto"
    guidance: str | None = None
    endpoint: Name
    model: ModelId
    protocol: Literal["openai", "anthropic"]
    capacity: int
    priority: int
    pool: Name | None
    pool_capacity: int | None
    context_tokens: int | None
    tools: bool
    credential_ready: bool


class WorkspaceInfo(BaseModel):
    temporary: bool = False
    profiles: list[Name] = Field(default_factory=list)
    text_only: bool = False
    name: Name
    overflow: Overflow | None = None
    endpoints: list[Name]
    writable: bool
    commit: str | None = None
    opencode: bool = False
    checks: list[Name] = Field(default_factory=list)
    protected_checks: list[Name] = Field(default_factory=list)


class ProbeInfo(BaseModel):
    endpoint: Name
    reachable: bool
    served_models: list[str] = Field(default_factory=list)
    missing_models: list[str] = Field(default_factory=list)
    latency_ms: int
    error: str | None = None
