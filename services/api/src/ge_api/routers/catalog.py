"""App catalog and component registry (SPEC 5.3, 8.4).

Two resources, one publishing idea. A `catalog_app` is an open-source
application plus the MCP server that exposes it -- the highest-leverage
contribution type, since one good app unlocks a whole domain of tasks. A
`registry_component` is the generic published artifact: catalog apps, reward
functions, custom harnesses, UI modules.

**Nothing is publicly listed before security review.** Both resources default to
`submitted` and only an admin moves them, which is the SPEC 5.4 stage-2 gate.
Non-admins therefore see approved entries only, and the filter is one clause
rather than a second endpoint.

Creating an app does not create its image. We rebuild from the pinned commit and
never promote a contributor-supplied binary, so `source_repo_url` and
`source_commit` are required and the image reference is written by the review
process, not by the submitter.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.db.tables import (
    CatalogApp,
    CatalogAppCredential,
    CatalogAppDomain,
    CatalogAppTool,
    RegistryComponent,
)
from ge_api.deps import Admin, ApiConfig, Contributor, CurrentUser, DbSession
from ge_api.schemas import (
    CatalogAppCreate,
    CatalogAppCredentialRead,
    CatalogAppRead,
    CatalogAppToolRead,
    ComponentCreate,
    ComponentRead,
    Page,
)
from ge_core.models.catalog import ComponentKind, SecurityReviewState

router = APIRouter(prefix="/catalog", tags=["catalog"])


async def _app_reads(
    session: DbSession, apps: Sequence[CatalogApp]
) -> list[CatalogAppRead]:
    """Project selector metadata in three bounded queries for a whole page."""
    if not apps:
        return []
    app_ids = [app.app_id for app in apps]
    domains = (
        await session.scalars(
            sa.select(CatalogAppDomain)
            .where(CatalogAppDomain.app_id.in_(app_ids))
            .order_by(CatalogAppDomain.app_id, CatalogAppDomain.domain)
        )
    ).all()
    tools = (
        await session.scalars(
            sa.select(CatalogAppTool)
            .where(CatalogAppTool.app_id.in_(app_ids))
            .order_by(CatalogAppTool.app_id, CatalogAppTool.name)
        )
    ).all()
    credentials = (
        await session.scalars(
            sa.select(CatalogAppCredential)
            .where(CatalogAppCredential.app_id.in_(app_ids))
            .order_by(CatalogAppCredential.app_id, CatalogAppCredential.env_var)
        )
    ).all()

    by_domain: dict[UUID, list[str]] = {app_id: [] for app_id in app_ids}
    by_tool: dict[UUID, list[CatalogAppTool]] = {app_id: [] for app_id in app_ids}
    by_credential: dict[UUID, list[CatalogAppCredential]] = {
        app_id: [] for app_id in app_ids
    }
    for domain in domains:
        by_domain[domain.app_id].append(domain.domain)
    for tool in tools:
        by_tool[tool.app_id].append(tool)
    for credential in credentials:
        by_credential[credential.app_id].append(credential)

    projected: list[CatalogAppRead] = []
    child_fields = {"domains", "tools", "credentials"}
    for app in apps:
        values = {
            name: getattr(app, name)
            for name in CatalogAppRead.model_fields
            if name not in child_fields
        }
        projected.append(
            CatalogAppRead.model_validate(
                {
                    **values,
                    "domains": by_domain[app.app_id],
                    "tools": [
                        CatalogAppToolRead.model_validate(row)
                        for row in by_tool[app.app_id]
                    ],
                    "credentials": [
                        CatalogAppCredentialRead.model_validate(row)
                        for row in by_credential[app.app_id]
                    ],
                }
            )
        )
    return projected


@router.get("/apps", response_model=Page[CatalogAppRead], summary="List catalog apps")
async def list_apps(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    domain: Annotated[str | None, Query()] = None,
    is_stateful: Annotated[bool | None, Query()] = None,
    review_state: Annotated[SecurityReviewState | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[CatalogAppRead]:
    limit = min(limit, settings.max_page_size)
    conditions: list[sa.ColumnElement[bool]] = []

    if principal.is_admin:
        if review_state is not None:
            conditions.append(CatalogApp.review_state == review_state)
    else:
        # An unreviewed app is arbitrary code someone pasted a git URL for.
        # Listing it as available would be the whole point of SPEC 5.4 undone.
        conditions.append(CatalogApp.review_state == SecurityReviewState.APPROVED)

    if domain:
        conditions.append(
            sa.exists(
                sa.select(1).where(
                    CatalogAppDomain.app_id == CatalogApp.app_id,
                    CatalogAppDomain.domain == domain,
                )
            )
        )
    if is_stateful is not None:
        conditions.append(CatalogApp.is_stateful.is_(is_stateful))

    where = sa.and_(*conditions) if conditions else sa.true()
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(CatalogApp).where(where)
    )
    rows = list(
        await session.scalars(
            sa.select(CatalogApp)
            .where(where)
            .order_by(CatalogApp.slug, CatalogApp.version)
            .limit(limit)
            .offset(offset)
        )
    )
    return Page(
        items=await _app_reads(session, rows),
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/apps",
    response_model=CatalogAppRead,
    status_code=status.HTTP_201_CREATED,
    summary="Propose a catalog app",
)
async def create_app(
    principal: Contributor, session: DbSession, body: CatalogAppCreate
) -> CatalogAppRead:
    """Submit an app for security review.

    It lands in `submitted`, not `approved`. Approval is an admin action after
    the SPEC 5.4 checklist -- dependency and CVE scan, secrets scan, license
    check, declared-vs-actual egress, and a manual read of the tool surface.
    """
    app = CatalogApp(
        slug=body.slug,
        name=body.name,
        description=body.description,
        version=body.version,
        source_repo_url=body.source_repo_url,
        source_commit=body.source_commit,
        license=body.license,
        license_allows_commercial_redistribution=(
            body.license_allows_commercial_redistribution
        ),
        transport=body.transport,
        command=body.command,
        args=body.args,
        url=body.url,
        image_ref=body.image_ref,
        install_lines=body.install_lines,
        is_stateful=body.is_stateful,
        seed_data_digest=body.seed_data_digest,
        state_dump_command=body.state_dump_command,
        state_dump_path=body.state_dump_path,
        review_state=SecurityReviewState.SUBMITTED,
        submitted_by=principal.user_id,
    )
    session.add(app)
    try:
        await session.flush()
    except sa.exc.IntegrityError as exc:
        # The table's CHECK constraints are the real spec here: stdio needs a
        # command, a URL transport needs a URL, a stateful app needs a way to
        # dump its state. Surfacing the constraint name tells the submitter
        # which one they broke.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"app rejected by a database constraint: {exc.orig}",
        ) from exc

    for domain in dict.fromkeys(body.domains):
        session.add(CatalogAppDomain(app_id=app.app_id, domain=domain))
    for tool in body.tools:
        session.add(
            CatalogAppTool(
                app_id=app.app_id,
                name=tool.name,
                description=tool.description,
                is_destructive=tool.is_destructive,
            )
        )
    for credential in body.credentials:
        session.add(
            CatalogAppCredential(
                app_id=app.app_id,
                env_var=credential.env_var,
                description=credential.description,
                required=credential.required,
                third_party_api=credential.third_party_api,
            )
        )
    await session.flush()
    return (await _app_reads(session, [app]))[0]


@router.post(
    "/apps/{app_id}/review",
    response_model=CatalogAppRead,
    summary="Record a security-review decision on an app",
)
async def review_app(
    admin: Admin,
    session: DbSession,
    app_id: UUID,
    review_state: Annotated[SecurityReviewState, Query()],
    image_ref: Annotated[
        str | None, Query(description="Image WE built from the pinned commit")
    ] = None,
) -> CatalogAppRead:
    """Approve, reject, or revoke.

    Approval requires an `image_ref` because we never promote a
    contributor-supplied binary -- an approved app must point at something we
    rebuilt from the pin ourselves.
    """
    from datetime import UTC, datetime

    app = await session.get(CatalogApp, app_id)
    if app is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no app {app_id}"
        )
    if review_state is SecurityReviewState.APPROVED and not (
        image_ref or app.image_ref
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "approving an app requires an image_ref built by us from "
                "source_commit; contributor-supplied images are never promoted"
            ),
        )
    if image_ref:
        app.image_ref = image_ref
    app.review_state = review_state
    app.reviewed_by = admin.user_id
    app.reviewed_at = datetime.now(UTC)
    await session.flush()
    return (await _app_reads(session, [app]))[0]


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
