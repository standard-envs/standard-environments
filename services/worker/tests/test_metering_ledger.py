"""Unit tests for the ledger entry a close posts for an enrolled organization."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputeUsageAttempt
from ge_core.metering.payer import AttemptOutcome
from ge_core.metering.usage import UsageSource
from ge_worker.metering import record_close

PG = postgresql.dialect()
ORGANIZATION = str(uuid4())
ENROLLED_AT = datetime(2026, 12, 13, tzinfo=UTC)
LAUNCH_AT = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
RUNNING_AT = LAUNCH_AT + timedelta(seconds=60)
ENDED_AT = RUNNING_AT + timedelta(seconds=600)


class _Rows:
    """Minimal stand-in for `sqlalchemy.ScalarResult`."""

    def __init__(self, items: list[Any]) -> None:
        """Hold *items*."""
        self._items = items

    def __iter__(self):  # noqa: ANN204
        """Iterate over the items."""
        return iter(self._items)

    def all(self) -> list[Any]:
        """Return the items as a list."""
        return list(self._items)


@dataclass
class _Books:
    """A mock `AsyncSession` serving one attempt and the organizations' boundaries."""

    attempt: ComputeUsageAttempt
    charges_from: dict[str, datetime | None] = field(default_factory=dict)
    closed: set[UUID] = field(default_factory=set)
    ledger: list[dict[str, Any]] = field(default_factory=list)

    async def scalar(self, stmt: Any) -> Any:
        """Serve the attempt, the close's `RETURNING` and an organization's boundary."""
        compiled = stmt.compile(dialect=PG)
        sql, bound = str(compiled), dict(compiled.params)
        if sql.startswith("INSERT INTO compute_usage_closes"):
            if bound["attempt_id"] in self.closed:
                return None
            self.closed.add(bound["attempt_id"])
            return bound["attempt_id"]
        if "FROM compute_usage_attempts" in sql:
            return self.attempt
        if "FROM organizations" in sql:
            # A primary-key read: the key column bare, the attempt's id bound as a UUID.
            assert "WHERE organizations.organization_id = " in sql, sql
            ids = [str(value) for value in bound.values() if isinstance(value, UUID)]
            return self.charges_from.get(ids[0]) if ids else None
        raise AssertionError(sql)

    async def scalars(self, stmt: Any, params: Any = None, **_: Any) -> _Rows:
        """Serve the closed-month read and the estimate insert."""
        return _Rows([uuid4() for _ in params] if isinstance(params, list) else [])

    async def execute(self, stmt: Any, params: Any = None, **_: Any) -> Any:
        """Keep each `ledger_entries` row inserted."""
        compiled = stmt.compile(dialect=PG)
        assert str(compiled).startswith("INSERT INTO ledger_entries"), str(compiled)
        self.ledger.append(dict(compiled.params))


def _attempt(**overrides: Any) -> ComputeUsageAttempt:
    """A user-paid n2-standard-4 attempt as `record_launch` writes it, 2x markup."""
    data: dict[str, Any] = {
        "attempt_id": uuid4(),
        "attempt_key": "ge-job-agent",
        "source": UsageSource.LIVE,
        "user_id": "alice",
        "organization_id": ORGANIZATION,
        "feature": "harbor_run",
        "lane": "gcpbatch",
        "subject_kind": "job",
        "subject_id": str(uuid4()),
        "machine_type": "n2-standard-4",
        "vcpus": Decimal(4),
        "memory_mib": 16384,
        "region": "us-east1",
        "provisioning_model": "STANDARD",
        "cost_micros_per_second": Decimal(560),
        "charge_micros_per_second": Decimal(1120),
        "started_at": LAUNCH_AT,
    } | overrides
    return ComputeUsageAttempt(**data)


async def _close(
    books: _Books,
    outcome: AttemptOutcome = AttemptOutcome.COMPLETED,
    running_at: datetime | None = RUNNING_AT,
) -> None:
    """Close the attempt in *books* as the live meter does."""
    closed = await record_close(
        books,  # type: ignore[arg-type]
        "ge-job-agent",
        running_at=running_at,
        ended_at=ENDED_AT,
        outcome=outcome,
    )
    assert closed


async def test_a_close_of_an_enrolled_organization_posts_one_charge() -> None:
    """600 s at 1,120 µ$/s is 67.2 cents, posted as 67 from the organization."""
    attempt = _attempt()
    books = _Books(attempt, {ORGANIZATION: ENROLLED_AT})

    await _close(books)

    assert books.ledger == [
        {
            "kind": "compute_charge",
            "amount_usd_cents": 67,
            "debit_account": f"organization:{ORGANIZATION}",
            "credit_account": "platform:compute",
            "transaction_id": attempt.attempt_id,
            "ref_type": "compute_usage_attempt",
            "ref_id": attempt.attempt_id,
        }
    ]


async def test_a_launch_at_the_boundary_is_charged_and_one_before_it_is_not() -> None:
    """The boundary is inclusive: a launch one second earlier posts nothing."""
    at, before = (
        _Books(_attempt(), {ORGANIZATION: LAUNCH_AT}),
        _Books(_attempt(), {ORGANIZATION: LAUNCH_AT + timedelta(seconds=1)}),
    )

    await _close(at)
    await _close(before)

    assert [row["amount_usd_cents"] for row in at.ledger] == [67]
    assert before.ledger == []


async def test_closing_the_same_attempt_again_posts_nothing_more() -> None:
    """Only the call that inserted the close posts its charge."""
    books = _Books(_attempt(), {ORGANIZATION: ENROLLED_AT})

    await _close(books)
    await _close(books)

    assert len(books.ledger) == 1


@pytest.mark.parametrize(
    ("charges_from", "overrides", "outcome", "running_at"),
    [
        pytest.param(None, {}, AttemptOutcome.COMPLETED, RUNNING_AT, id="not-enrolled"),
        pytest.param(
            ENROLLED_AT, {}, AttemptOutcome.PREEMPTED, RUNNING_AT, id="platform-pays"
        ),
        pytest.param(
            ENROLLED_AT,
            {"organization_id": None},
            AttemptOutcome.COMPLETED,
            RUNNING_AT,
            id="no-organization",
        ),
        pytest.param(
            ENROLLED_AT,
            {"charge_micros_per_second": None},
            AttemptOutcome.COMPLETED,
            RUNNING_AT,
            id="no-charge-rate",
        ),
        pytest.param(
            ENROLLED_AT, {}, AttemptOutcome.COMPLETED, None, id="never-ran-zero-cents"
        ),
        pytest.param(
            datetime(2026, 12, 1, tzinfo=UTC),
            {"started_at": datetime(2026, 12, 7, 18, 0, tzinfo=UTC)},
            AttemptOutcome.COMPLETED,
            RUNNING_AT,
            id="before-charges-began",
        ),
    ],
)
async def test_a_close_that_owes_nothing_posts_nothing(
    charges_from: datetime | None,
    overrides: dict[str, Any],
    outcome: AttemptOutcome,
    running_at: datetime | None,
) -> None:
    """No entry without an enrolled organization, a user payer, a rate and cents."""
    books = _Books(_attempt(**overrides), {ORGANIZATION: charges_from})

    await _close(books, outcome, running_at)

    assert books.ledger == []
