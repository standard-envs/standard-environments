"""Stored month and per-attempt views built from the owner's billing facts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from ge_api.db.tables import ComputeMonthClose, ComputeUsageAttempt, ComputeUsageClose
from ge_api.schemas import ComputeMonthCloseRead, ComputeMonthLinesRead
from ge_api.services.compute_usage import (
    AttemptView,
    MonthLines,
    Number,
    OrganizationFacts,
    Totals,
    TransferMonthSummary,
    accuracy,
    cloud_run_days,
    organization_of,
    totals_by,
    user_of,
    user_paid,
)


def _iso_utc(value: datetime) -> str:
    """Format *value* in UTC with a trailing Z, matching Pydantic JSON serialization."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _started_at_key(value: datetime) -> str:
    """Fixed-width UTC timestamp string preserving microsecond lexicographical order."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _stored_number(number: Number) -> dict[str, Any]:
    """One attempt number before markup: raw cents and its state."""
    return {"cents": number.cents, "state": number.state.value}


def month_index(rows: Sequence[tuple[str, bool, date | None]]) -> list[dict[str, Any]]:
    """The ordered month metadata without the month's billing document."""
    return [
        {
            "month": month,
            "closed": closed,
            "latest_usage_date": latest.isoformat() if latest is not None else None,
        }
        for month, closed, latest in rows
    ]


def _people(views: Sequence[AttemptView]) -> dict[str, Any]:
    """The people in *views* and each one's features, largest estimate first."""
    by_user: dict[str, list[AttemptView]] = defaultdict(list)
    for view in views:
        by_user[user_of(view)].append(view)
    grouped = totals_by(views, user_of)
    users = [
        {"user_id": user_id, **asdict(total)} for user_id, total in grouped.items()
    ]
    users.sort(key=lambda row: (-row["estimate_cents"], row["user_id"]))
    user_features: dict[str, list[dict[str, Any]]] = {}
    for user_id, user_views in sorted(by_user.items()):
        feature_totals = totals_by(user_views, lambda view: view.attempt.feature)
        feature_rows = [
            {"feature": feature, **asdict(total)}
            for feature, total in feature_totals.items()
        ]
        feature_rows.sort(key=lambda row: (-row["estimate_cents"], row["feature"]))
        user_features[user_id] = feature_rows
    return {"users": users, "user_features": user_features}


def _organizations(
    views: Sequence[AttemptView], named: Mapping[str, OrganizationFacts]
) -> list[dict[str, Any]]:
    """Each organization's totals and people, largest estimate first."""
    by_organization: dict[str, list[AttemptView]] = defaultdict(list)
    for view in views:
        by_organization[organization_of(view)].append(view)
    rows = [
        {
            "organization_id": organization_id,
            **asdict(named.get(organization_id, OrganizationFacts())),
            **asdict(total),
            **_people(by_organization[organization_id]),
        }
        for organization_id, total in totals_by(views, organization_of).items()
    ]
    rows.sort(key=lambda row: (-row["estimate_cents"], row["organization_id"]))
    return rows


def month_document(
    lines: MonthLines,
    pools: dict[date, int],
    views: Sequence[AttemptView],
    close: ComputeMonthClose | None,
    named: Mapping[str, OrganizationFacts] | None = None,
    transfer: TransferMonthSummary | None = None,
) -> dict[str, Any]:
    """Month aggregates, people, organizations and owner transfer reconciliation."""
    totals, paid = Totals(), Totals()
    for view in views:
        totals.add(view)
        if user_paid(view):
            paid.add(view)
    line_document = ComputeMonthLinesRead.model_validate(lines).model_dump(mode="json")
    line_document["always_on_by_service"] = [
        [service, cents] for service, cents in lines.always_on_by_service.items()
    ]
    return {
        "lines": line_document,
        "totals": asdict(totals),
        "user_paid": asdict(paid),
        **_people(views),
        "organizations": _organizations(views, named or {}),
        "accuracy": [asdict(row) for row in accuracy(views)],
        "days": [
            {**asdict(row), "day": row.day.isoformat()}
            for row in cloud_run_days(pools, views)
        ],
        "close": (
            ComputeMonthCloseRead.model_validate(close).model_dump(mode="json")
            if close is not None
            else None
        ),
        "transfer": asdict(
            transfer if transfer is not None else TransferMonthSummary()
        ),
    }


def attempt_document(
    view: AttemptView,
    attempt: ComputeUsageAttempt,
    close: ComputeUsageClose | None,
) -> dict[str, Any]:
    """One attempt's drill-down document before applying today's markup."""
    # Keep close only when the view had it, matching `_attempt` in the router.
    close = close if view.close is not None else None
    flags = {*attempt.approximations, *(close.approximations if close else ())}
    return {
        "attempt_id": str(attempt.attempt_id),
        "attempt_key": attempt.attempt_key,
        "feature": attempt.feature,
        "lane": attempt.lane,
        "phase": attempt.phase,
        "machine_type": (close.machine_type if close else None) or attempt.machine_type,
        "source": attempt.source.value,
        "started_at": _iso_utc(attempt.started_at),
        "running_at": (
            _iso_utc(close.running_at) if close and close.running_at else None
        ),
        "ended_at": _iso_utc(close.ended_at) if close else None,
        "outcome": view.outcome,
        "reason": close.reason if close else None,
        "payer": close.payer.value if close else None,
        "payer_rule_version": close.payer_rule_version if close else None,
        "approximations": sorted(flags),
        "estimate": _stored_number(view.estimate),
        "billed": _stored_number(view.billed),
        "allocated": _stored_number(view.allocated),
        "charge_cents": view.charge_cents,
        "parts": [
            {
                "part": part,
                "billed_cents": cents.billed,
                "allocated_cents": cents.allocated,
            }
            for part, cents in sorted(view.parts.items())
        ],
    }


def attempt_fingerprint(
    view: AttemptView, *, version: int, owner_key: str
) -> tuple[Any, ...]:
    """Mutable fields of one attempt view (attempts and closes are append-only)."""
    return (
        user_of(view),
        organization_of(view),
        view.attempt.feature,
        _started_at_key(view.attempt.started_at),
        view.outcome,
        view.close is not None,
        version,
        owner_key,
        [
            _stored_number(view.estimate),
            _stored_number(view.billed),
            _stored_number(view.allocated),
            [
                {
                    "part": part,
                    "billed_cents": cents.billed,
                    "allocated_cents": cents.allocated,
                }
                for part, cents in sorted(view.parts.items())
            ],
        ],
    )


def attempt_view_rows(
    month: str,
    views: Sequence[AttemptView],
    rows: Mapping[UUID, tuple[ComputeUsageAttempt, ComputeUsageClose | None]],
    *,
    version: int,
    owner_key: str,
) -> list[dict[str, Any]]:
    """Build one stored row per attempt with sort columns and raw JSON document."""
    result: list[dict[str, Any]] = []
    for view in views:
        pair = rows.get(view.attempt.attempt_id)
        if pair is None:
            continue
        attempt, close = pair
        result.append(
            {
                "attempt_id": attempt.attempt_id,
                "month": month,
                "user_id": user_of(view),
                "organization_id": organization_of(view),
                "feature": attempt.feature,
                "started_at_key": _started_at_key(attempt.started_at),
                "attempt_key": attempt.attempt_key,
                "has_estimate": view.estimate.cents is not None,
                "estimate_cents": view.estimate.cents or 0,
                "has_billed": view.billed.cents is not None,
                "billed_cents": view.billed.cents or 0,
                "outcome": view.outcome,
                "document": attempt_document(view, attempt, close),
                "version": version,
                "owner_key": owner_key,
            }
        )
    return result
