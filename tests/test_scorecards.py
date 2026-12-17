import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agentrelay.domain import RelayError
from agentrelay.scorecards import scorecards
from agentrelay.store import Store

NOW = 2_000_000_000.0


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("agentrelay.scorecards.time.time", lambda: NOW)
    return Store(tmp_path / "state")


def insert_job(
    store,
    *,
    endpoint="local",
    model="coder",
    workspace="code",
    started=NOW - 20,
    submitted=NOW - 25,
    finished=NOW - 10,
    status="succeeded",
    usage=None,
    checks=(),
    protected=(),
    failure_kind=None,
):
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs(
                id, request, mode, workspace, status, fingerprint, endpoint, model,
                submitted_at, started_at, finished_at, usage, checks, protected_checks, failure_kind
            ) VALUES (?, '{}', 'propose', ?, ?, 'test', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid4().hex,
                workspace,
                status,
                endpoint,
                model,
                submitted,
                started,
                finished,
                json.dumps(usage or {}),
                json.dumps(checks),
                json.dumps(protected),
                failure_kind,
            ),
        )


def repo_check(outcome):
    return {"name": "repository", "outcome": outcome, "output": "private log"}


def protected_check(base, candidate, comparison):
    return {
        "name": "acceptance",
        "base": {"outcome": base, "output": "private log"},
        "candidate": {"outcome": candidate, "output": "private log"},
        "comparison": comparison,
    }


def test_scorecards_distinguish_execution_acceptance_and_missing_tokens(store):
    insert_job(
        store,
        usage={"input_tokens": 30, "output_tokens": 0},
        checks=[repo_check("passed")],
        protected=[protected_check("passed", "passed", "passed_both")],
    )
    insert_job(
        store,
        status="failed",
        failure_kind="checks",
        checks=[repo_check("failed")],
        protected=[
            protected_check("passed", "failed", "regression"),
            protected_check("passed", "failed", "regression"),
        ],
    )
    insert_job(
        store,
        status="failed",
        failure_kind="provider",
        usage={"input_tokens": 0, "output_tokens": None},
    )
    insert_job(
        store,
        status="failed",
        checks=[repo_check("timed_out")],
        protected=[protected_check("passed", "unavailable", "inconclusive")],
    )
    insert_job(store, status="cancelled")
    insert_job(store, status="interrupted")
    insert_job(store, status="running", finished=None)
    insert_job(store, started=None, status="queued", finished=None)
    insert_job(store, started=NOW - 8 * 86_400, submitted=NOW - 9 * 86_400)
    insert_job(store, started=NOW + 1)
    insert_job(store, workspace="elsewhere")
    insert_job(store, model="chat")

    report = scorecards(store, days=7, workspace="code", model="coder")
    assert report.window_end == NOW
    assert report.window_start == NOW - 7 * 86_400
    assert len(report.routes) == 1
    route = report.routes[0]
    assert route.started_jobs == 7
    assert route.running_jobs == 1 and route.succeeded_jobs == 1
    assert route.failed_jobs == 3 and route.provider_failures == 1
    assert route.cancelled_jobs == 1 and route.interrupted_jobs == 1
    assert route.average_queue_s == 5
    assert route.average_run_s == 10 and route.run_time_samples == 6
    assert route.input_tokens == 30 and route.input_token_samples == 2
    assert route.output_tokens == 0 and route.output_token_samples == 1
    assert route.repository_checks.model_dump() == {
        "checked_jobs": 3,
        "passed_jobs": 1,
        "failed_jobs": 1,
        "inconclusive_jobs": 1,
        "conclusive_jobs": 2,
        "pass_rate": 0.5,
    }
    assert route.protected_checks.pass_rate == 0.5
    assert route.protected_checks.regression_jobs == 1
    assert "private log" not in report.model_dump_json()


def test_scorecards_page_by_route_and_hold_the_window(store, monkeypatch):
    insert_job(store, endpoint="a", model="one")
    insert_job(store, endpoint="a", model="two")
    insert_job(store, endpoint="b", model="one")
    insert_job(store, endpoint="c", model="other")

    first = scorecards(store, limit=2)
    assert [(row.endpoint, row.model) for row in first.routes] == [("a", "one"), ("a", "two")]
    assert first.next_before is not None
    assert first.routes[0].input_tokens is None and first.routes[0].input_token_samples == 0
    assert first.routes[0].protected_checks.pass_rate is None

    monkeypatch.setattr("agentrelay.scorecards.time.time", lambda: NOW + 100)
    insert_job(store, endpoint="d", started=NOW + 20)
    continuation = scorecards(store, limit=2, before=first.next_before)
    assert continuation.window_end == first.window_end
    assert [(row.endpoint, row.model) for row in continuation.routes] == [
        ("b", "one"),
        ("c", "other"),
    ]
    assert continuation.next_before is None
    assert [row.endpoint for row in scorecards(store, endpoint="b").routes] == ["b"]
    assert len(scorecards(store).routes) == 5
    with pytest.raises(RelayError, match="does not match"):
        scorecards(store, before=first.next_before, days=7)
    with pytest.raises(RelayError, match="invalid scorecard page cursor"):
        scorecards(store, before="not-json!")
    with pytest.raises(RelayError, match="limit must be"):
        scorecards(store, limit=0)
    with pytest.raises(ValidationError):
        scorecards(store, days=366)
