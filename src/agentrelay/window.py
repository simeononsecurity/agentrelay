"""Transactional backpressure for independent submissions and atomic batches."""

from collections import Counter

from .domain import RelayError


def slots(conn, settings, workspace, endpoint=None):
    ws = settings.workspaces.get(workspace)
    if not ws or not ws.submission_waves:
        return None
    waves = ws.submission_waves
    limit = settings.global_max_active or settings.max_active
    local = min(limit, ws.budget.max_concurrent or limit)
    total, space, pinned = conn.execute(
        """
    SELECT COUNT(*),COUNT(CASE WHEN workspace=? THEN 1 END),
        COUNT(CASE WHEN COALESCE(endpoint,json_extract(request,'$.endpoint'))=? THEN 1 END)
    FROM jobs WHERE status IN ('queued','running')
    """,
        (workspace, endpoint),
    ).fetchone()
    room = min(limit * waves - total, local * waves - space)
    if endpoint:
        room = min(room, settings.endpoints[endpoint].capacity * waves - pinned)
    return max(0, room)


def check_window(conn, settings, jobs):
    # Caller holds the queue write lock. Replays return before admission.
    workspace = jobs[0].workspace
    free = slots(conn, settings, workspace)
    if free is None:
        return
    pins = Counter(j.endpoint for j in jobs if j.endpoint)
    if len(jobs) > free or any(n > slots(conn, settings, workspace, e) for e, n in pins.items()):
        raise RelayError("submission window full; wait for completion and resubmit a smaller group")
