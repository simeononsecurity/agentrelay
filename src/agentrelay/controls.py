import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from .domain import RelayError

if TYPE_CHECKING:
    from .config import ModelConfig, WorkspaceBudget
    from .store import Store

BUDGET_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS budget_days (
        workspace TEXT NOT NULL,
        day TEXT NOT NULL,
        tokens INTEGER NOT NULL,
        spend_micros INTEGER NOT NULL,
        PRIMARY KEY (workspace, day)
    )
    """,
)


class BudgetExceeded(RelayError):
    """The workspace cannot reserve another provider request."""


class BudgetStatus(BaseModel):
    workspace: str
    day_utc: str
    accounted_tokens: int
    daily_tokens: int | None
    estimated_spend_micros: int
    daily_spend_micros: int | None
    max_concurrent: int | None


def current_day() -> str:
    return datetime.fromtimestamp(time.time(), UTC).date().isoformat()


def estimate_cost(tokens: int, rate: int | None) -> int:
    return (tokens * (rate or 0) + 999_999) // 1_000_000


@dataclass(frozen=True)
class Reservation:
    day: str
    input_tokens: int
    output_tokens: int


class BudgetMeter:
    def __init__(
        self,
        store: "Store",
        workspace: str,
        policy: "WorkspaceBudget",
        model: "ModelConfig",
    ):
        self.store = store
        self.workspace = workspace
        self.policy = policy
        self.model = model
        self.active: Reservation | None = None

    def cost(self, input_tokens: int, output_tokens: int) -> int:
        return estimate_cost(input_tokens, self.model.input_micros_per_million) + estimate_cost(
            output_tokens,
            self.model.output_micros_per_million,
        )

    def reserve(self, wire_bytes: int, max_output: int) -> None:
        day = current_day()
        tokens = wire_bytes + max_output
        cost = self.cost(wire_bytes, max_output)
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT tokens, spend_micros FROM budget_days WHERE workspace = ? AND day = ?",
                (self.workspace, day),
            ).fetchone()
            used_tokens, used_cost = tuple(row) if row is not None else (0, 0)
            if (
                self.policy.daily_tokens is not None
                and used_tokens + tokens > self.policy.daily_tokens
            ):
                raise BudgetExceeded("workspace daily token budget cannot admit this request")
            if (
                self.policy.daily_spend_micros is not None
                and used_cost + cost > self.policy.daily_spend_micros
            ):
                raise BudgetExceeded("workspace daily estimated spend cannot admit this request")
            conn.execute(
                """
                INSERT INTO budget_days(workspace, day, tokens, spend_micros) VALUES (?, ?, ?, ?)
                ON CONFLICT(workspace, day) DO UPDATE SET
                    tokens = budget_days.tokens + excluded.tokens,
                    spend_micros = budget_days.spend_micros + excluded.spend_micros
                """,
                (self.workspace, day, tokens, cost),
            )
            conn.commit()
        self.active = Reservation(day, wire_bytes, max_output)

    def settle(self, counts: tuple[int | None, int | None]) -> None:
        reservation = self.active
        self.active = None
        if reservation is None:
            return
        input_tokens, output_tokens = counts
        if input_tokens is None and output_tokens is None:
            return
        actual_input = reservation.input_tokens if input_tokens is None else input_tokens
        actual_output = reservation.output_tokens if output_tokens is None else output_tokens
        token_delta = (
            actual_input + actual_output - reservation.input_tokens - reservation.output_tokens
        )
        cost_delta = self.cost(actual_input, actual_output) - self.cost(
            reservation.input_tokens,
            reservation.output_tokens,
        )
        with self.store.connect() as conn:
            conn.execute(
                """UPDATE budget_days SET tokens = tokens + ?, spend_micros = spend_micros + ?
                   WHERE workspace = ? AND day = ?""",
                (token_delta, cost_delta, self.workspace, reservation.day),
            )


def budget_status(store: "Store", workspace: str, policy: "WorkspaceBudget") -> BudgetStatus:
    day = current_day()
    with store.connect() as conn:
        row = conn.execute(
            "SELECT tokens, spend_micros FROM budget_days WHERE workspace = ? AND day = ?",
            (workspace, day),
        ).fetchone()
    tokens, cost = tuple(row) if row is not None else (0, 0)
    return BudgetStatus(
        workspace=workspace,
        day_utc=day,
        accounted_tokens=tokens,
        estimated_spend_micros=cost,
        **policy.model_dump(),
    )
