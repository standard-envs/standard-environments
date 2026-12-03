"""Stored month views built from the same facts as the owner's billing reads."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from typing import Any

from ge_api.db.tables import ComputeMonthClose
from ge_api.schemas import ComputeMonthCloseRead, ComputeMonthLinesRead
from ge_api.services.compute_usage import (
    AttemptView,
    MonthLines,
    Totals,
    accuracy,
    cloud_run_days,
    totals_by,
)
from ge_core.metering.payer import Payer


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


def month_document(
    lines: MonthLines,
    pools: dict[date, int],
    views: Sequence[AttemptView],
    close: ComputeMonthClose | None,
) -> dict[str, Any]:
    """All month aggregates before applying today's markup."""
    totals, paid = Totals(), Totals()
    for view in views:
        totals.add(view)
        if view.attempt.user_id and (
            view.close is None or view.close.payer is Payer.USER
        ):
            paid.add(view)
    grouped = totals_by(views, lambda view: view.attempt.user_id or "platform")
    users = [
        {"user_id": user_id, **asdict(total)} for user_id, total in grouped.items()
    ]
    users.sort(key=lambda row: (-row["estimate_cents"], row["user_id"]))
    line_document = ComputeMonthLinesRead.model_validate(lines).model_dump(mode="json")
    line_document["always_on_by_service"] = [
        [service, cents] for service, cents in lines.always_on_by_service.items()
    ]
    return {
        "lines": line_document,
        "totals": asdict(totals),
        "user_paid": asdict(paid),
        "users": users,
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
    }
