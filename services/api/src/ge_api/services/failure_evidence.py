"""Failure-trial query and matcher shared by runs and run groups."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import Trial
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    EXCEPTION_MESSAGE_WHITESPACE,
    MAX_MESSAGE_CHARS,
    exception_detail,
)


def _whitespace_pattern() -> str:
    """PostgreSQL regex for one run of the whitespace `exception_message` collapses."""
    return "[" + "".join(sorted(EXCEPTION_MESSAGE_WHITESPACE, key=ord)) + "]+"


# Review note: this bound moved with the helper from runs.py; it was not added here.
# Truncating before the collapse drops text `exception_message` would keep whole.
# Review note: group summaries do not store `failure_trial_id`; `_failure_trials`
# matches on each group read, so `run_group_summaries.CALCULATION_VERSION` stays.
# Run-list rows do store it. Their version bump refills a row the old `\s` clip missed.
def _bounded_exception_message_sql(
    expr: sa.ColumnElement[str | None],
) -> sa.ColumnElement[str | None]:
    """Collapse whitespace, trim, and keep head/tail `MAX_MESSAGE_CHARS` slices in
    SQL so `exception_detail` matches without pulling raw oversized payloads."""
    normalized = sa.func.btrim(
        sa.func.regexp_replace(expr, _whitespace_pattern(), " ", "g")
    )
    return sa.case(
        (
            sa.func.char_length(normalized) > MAX_MESSAGE_CHARS,
            sa.func.left(normalized, MAX_MESSAGE_CHARS)
            + " "
            + sa.func.right(normalized, MAX_MESSAGE_CHARS),
        ),
        else_=normalized,
    )


def failure_evidence_columns() -> tuple[Any, Any, Any]:
    """SQL expressions for platform attempt text and bounded Harbor exception text."""
    return (
        Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"].astext.label(
            "attempt_failure_message"
        ),
        Trial.exception_type,
        _bounded_exception_message_sql(
            Trial.harbor_payload["exception_info"]["exception_message"].astext
        ).label("exception_message"),
    )


class FailureTrialEvidence(NamedTuple):
    """One trial's stored failure text for correlating a run's `last_error`."""

    trial_id: UUID
    attempt_message: str | None
    exception_type: str | None
    exception_message: str | None


# Review note: the caller chooses the rows, superseded trials included, as #3117 did.
# Restricting the lone-trial fallback to authoritative rows would change that PR.
def matching_failure_trial_ids(
    rows: Sequence[FailureTrialEvidence], error: str | None
) -> list[UUID]:
    """Every trial whose stored failure names *error*, in writer order."""
    if error is None:
        return []
    return [
        row.trial_id
        for row in rows
        if row.attempt_message == error
        or (
            row.exception_type is not None
            and exception_detail(
                row.exception_type, {"exception_message": row.exception_message}
            )
            == error
        )
    ]


def matching_failure_trial(
    rows: Sequence[FailureTrialEvidence], error: str | None
) -> UUID | None:
    """The trial whose stored failure names *error*, or the lone trial;
    None when several trials match or disagree."""
    if error is not None:
        ids = matching_failure_trial_ids(rows, error)
        if len(ids) == 1:
            return ids[0]
        if ids:
            return None
    return rows[0].trial_id if len(rows) == 1 else None
