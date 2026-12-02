"""A void trial is not a zero, and the database agrees with `ge_core` about it.

SPEC 5.3a and 8.4b, ruling R9. The nop/oracle pair is an *authoring* instrument,
not a grade: nop above zero means the task measures nothing, oracle below one
means nobody can solve it, and an exception means the trial produced no reward
file at all -- so it is void, not failed. Three meanings, one of which the schema
could not express until this ticket.

Two things are being defended here, and they are different.

The first is the vocabulary: `gate_outcome` maps a stored row to one name, so
the API, the CLI, and the web client cannot each invent their own reading of the
same row. Those tests are pure and need no database.

The second is agreement. `passed` is a generated column *and* a computed field
on `ge_core.models.task.ValidityGateResult`, and `alembic check` cannot see a
divergence between them -- it warns "Computed default on
validity_gate_results.passed cannot be modified" and passes. So the parity test
below writes real rows through Postgres, reads the generated column back, and
compares it to what `ge_core` says about the same row. That test is the only
thing standing between the two definitions and a silent drift.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import Task, ValidityGateResult
from ge_core.models.task import (
    GATE_OUTCOME_PRECEDENCE,
    GateError,
    GateOutcome,
    gate_outcome,
)
from ge_core.models.task import ValidityGateResult as GateModel

CHECKED = datetime(2026, 8, 17, 22, 0, tzinfo=UTC)


@pytest.fixture
async def task(session, users) -> Task:
    task = Task(
        org="acme",
        name="gate-subject",
        version=1,
        digest="sha256:" + "e" * 64,
        contributor_id="dev-contributor",
        title="Gate subject",
        domain="office",
    )
    session.add(task)
    await session.flush()
    return task


async def _write(session, task: Task, **columns) -> ValidityGateResult:
    """Insert a gate row and read it back with its generated column filled in."""
    gate = ValidityGateResult(task_id=task.task_id, digest=task.digest, **columns)
    session.add(gate)
    await session.flush()
    await session.refresh(gate)
    return gate


# --------------------------------------------------------------------------
# the three acceptance criteria
# --------------------------------------------------------------------------








# --------------------------------------------------------------------------
# the read model
# --------------------------------------------------------------------------


def _row(**overrides) -> dict:
    row = {
        "checked_at": CHECKED,
        "nop_reward": 0.0,
        "oracle_reward": 1.0,
        "nop_exceptions": 0,
        "oracle_exceptions": 0,
        "gate_error": None,
        "canary_present": True,
        "schema_valid": True,
        "quality_check_passed": True,
    }
    return row | overrides


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, GateOutcome.PASSING),
        (
            {
                "checked_at": None,
                "nop_reward": None,
                "oracle_reward": None,
                "nop_exceptions": None,
                "oracle_exceptions": None,
                "canary_present": False,
                "schema_valid": False,
                "quality_check_passed": False,
            },
            GateOutcome.NOT_RUN,
        ),
        ({"nop_reward": 0.5}, GateOutcome.NOP_POSITIVE),
        ({"oracle_reward": 0.3}, GateOutcome.ORACLE_BELOW_ONE),
        ({"quality_check_passed": False}, GateOutcome.CHECKS_FAILED),
        # canary is provenance, not a check (principal ruling, 2026-08-27):
        # its absence no longer moves the outcome.
        ({"canary_present": False}, GateOutcome.PASSING),
        ({"nop_exceptions": 1, "nop_reward": None}, GateOutcome.VOID),
        ({"oracle_exceptions": 2, "oracle_reward": None}, GateOutcome.VOID),
        (
            {
                "gate_error": GateError.IMAGE_UNRESOLVABLE,
                "nop_reward": None,
                "oracle_reward": None,
            },
            GateOutcome.VOID,
        ),
    ],
)
def test_outcome_names_every_shape_of_row(overrides, expected) -> None:
    assert gate_outcome(**_row(**overrides)) is expected


def test_void_outranks_every_other_reading() -> None:
    """A void trial's reward numbers are stale, so they must not be the headline.

    The row below would be `nop_positive` on its rewards alone and `not_run` on
    its timestamp alone. It is neither: the exception says no reward file was
    written, so whatever is sitting in `nop_reward` is left over from an earlier
    attempt or a partial write, and reporting it would be reporting a number the
    trial never produced.
    """
    void_over_rewards = gate_outcome(
        **_row(nop_reward=0.5, oracle_reward=0.2, nop_exceptions=1)
    )
    void_over_not_run = gate_outcome(
        **_row(
            checked_at=None, nop_reward=None, oracle_reward=None, oracle_exceptions=3
        )
    )

    assert void_over_rewards is GateOutcome.VOID
    assert void_over_not_run is GateOutcome.VOID
    assert GATE_OUTCOME_PRECEDENCE[0] is GateOutcome.VOID


def test_precedence_covers_every_outcome_exactly_once() -> None:
    """The documented ordering is the whole vocabulary, not a subset of it.

    An outcome missing from `GATE_OUTCOME_PRECEDENCE` is an outcome whose
    ranking was never decided, which is how two callers end up ranking it
    differently.
    """
    assert set(GATE_OUTCOME_PRECEDENCE) == set(GateOutcome)
    assert len(GATE_OUTCOME_PRECEDENCE) == len(GateOutcome)


def test_passing_means_exactly_what_passed_means() -> None:
    """`passing` mirrors the generated column rather than a friendlier bar.

    A read model that calls a row passing when the database calls it failed is
    the precise divergence this ticket exists to prevent -- so every one of the
    three boolean conjuncts must sink both readings together, and none of them
    may be quietly downgraded to a warning.

    `quality_check_passed` used to be false on every task row because nothing
    could write it (010 did not run `harbor check`), which made `passing`
    unreachable. Ticket 135 wired the check rung; the reachability of the
    stored row is asserted below, and the pipeline that gets it there is in
    `services/api/tests/test_task_check_rung.py`.
    """
    # canary_present deliberately absent from this loop: it is provenance,
    # not a check, and no longer participates in `passed` (ruling 2026-08-27).
    for outcome_field in ("schema_valid", "quality_check_passed"):
        model = GateModel(
            task_id=uuid4(),
            digest="sha256:" + "f" * 64,
            **_row(**{outcome_field: False}),
        )
        assert model.passed is False
        assert model.outcome is not GateOutcome.PASSING
    canary_free = GateModel(
        task_id=uuid4(),
        digest="sha256:" + "f" * 64,
        **_row(canary_present=False),
    )
    assert canary_free.passed is True




# --------------------------------------------------------------------------
# the database and `ge_core` agree
# --------------------------------------------------------------------------


PARITY_ROWS = [
    _row(),
    _row(
        nop_reward=None,
        oracle_reward=None,
        nop_exceptions=None,
        oracle_exceptions=None,
        checked_at=None,
        canary_present=False,
        schema_valid=False,
        quality_check_passed=False,
    ),
    _row(nop_exceptions=1),
    _row(oracle_exceptions=1),
    _row(nop_exceptions=None, oracle_exceptions=None),
    _row(gate_error=GateError.REWARD_FILE_MISSING),
    _row(gate_error=GateError.HARNESS_ERROR, gate_error_detail="unclassified"),
    _row(nop_reward=0.5),
    _row(oracle_reward=0.99),
    _row(quality_check_passed=False),
    _row(canary_present=False),
    _row(schema_valid=False),
    _row(nop_reward=None),
]








# --------------------------------------------------------------------------
# the column constraints
# --------------------------------------------------------------------------






