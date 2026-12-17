"""List and publish registry components (SPEC 8.4)."""

from __future__ import annotations

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.db.tables import RegistryComponent
from ge_api.deps import ApiConfig, Contributor, CurrentUser, DbSession
from ge_api.schemas import ComponentCreate, ComponentRead, Page
from ge_core.models.catalog import ComponentKind, SecurityReviewState

# ADR-0050 retires app submission and review. Components can still reference
# existing apps. The unique catalog_apps.slug already prevented a second
# submission under the same slug, even with a different version.
router = APIRouter(prefix="/catalog", tags=["catalog"])


@router.get(
    "/components",
    response_model=Page[ComponentRead],
    summary="List registry components",
)
async def list_components(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    kind: Annotated[ComponentKind | None, Query()] = None,
    org: Annotated[str | None, Query()] = None,
    include_superseded: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[ComponentRead]:
    limit = min(limit, settings.max_page_size)
    conditions: list[sa.ColumnElement[bool]] = []
    if not principal.is_admin:
        conditions.append(
            sa.or_(
                RegistryComponent.review_state == SecurityReviewState.APPROVED,
                RegistryComponent.publisher_id == principal.user_id,
            )
        )
    if kind is not None:
        conditions.append(RegistryComponent.kind == kind)
    if org:
        conditions.append(RegistryComponent.org == org)
    if not include_superseded:
        conditions.append(RegistryComponent.superseded_by_component_id.is_(None))

    where = sa.and_(*conditions) if conditions else sa.true()
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(RegistryComponent).where(where)
    )
    rows = await session.scalars(
        sa.select(RegistryComponent)
        .where(where)
        .order_by(
            RegistryComponent.org,
            RegistryComponent.name,
            RegistryComponent.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[ComponentRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/components",
    response_model=ComponentRead,
    status_code=status.HTTP_201_CREATED,
    summary="Publish a component",
)
async def create_component(
    principal: Contributor, session: DbSession, body: ComponentCreate
) -> ComponentRead:
    """One publishing flow for all four kinds.

    Base images and harnesses are useful to anyone running plain Harbor, so the
    registry is a contribution to the open ecosystem rather than only to our
    platform -- which is what makes publishing to it attractive at all.
    """
    component = RegistryComponent(
        kind=body.kind,
        org=body.org,
        name=body.name,
        version=body.version,
        digest=body.digest,
        publisher_id=principal.user_id,
        app_id=body.app_id,
        description=body.description,
        license=body.license,
        is_paid=body.is_paid,
        price_usd_cents=body.price_usd_cents,
        review_state=SecurityReviewState.SUBMITTED,
    )
    session.add(component)
    try:
        await session.flush()
    except sa.exc.IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"component rejected by a database constraint: {exc.orig}",
        ) from exc
    return ComponentRead.model_validate(component)
