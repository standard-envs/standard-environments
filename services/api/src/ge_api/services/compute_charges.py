"""The rows accounts are charged by, which the usage rebuild writes beside its views."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from operator import itemgetter
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ComputeCharge, ComputeChargeTotal, ComputeSpendAlert
from ge_api.services.compute_usage import (
    PLATFORM_ORGANIZATION,
    AttemptView,
    organization_of,
)
from ge_core.metering.charges import launch_is_charged

Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class SpendAlert:
    """The warning data for a newly claimed threshold crossing."""

    month: str
    organization_id: str
    charged_cents: int
    threshold_cents: int


def _state(attempts: Sequence[AttemptView]) -> str:
    """Whether a run still runs, else whether its account pays for any of it."""
    if any(view.close is None for view in attempts):
        return "running"
    if any(view.charge_cents is not None for view in attempts):
        return "charged"
    return "not_charged"


def charge_rows(
    month: str, views: Sequence[AttemptView]
) -> tuple[list[Row], list[Row]]:
    """*month*'s total rows and run rows, from the attempts an account launched."""
    by_run: dict[tuple[str, ...], list[AttemptView]] = {}
    for view in views:
        attempt = view.attempt
        if attempt.user_id and launch_is_charged(attempt.started_at):
            owner = (organization_of(view), attempt.user_id, attempt.feature)
            run = (*owner, attempt.subject_kind, attempt.subject_id)
            by_run.setdefault(run, []).append(view)
    totals: dict[tuple[str, ...], Row] = {}
    runs: list[Row] = []
    for (organization_id, user_id, feature, kind, subject), attempts in by_run.items():
        group = {
            "month": month,
            "organization_id": organization_id,
            "user_id": user_id,
            "feature": feature,
        }
        cents = sum(view.charge_cents or 0 for view in attempts)
        state = _state(attempts)
        runs.append(
            {
                **group,
                "subject_kind": kind,
                "subject_id": subject,
                "launched_at": min(view.attempt.started_at for view in attempts),
                "charge_cents": cents,
                "state": state,
            }
        )
        total = totals.setdefault(
            (organization_id, user_id, feature),
            {**group, "charge_cents": 0, "runs": 0, "running": 0},
        )
        total["charge_cents"] += cents
        total["runs"] += 1
        total["running"] += state == "running"
    return list(totals.values()), runs


async def _sync(
    session: AsyncSession,
    model: type[ComputeChargeTotal] | type[ComputeCharge],
    month: str,
    rows: Sequence[Row],
) -> None:
    """Write *rows* as the month's only rows, leaving each unchanged one alone: Zero
    resends whatever is written."""
    table = model.__table__
    assert isinstance(table, sa.Table)
    keys = [column.name for column in table.primary_key]
    key = itemgetter(*keys)
    read = await session.execute(sa.select(table).where(table.c.month == month))
    stored = {key(row): dict(row) for row in read.mappings()}
    changed = [row for row in rows if stored.pop(key(row), None) != row]
    if changed:
        stmt = insert(table)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=keys,
                set_={
                    column.name: stmt.excluded[column.name]
                    for column in table.columns
                    if not column.primary_key
                },
            ),
            changed,
        )
    if stored:
        await session.execute(
            sa.delete(table).where(
                *(table.c[name] == sa.bindparam(f"old_{name}") for name in keys)
            ),
            [{f"old_{name}": row[name] for name in keys} for row in stored.values()],
        )


async def _claim_spend_alerts(
    session: AsyncSession,
    month: str,
    totals: Sequence[Row],
    threshold_cents: int,
    excluded_organizations: Collection[str],
) -> list[SpendAlert]:
    """Claim the first alert per organization, billing month and threshold."""
    by_organization: dict[str, int] = defaultdict(int)
    for row in totals:
        organization_id = row["organization_id"]
        if (
            organization_id != PLATFORM_ORGANIZATION
            and organization_id not in excluded_organizations
        ):
            by_organization[organization_id] += row["charge_cents"]
    candidates = [
        {
            "month": month,
            "organization_id": organization_id,
            "threshold_cents": threshold_cents,
            "charged_cents": charged_cents,
        }
        for organization_id, charged_cents in by_organization.items()
        if charged_cents > threshold_cents
    ]
    if not candidates:
        return []
    table = ComputeSpendAlert
    inserted = await session.execute(
        insert(table)
        .on_conflict_do_nothing()
        .returning(table.organization_id, table.charged_cents),
        candidates,
    )
    return [
        SpendAlert(month, organization_id, charged_cents, threshold_cents)
        for organization_id, charged_cents in inserted.all()
    ]


async def sync_charges(
    session: AsyncSession,
    month: str,
    views: Sequence[AttemptView],
    *,
    spend_alert_threshold_cents: int | None = None,
    excluded_organizations: Collection[str] = (),
) -> list[SpendAlert]:
    """Bring *month*'s charge rows up to date and return newly claimed spend alerts."""
    totals, runs = charge_rows(month, views)
    await _sync(session, ComputeChargeTotal, month, totals)
    await _sync(session, ComputeCharge, month, runs)
    if spend_alert_threshold_cents is None:
        return []
    return await _claim_spend_alerts(
        session, month, totals, spend_alert_threshold_cents, excluded_organizations
    )


def _owned_by(
    table: type[ComputeChargeTotal] | type[ComputeCharge],
    user_id: str | None,
    organization_id: UUID | None,
) -> sa.ColumnElement[bool]:
    """The organization's rows when one is given, else the account's."""
    if organization_id is not None:
        return table.organization_id == str(organization_id)
    return table.user_id == user_id


async def charge_totals(
    session: AsyncSession,
    *,
    user_id: str | None = None,
    organization_id: UUID | None = None,
) -> list[ComputeChargeTotal]:
    """An account's totals, or an organization's, newest month first."""
    table = ComputeChargeTotal
    return list(
        await session.scalars(
            sa.select(table)
            .where(_owned_by(table, user_id, organization_id))
            .order_by(
                table.month.desc(), table.organization_id, table.user_id, table.feature
            )
        )
    )


async def charge_runs(
    session: AsyncSession,
    month: str,
    *,
    user_id: str | None,
    organization_id: UUID | None,
    person: str | None,
    feature: str | None,
    page: int,
    page_size: int,
) -> tuple[list[ComputeCharge], int]:
    """One page of an account's or an organization's runs in *month*, newest first, and
    how many there are."""
    table = ComputeCharge
    wanted = [table.month == month, _owned_by(table, user_id, organization_id)]
    if person is not None:
        wanted.append(table.user_id == person)
    if feature is not None:
        wanted.append(table.feature == feature)
    total = (
        await session.scalar(
            sa.select(sa.func.count()).select_from(table).where(*wanted)
        )
        or 0
    )
    offset = (page - 1) * page_size
    if offset >= total:
        return [], total
    rows = await session.scalars(
        sa.select(table)
        .where(*wanted)
        .order_by(
            table.launched_at.desc(),
            table.subject_id,
            table.organization_id,
            table.user_id,
            table.feature,
            table.subject_kind,
        )
        .limit(page_size)
        .offset(offset)
    )
    return list(rows), total
