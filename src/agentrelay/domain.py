from typing import Annotated, Literal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from .config import ModelId, ModelPricing, Name, Overflow, SelectionMode, StrictModel

Mode = Literal["inspect", "propose", "complete", "combine"]
Runner = Literal["builtin", "opencode"]
Purpose = Literal["work", "test"]
FailureKind = Literal[
    "provider", "verification", "timeout", "sandbox", "worker", "policy", "budget", "conflict"
]
Comparison = Literal["passed_both", "regression", "fails_on_both", "fixed", "inconclusive"]
RouteState = Literal[
    "available", "credential_missing", "capacity", "shared_pool_capacity", "cooldown"
]
RouteReason = Literal[
    "endpoint_pinned",
    "only_available",
    "configured_priority",
    "lower_utilization",
    "stable_order",
    "benchmark_pass_rate",
    "capacity_overflow",
]
Status = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
JobId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
RequestId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Task = Annotated[str, Field(min_length=1, max_length=16_000)]


class RelayError(RuntimeError):
    """An actionable failure safe to display to a local MCP client."""


class JobRequest(StrictModel):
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


class RouteDecision(BaseModel):
    pricing: ModelPricing | None = None
    reason: RouteReason
    selected_endpoint: Name
    selected_model: ModelId
    requested_endpoint: Name | None
    requested_model: ModelId | None
    candidates: list[RouteCandidate]
    evidence: list[EvidenceSample] = Field(default_factory=list)


class JobDetail(JobSummary):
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


class RouteInfo(BaseModel):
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
