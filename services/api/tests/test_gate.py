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


async def test_void_trial_is_not_a_zero(session, task) -> None:
    """An exception with no reward is `void`, and it does not pass.

    The row the spike produces when a verifier breaks: Harbor raises
    `RewardFileNotFoundError`, no reward file is written, and `nop_reward` stays
    NULL. Rendering that as "nop scored 0" would be the exact confusion R9
    forbids -- 0.0 is a measurement, this is the absence of one.
    """
    gate = await _write(session, task, nop_reward=None, nop_exceptions=1)

    assert gate.outcome is GateOutcome.VOID
    assert gate.passed is False


async def test_exceptions_block_pass(session, task) -> None:
    """Zero exceptions is a conjunct of `passed`, enforced by Postgres.

    The row below is deliberately one the runner cannot produce: a trial that
    threw wrote no reward file, so `oracle_reward = 1.0` beside
    `oracle_exceptions = 1` is not a legal state. It is written anyway as
    defence in depth -- the point is that the *database* refuses to call it
    passed, so no future writer can construct a row that claims a gate it did
    not clear. `passed` is read back from Postgres, never recomputed in Python.
    """
    gate = await _write(
        session,
        task,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=1,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        checked_at=CHECKED,
    )

    stored = await session.scalar(
        sa.select(ValidityGateResult.passed).where(
            ValidityGateResult.task_id == task.task_id
        )
    )
    assert stored is False
    assert gate.outcome is GateOutcome.VOID


async def test_never_run_is_distinguishable_from_failed(session, task) -> None:
    """`checked_at IS NULL` is `not_run`, which is not the same as failing.

    This is the row every one of the 294 imported tasks is in today, and it is
    the one the review queue must not confuse with a task that ran and lost.
    """
    gate = await _write(session, task, checked_at=None)

    assert gate.outcome is GateOutcome.NOT_RUN
    assert gate.passed is False
    assert gate.nop_exceptions is None
    assert gate.oracle_exceptions is None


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


async def test_a_stored_task_row_can_reach_passing(session, task) -> None:
    """All five checks hold, so Postgres itself calls the row passed.

    The counterpart to the `not_run` row above, and the one that could not be
    written before ticket 135: `quality_check_passed` had no writer for a task,
    so `passed` was false on a perfect ladder and `PASSING` was a name nothing
    could ever be given. `passed` is read back from the generated column rather
    than recomputed, because the point is what the *database* says.
    """
    gate = await _write(
        session,
        task,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        checked_at=CHECKED,
    )

    stored = await session.scalar(
        sa.select(ValidityGateResult.passed).where(
            ValidityGateResult.task_id == task.task_id
        )
    )
    assert stored is True
    assert gate.passed is True
    assert gate.outcome is GateOutcome.PASSING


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


@pytest.mark.parametrize("columns", PARITY_ROWS, ids=range(len(PARITY_ROWS)))
async def test_generated_passed_matches_ge_core(session, users, columns) -> None:
    """Postgres and `ge_core` return the same `passed` for the same row.

    `alembic check` explicitly cannot police this -- it emits "Computed default
    on validity_gate_results.passed cannot be modified" and reports no drift --
    so the generated expression and `gate_passed` could diverge in a way nothing
    else in the suite would notice. Comparing them on real rows is the only
    honest check, and the existing docstring's reasoning ("a task the database
    calls unknown and `ge_core` calls failed is a task that gets reviewed by
    whichever one the caller happened to ask") is what it defends.
    """
    task = Task(
        org="acme",
        name=f"parity-{uuid4().hex[:8]}",
        version=1,
        digest="sha256:" + uuid4().hex * 2,
        contributor_id="dev-contributor",
        title="Parity",
        domain="office",
    )
    session.add(task)
    await session.flush()

    gate = await _write(session, task, **columns)
    in_python = GateModel(task_id=task.task_id, digest=task.digest, **columns)

    assert gate.passed == in_python.passed, (
        f"Postgres says passed={gate.passed}, ge_core says {in_python.passed}, "
        f"for {columns}"
    )
    assert gate.outcome is in_python.outcome


async def test_gate_error_labels_match_ge_core(session) -> None:
    """The native enum's labels are `GateError`'s values, with nothing extra.

    A taxonomy is only worth having if the database enforces it, and a label
    added to the StrEnum without a migration would otherwise surface as a
    runtime `invalid input value for enum` on the first void it describes.
    """
    labels = set(
        await session.scalars(
            sa.text(
                "SELECT e.enumlabel FROM pg_enum e "
                "JOIN pg_type t ON t.oid = e.enumtypid "
                "WHERE t.typname = 'gate_error'"
            )
        )
    )
    assert labels == {member.value for member in GateError}


async def test_gate_error_is_a_native_enum_not_free_text(session, task) -> None:
    """Free text was the alternative and it is not what shipped."""
    savepoint = await session.begin_nested()
    try:
        await session.execute(
            sa.text(
                "UPDATE validity_gate_results SET gate_error = 'the image broke' "
                "WHERE task_id = :t"
            ).bindparams(t=task.task_id)
        )
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        assert "invalid input value for enum" in str(exc).lower()
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("gate_error accepted free text")


# --------------------------------------------------------------------------
# the column constraints
# --------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["nop_exceptions", "oracle_exceptions"])
async def test_exception_counts_cannot_be_negative(session, task, column) -> None:
    savepoint = await session.begin_nested()
    try:
        await _write(session, task, **{column: -1})
    except (IntegrityError, DBAPIError) as exc:
        assert "non_negative" in str(exc).lower()
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError(f"{column} accepted a negative count")


async def test_gate_error_detail_requires_a_code(session, task) -> None:
    """A message with no code is free text sneaking back in.

    The whole reason `gate_error` is an enum is that voids have to be countable
    by cause. A row carrying only a detail string is a void nothing can count.
    """
    savepoint = await session.begin_nested()
    try:
        await _write(session, task, gate_error_detail="something went wrong")
    except (IntegrityError, DBAPIError) as exc:
        assert "gate_error_detail_requires_code" in str(exc).lower()
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("gate_error_detail was accepted without a code")


async def test_ingest_leaves_the_exception_columns_unstated(session, task) -> None:
    """The ingest path records NULL, not 0, and the row reads as `not_run`.

    `_write_gate` knows neither count, and writing 0 would have the row claim
    two trials ran and threw nothing when no trial ran at all -- the same lie
    the existing docstring refuses to tell about `nop_reward`, one column over.
    """
    from ge_api.services.bundles import BundleMetadata, _write_gate

    gate = await _write_gate(
        session,
        task,
        BundleMetadata(
            org=task.org,
            name=task.name,
            title="Gate subject",
            canary_present=True,
            schema_valid=True,
        ),
    )
    await session.refresh(gate)

    assert gate.nop_exceptions is None
    assert gate.oracle_exceptions is None
    assert gate.gate_error is None
    assert gate.outcome is GateOutcome.NOT_RUN
