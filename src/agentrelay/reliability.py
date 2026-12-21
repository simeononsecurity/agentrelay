"""Bounded recovery. No new grants, remote probes or independent child jobs."""

import json
import math

from .admission import capacity_hint, gpu_admission
from .domain import JobRequest, RelayError


class ContextLimit(RelayError):
    pass


class EvidenceFailure(RelayError):
    def __init__(self, empty: bool):
        self.empty = empty
        super().__init__(
            "Required evidence was empty."
            if empty
            else "Required MCP lookup failed. Check tool history."
        )


def estimate(text: str) -> int:
    # Approximation without loading a provider tokenizer. Account for dense Unicode.
    return math.ceil(len(text.encode()) / 3)


def size(request: JobRequest) -> tuple[int, int]:
    data = request.task
    a = request.assignment
    if a:
        data += json.dumps(
            [a.document_text, a.review_text, a.texts, a.mcp.inputs if a.mcp else None],
            ensure_ascii=False,
        )
    reserve = 2048 if request.mode in ("inspect", "propose") else 256
    if a and a.image_base64:
        reserve += 1024
    return estimate(data) + reserve, len(json.dumps(data)) + 1024


def fits(route, tokens, wire):
    context = route.model_config.context_tokens
    output = 0 if route.model_config.embedding_dimensions else route.config.max_output_tokens
    return (not context or tokens + output <= context) and wire <= route.config.max_request_bytes


def local(request, route, workspace):
    return bool(
        workspace
        and route.endpoint in workspace.local_recovery
        and request.runner == "builtin"
        and request.purpose == "work"
        and request.mode in ("complete", "inspect")
        and not request.grant_id
        and not request.evaluation
        and not (
            request.assignment
            and (
                request.assignment.mcp
                or request.assignment.parent_job_id
                or request.assignment.pdf_base64
                or request.assignment.image_base64
                or request.assignment.values
                or request.assignment.texts
                or request.assignment.public_query
            )
        )
    )


def splittable(request, route, workspace):
    a = request.assignment
    return (
        local(request, route, workspace)
        and a
        and (a.review_text or a.document_text)
        and request.mode == "complete"
    )


def duration(route, tokens, expected, throughput=None):
    config = route.config
    if not config.adaptive_timeout_s:
        return config.timeout_s
    state = gpu_admission(config.gpu_admission)
    _, delay = capacity_hint(config.gpu_admission)
    if state in ("busy", "unleased"):
        delay = max(delay, 60 if state == "busy" else 30)
    # History measures a whole successful job. Use a generous floor for prompt processing.
    generation = min(1024, config.max_output_tokens) / throughput if throughput else 0
    predicted = max(config.timeout_s, (expected or 0) * 1.5, generation)
    return min(config.adaptive_timeout_s, math.ceil(predicted + tokens / 128 + delay))


def retry_cause(error):
    if error.status in (502, 503):
        return f"http_{error.status}"
    if str(error) == "endpoint request timed out":
        return "timeout"
    return None


def provider_kind(error):
    if str(error).startswith("request byte budget"):
        return "context"
    if str(error).startswith("endpoint blocked"):
        return "policy"
    if str(error).startswith(("endpoint stopped", "endpoint returned an invalid or unsupported")):
        return "model"
    return "provider"


def chunks(text, fits_part, limit):
    """Split only the data. Never truncate a task, a result or required evidence."""
    parts = []
    while text:
        if len(parts) >= limit:
            raise ContextLimit("document needs more segments than the turn budget")
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if fits_part(text[:mid]):
                low = mid
            else:
                high = mid - 1
        if not low:
            raise ContextLimit("task leaves no room for evidence")
        if low < len(text):
            boundary = text.rfind(" ", low // 2, low)
            if boundary >= 0:
                low = boundary + 1
        parts.append(text[:low])
        text = text[low:]
    return parts
