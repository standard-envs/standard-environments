"""Exact cleanup versions shared by the existing paged readers."""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    GatewayLoginModel,
    JobGatewayRoute,
    JobLogRedactionContext,
    JobSubmission,
    PluginRunGatewayRoute,
)
from ge_core.ports.gateway_cleanup import CleanupKind, CleanupRequest, CleanupVersion

type CleanupRow = (
    JobGatewayRoute | PluginRunGatewayRoute | GatewayLoginModel | JobLogRedactionContext
)


@dataclass(frozen=True)
class _CleanupFamily:
    """The persisted fields that identify one family's current cleanup target."""

    kind: CleanupKind
    row_id: str
    cleared_at: str
    gateway_id: str | None = None
    token_id: str | None = None
    generation_at: str | None = None


_FAMILIES: dict[type[CleanupRow], _CleanupFamily] = {
    # Review finding shown invalid (STA-101): `judge_token_id` needs no fingerprint.
    # Only a finished job's route is released, and a finished job mints no key, so
    # both of its tokens are fixed while the row can be a cleanup target.
    JobGatewayRoute: _CleanupFamily(
        "job", "job_id", "released_at", "gateway_id", "token_id"
    ),
    PluginRunGatewayRoute: _CleanupFamily(
        "route", "route_id", "released_at", "gateway_id", "token_id", "minted_at"
    ),
    GatewayLoginModel: _CleanupFamily(
        "login", "deployment_alias", "removed_at", "gateway_id", None, "registered_at"
    ),
    JobLogRedactionContext: _CleanupFamily("context", "context_id", "purged_at"),
}


def cleanup_version(row: CleanupRow) -> CleanupVersion:
    """Name a recorded target without exposing its token, credentials or secret refs."""
    family = _FAMILIES[type(row)]
    token = getattr(row, family.token_id) if family.token_id is not None else None
    return CleanupVersion(
        kind=family.kind,
        row_id=str(getattr(row, family.row_id)),
        gateway_id=(
            getattr(row, family.gateway_id) if family.gateway_id is not None else None
        ),
        token_fingerprint=(
            hashlib.sha256(token.encode()).hexdigest() if token is not None else None
        ),
        generation_at=(
            getattr(row, family.generation_at)
            if family.generation_at is not None
            else None
        ),
    )


def _version_columns(model: type[CleanupRow]) -> dict[str, sa.ColumnElement[Any]]:
    """Express the same target identity in SQL before page limits and row locks."""
    family = _FAMILIES[model]
    return {
        "row_id": getattr(model, family.row_id),
        "gateway_id": (
            getattr(model, family.gateway_id)
            if family.gateway_id is not None
            else sa.literal(None, sa.Text)
        ),
        "token_fingerprint": (
            sa.func.encode(
                sa.func.sha256(
                    sa.func.convert_to(getattr(model, family.token_id), "UTF8")
                ),
                "hex",
            )
            if family.token_id is not None
            else sa.literal(None, sa.Text)
        ),
        "generation_at": (
            getattr(model, family.generation_at)
            if family.generation_at is not None
            else sa.literal(None, sa.DateTime(timezone=True))
        ),
    }


def cleanup_matches(
    model: type[CleanupRow], versions: Collection[CleanupVersion]
) -> sa.ColumnElement[bool]:
    """Match exact versions through one JSONB bind, with null-safe generation fields."""
    wanted = [version for version in versions if version.kind == _FAMILIES[model].kind]
    if not wanted:
        return sa.false()
    columns = _version_columns(model)
    records = (
        sa.func.jsonb_to_recordset(
            sa.literal(
                [
                    {
                        "row_id": version.row_id,
                        "gateway_id": version.gateway_id,
                        "token_fingerprint": version.token_fingerprint,
                        "generation_at": (
                            version.generation_at.isoformat()
                            if version.generation_at is not None
                            else None
                        ),
                    }
                    for version in wanted
                ],
                JSONB,
            )
        )
        .table_valued(
            sa.column("row_id", columns["row_id"].type),
            sa.column("gateway_id", sa.Text),
            sa.column("token_fingerprint", sa.Text),
            sa.column("generation_at", sa.DateTime(timezone=True)),
        )
        .render_derived(with_types=True)
    )
    return (
        sa.select(sa.literal(1))
        .select_from(records)
        .where(
            columns["row_id"] == records.c.row_id,
            *(
                column.is_not_distinct_from(records.c[name])
                for name, column in columns.items()
                if name != "row_id"
            ),
        )
        .correlate(model)
        .exists()
    )


def cleanup_selected(
    model: type[CleanupRow],
    request: CleanupRequest,
    attempted: Collection[CleanupVersion] = (),
    *,
    unblocked: sa.ColumnElement[bool] | None = None,
) -> sa.ColumnElement[bool]:
    """Select due and allowed new targets, excluding this pass's attempts."""
    # Review: deadlines belong to one deployment's workflow. Shared readers keep
    # their existing eligibility across deployments on the same database.
    allowed = cleanup_matches(model, request.due)
    allow_new = sa.true() if request.include_new else unblocked
    if allow_new is not None:
        allowed = sa.or_(
            allowed, sa.and_(allow_new, ~cleanup_matches(model, request.held))
        )
    return sa.and_(allowed, ~cleanup_matches(model, attempted))


async def retained_cleanup_versions(
    session: AsyncSession,
    versions: Collection[CleanupVersion],
    *,
    deployment: str,
    gateway_id: str | None,
) -> list[CleanupVersion]:
    """Keep known targets still present and uncleared, including rows held by locks."""
    retained: list[CleanupVersion] = []
    for model, family in _FAMILIES.items():
        wanted = [version for version in versions if version.kind == family.kind]
        if not wanted:
            continue
        statement = sa.select(model).where(
            getattr(model, family.cleared_at).is_(None),
            cleanup_matches(model, wanted),
        )
        if model is JobGatewayRoute:
            statement = statement.join(JobSubmission).where(
                JobSubmission.deployment == deployment
            )
        elif model is GatewayLoginModel and gateway_id is not None:
            statement = statement.where(GatewayLoginModel.gateway_id == gateway_id)
        rows = await session.scalars(statement)
        retained.extend(cleanup_version(cast(CleanupRow, row)) for row in rows)
    return retained
