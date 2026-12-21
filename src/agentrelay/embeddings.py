"""Bounded embedding jobs. Ranking uses one model call and no secondary index."""

import json
import math

from .config import Settings
from .controls import BudgetExceeded
from .domain import JobRequest, RelayError, Usage
from .providers import Provider, ProviderError, token_count
from .store import Store
from .stream_usage import record_usage

ROLES = {
    "create_embeddings": "Embed task followed by optional texts. Returns vectors in input order.",
    "semantic_search": "Rank supplied texts against task. Returns zero-based indexes and scores.",
    "find_similar_jobs": "Rank recent private plain-text tasks. Returns IDs and scores.",
}


def validate(settings: Settings, request: JobRequest, role: str, fields: set[str]) -> None:
    assignment = request.assignment
    workspace = settings.workspaces[request.workspace]
    allowed = {
        "create_embeddings": {"texts"},
        "semantic_search": {"texts", "top_k"},
        "find_similar_jobs": {"top_k"},
    }
    if (
        assignment.parent_job_id
        or fields - allowed[role]
        or (role == "semantic_search" and not assignment.texts)
    ):
        raise RelayError("invalid embedding profile inputs or session")
    texts = [request.task, *(assignment.texts or [])]
    if any(not t.strip() or len(t) > 4096 or "\x00" in t for t in texts):
        raise RelayError("each embedding input requires 1 to 4096 nonblank characters")
    endpoint = settings.endpoints[workspace.embedding_endpoint]
    dims = next(iter(endpoint.models.values())).embedding_dimensions
    limit = 8192 if role == "create_embeddings" else 32768
    if len(texts) > 8 + int(role == "semantic_search") or len(texts) * dims > limit:
        raise RelayError("reduce the batch size for this embedding model")


def recent(store: Store, settings: Settings, job_id: str, request: JobRequest, limit: int):
    """Only tasks from the same principal, purpose and policy. Never retrieve results."""
    days = settings.workspaces[request.workspace].retention_days
    with store.connect() as conn:
        owner = conn.execute("SELECT owner FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        cutoff = store.database_now(conn) - days * 86400
        return conn.execute(
            "SELECT id, json_extract(request, '$.task') FROM jobs WHERE workspace=? "
            "AND owner IS NOT DISTINCT FROM ? AND fingerprint=? AND mode='complete' "
            "AND status='succeeded' AND artifact_expired=0 AND finished_at>? "
            "AND json_extract(request, '$.purpose')=? "
            "AND json_extract(request, '$.assignment.profile') IS NULL "
            "ORDER BY finished_at DESC, id DESC LIMIT ?",
            (request.workspace, owner, settings.fingerprint(), cutoff, request.purpose, limit),
        ).fetchall()


def parse_vectors(payload: dict, size: int, dimensions: int) -> list[list[float]]:
    error = ProviderError("invalid embedding response, check batch indexes and dimensions")
    rows = payload.get("data")
    if not isinstance(rows, list) or len(rows) != size:
        raise error
    ordered = {}
    for row in rows:
        if not isinstance(row, dict):
            raise error
        index, vector = row.get("index"), row.get("embedding")
        if (
            type(index) is not int
            or not 0 <= index < size
            or index in ordered
            or not isinstance(vector, list)
            or len(vector) != dimensions
            or any(type(x) not in (int, float) or not -1e38 <= x <= 1e38 for x in vector)
            or not any(vector)
        ):
            raise error
        ordered[index] = vector
    return [ordered[i] for i in range(size)]


def unit(vector: list[float]) -> list[float]:
    norm = math.hypot(*vector)
    return [x / norm for x in vector]


async def execute(
    store: Store,
    settings: Settings,
    job_id: str,
    request: JobRequest,
    role: str,
    provider: Provider,
    model: str,
    usage: Usage,
) -> str:
    dims = provider.endpoint.models[model].embedding_dimensions
    result = {"model": model, "dimensions": dims}
    texts = request.assignment.texts or []
    ids = []
    if role == "find_similar_jobs":
        rows = recent(store, settings, job_id, request, min(8, 32768 // dims - 1))
        if not rows:
            return json.dumps({**result, "matches": []})
        ids = [row[0] for row in rows]
        texts = [row[1][:4096] for row in rows]
    inputs = [request.task, *texts]
    body = {"model": model, "input": inputs, "encoding_format": "float"}
    usage.requests += 1
    try:
        payload = await provider.request("POST", "/embeddings", body)
        vectors = parse_vectors(payload, len(inputs), dims)
    except BudgetExceeded:
        usage.requests -= 1
        raise
    except BaseException:
        provider.settle_budget((None, None))
        raise
    info = payload.get("usage")
    count = token_count(info.get("prompt_tokens")) if isinstance(info, dict) else None
    provider.settle_budget((count, 0))
    record_usage(usage, (count, 0))
    if role == "create_embeddings":
        result["vectors"] = vectors
    else:
        query = unit(vectors[0])
        matches = []
        for i, vector in enumerate(vectors[1:]):
            score = math.sumprod(query, unit(vector))
            key = {"job_id": ids[i]} if ids else {"index": i}
            matches.append({**key, "score": max(-1.0, min(1.0, score))})
        matches.sort(key=lambda row: -row["score"])
        result["matches"] = matches[: request.assignment.top_k or 3]
    return json.dumps(result, allow_nan=False, separators=(",", ":"))
