"""What an account is charged for one attempt."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from ge_core.metering.charges import charge_cents, running_charge_cents
from ge_core.metering.payer import Payer

#: 2026-12-08 10:00 in Los Angeles, the bill's day.
LAUNCHED = datetime(2026, 12, 8, 18, tzinfo=UTC)
#: The first moment of 2026-12-08 in Los Angeles.
FIRST = datetime(2026, 12, 8, 8, tzinfo=UTC)


def _charge(**changed: Any) -> int | None:
    """The charge for 200 seconds at 100 micro-dollars a second, with *changed*."""
    launched = changed.get("started_at", LAUNCHED)
    attempt = {
        "lane": "cloudrun",
        "charge_micros_per_second": Decimal(100),
        "payer": Payer.USER,
        "started_at": launched,
        "running_at": launched,
        "ended_at": launched + timedelta(seconds=200),
    }
    return charge_cents(**{**attempt, **changed})


def test_a_charge_is_rounded_once_from_its_own_rate() -> None:
    """A 2-cent charge, which no whole-cent cost marked up by 1.25 rounds to."""
    marked_up = {int(Decimal(cost) * 5 / 4 + Decimal("0.5")) for cost in range(100)}
    assert 2 not in marked_up
    assert _charge() == 2


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"payer": Payer.PLATFORM}, id="the platform pays"),
        pytest.param({"charge_micros_per_second": None}, id="no price at launch"),
        pytest.param({"payer": None, "ended_at": None}, id="still running"),
        pytest.param(
            {"started_at": FIRST - timedelta(seconds=1)}, id="launched before charges"
        ),
    ],
)
def test_an_attempt_with_no_charge(changed: dict[str, Any]) -> None:
    """No charge is None, never zero cents."""
    assert _charge(**changed) is None


def test_the_first_charged_launch_is_on_the_bills_day() -> None:
    """Midnight in Los Angeles, where the launch price is chosen, not in UTC."""
    assert _charge(started_at=FIRST) == 2


def test_an_attempt_that_never_ran_is_charged_nothing() -> None:
    """The account pays, but no machine time passed."""
    assert _charge(running_at=None) == 0


def test_a_short_vm_attempt_is_charged_its_minute() -> None:
    """A VM bills at least 60 seconds: 1,000 micro-dollars for each is 6 cents."""
    assert (
        _charge(
            lane="gcpbatch",
            charge_micros_per_second=Decimal(1000),
            ended_at=LAUNCHED + timedelta(seconds=5),
        )
        == 6
    )


@pytest.mark.parametrize(
    ("lane", "rate", "started", "running", "now", "expected"),
    [
        pytest.param(
            "gcpbatch",
            Decimal(1000),
            LAUNCHED,
            None,
            LAUNCHED + timedelta(seconds=120),
            0,
            id="queued vm returns zero",
        ),
        pytest.param(
            "gcpbatch",
            None,
            LAUNCHED,
            LAUNCHED,
            LAUNCHED + timedelta(seconds=120),
            0,
            id="unpriced attempt returns zero",
        ),
        pytest.param(
            "gcpbatch",
            Decimal(1000),
            FIRST - timedelta(seconds=1),
            FIRST,
            FIRST + timedelta(seconds=120),
            0,
            id="before charges cutoff returns zero",
        ),
        pytest.param(
            "gcpbatch",
            Decimal(1000),
            LAUNCHED,
            LAUNCHED,
            LAUNCHED,
            6,
            id="running vm applies 60s minimum at zero elapsed",
        ),
        pytest.param(
            "gcpbatch",
            Decimal(1000),
            LAUNCHED,
            LAUNCHED,
            LAUNCHED - timedelta(seconds=2),
            6,
            id="running vm applies 60s minimum under slight clock skew",
        ),
        pytest.param(
            "gcpbatch",
            Decimal(1000),
            LAUNCHED,
            LAUNCHED,
            LAUNCHED + timedelta(seconds=5),
            6,
            id="running vm applies 60s minimum below a minute",
        ),
        pytest.param(
            "gcpbatch",
            Decimal(1000),
            LAUNCHED,
            LAUNCHED,
            LAUNCHED + timedelta(seconds=90),
            9,
            id="running vm bills exact seconds past minimum",
        ),
        pytest.param(
            "cloudrun",
            Decimal(100),
            LAUNCHED,
            LAUNCHED,
            LAUNCHED,
            0,
            id="cloud run at zero elapsed returns zero",
        ),
        pytest.param(
            "cloudrun",
            Decimal(100),
            LAUNCHED,
            LAUNCHED,
            LAUNCHED + timedelta(seconds=200),
            2,
            id="cloud run bills exact elapsed seconds",
        ),
    ],
)
def test_running_charge_cents_rules(
    lane: str,
    rate: Decimal | None,
    started: datetime,
    running: datetime | None,
    now: datetime,
    expected: int,
) -> None:
    """In-flight charges return 0 while queued or unpriced and match close
    once running."""
    assert (
        running_charge_cents(
            lane=lane,
            charge_micros_per_second=rate,
            started_at=started,
            running_at=running,
            now=now,
        )
        == expected
    )


def test_running_charge_matches_close_at_same_timestamp() -> None:
    """Closing a running VM at `now` produces the same whole cents with no jump."""
    now = LAUNCHED + timedelta(seconds=12)
    live = running_charge_cents(
        lane="gcpbatch",
        charge_micros_per_second=Decimal(1000),
        started_at=LAUNCHED,
        running_at=LAUNCHED,
        now=now,
    )
    closed = charge_cents(
        lane="gcpbatch",
        charge_micros_per_second=Decimal(1000),
        payer=Payer.USER,
        started_at=LAUNCHED,
        running_at=LAUNCHED,
        ended_at=now,
    )
    assert live == closed == 6
