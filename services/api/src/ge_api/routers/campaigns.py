"""Community campaign routes: start one, join with a range, end it, and read boards.
Every signed-in user may read a campaign; a write goes through the ordinary launch."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import JSONResponse

from ge_api import leaderboard_admission
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImageLivenessDep,
    ImagePublisher,
    ModelCatalogs,
)
from ge_api.routers.round_completion_http import (
    ROUND_COMPLETION_ERRORS,
    admitted_round_read,
)
from ge_api.routers.run_groups import http_refusals, submit_group
from ge_api.schemas import (
    CampaignComparisonBuilding,
    CampaignComparisonRead,
    CampaignDatasetRound,
    CampaignJoinRead,
    CampaignJoinRequest,
    CampaignRead,
    CampaignStartRequest,
    CampaignTaskRead,
    Page,
    RunGroupLaunchRequest,
    RunGroupRead,
    RunGroupSubmitRequest,
)
from ge_api.services.campaign_comparison import read_campaign_comparison
from ge_api.services.campaigns import (
    CampaignDuplicate,
    Launch,
    end_campaign,
    join_campaign,
    list_campaign_tasks,
    list_campaigns,
    read_campaign,
    start_campaign,
)
from ge_api.services.harness_releases import (
    refresh_missing_picks,
    selected_launch_picks,
)
from ge_api.services.jobs import ModelAdmission
from ge_api.services.round_completion import (
    ROUNDS_CHANGED,
    RoundGap,
    TaskSource,
    convertible_round,
)
from ge_core.ports.identity import Principal

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


def campaign_launcher(
    principal: Principal,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
    model_admission: ModelAdmission,
    rerun_of: UUID | None = None,
    organization_id: UUID | None = None,
) -> Launch:
    """The ordinary group launch with a campaign set on it by the server, and marked
    as *rerun_of*'s rerun when Use latest version rejoins for that run."""

    async def launch(body: RunGroupSubmitRequest, campaign_id: UUID) -> RunGroupRead:
        """Launch one run group as part of this campaign."""
        return await submit_group(
            principal,
            session,
            services,
            settings,
            catalogs,
            harness_registry,
            body,
            image_publisher,
            image_liveness,
            rerun_of=rerun_of,
            campaign_id=campaign_id,
            model_admission=model_admission,
            organization_id=organization_id,
        )

    return launch


@router.get("", response_model=Page[CampaignRead], summary="List campaigns")
async def list_campaigns_route(
    principal: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[CampaignRead]:
    """Live campaigns, then finished ones."""
    return await list_campaigns(session, limit=limit, offset=offset)


@router.post(
    "",
    response_model=CampaignJoinRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a campaign and pledge the starter's range",
    responses={
        **ROUND_COMPLETION_ERRORS,
        409: {
            "description": "A live campaign of this setup exists ({message,"
            " campaign_id, differences}), or the round to convert is complete, moved,"
            " held ({reason, campaign_id}) or refused"
        },
    },
)
async def start_campaign_route(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
    body: CampaignStartRequest,
) -> CampaignJoinRead:
    """A duplicate answers with the campaign to land on and how its setup differs; a
    round to convert is read first, and a round no longer offered answers 409."""
    await refresh_missing_picks(
        session,
        [selected_launch_picks(body.run)],
        enabled=services.settings.harness_versions_enabled,
    )
    admission = ModelAdmission()

    async def read_conversion() -> RoundGap | None:
        """Read the round named in this start, before reserving its tasks."""
        if (round_ref := body.round) is None:
            return None
        source = TaskSource(body.dataset_id, body.custom_benchmark_id)
        return await admitted_round_read(
            principal,
            lambda: convertible_round(
                session, principal, source, round_ref, page_size=settings.max_page_size
            ),
        )

    converting = await read_conversion()

    async def prime() -> RoundGap | None:
        """Prepare prices and reread a round when the provider wait ended its read."""
        transaction = session.get_transaction()
        await admission.prime(
            session,
            catalogs,
            services=services,
            user_id=principal.user_id,
            runs=[body.run],
            # Pricing happens before the claims that can fire a filling campaign.
            can_be_held=not body.run_immediately,
        )
        if converting is not None and session.get_transaction() is not transaction:
            refreshed = await read_conversion()
            assert refreshed is not None
            if isinstance(body.round, CampaignDatasetRound) and (
                refreshed.progress.round_key != converting.progress.round_key
                or refreshed.digests != converting.digests
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=ROUNDS_CHANGED
                )
            return refreshed
        return None

    launch = campaign_launcher(
        principal,
        session,
        services,
        settings,
        catalogs,
        harness_registry,
        image_publisher,
        image_liveness,
        admission,
    )
    try:
        with http_refusals():
            return await start_campaign(
                session,
                principal,
                body,
                harness_versions_enabled=services.settings.harness_versions_enabled,
                launch=launch,
                converting=converting,
                prime=prime,
            )
    except CampaignDuplicate as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "campaign_id": str(exc.campaign_id),
                "differences": exc.differences,
            },
        ) from exc


@router.get("/{campaign_id}", response_model=CampaignRead, summary="Read one campaign")
async def read_campaign_route(
    principal: CurrentUser, session: DbSession, campaign_id: UUID
) -> CampaignRead:
    """One campaign, with what this viewer can act on."""
    with http_refusals():
        return await read_campaign(session, principal, campaign_id)


@router.get(
    "/{campaign_id}/tasks",
    response_model=Page[CampaignTaskRead],
    summary="List a campaign's claimed tasks",
)
async def list_campaign_tasks_route(
    principal: CurrentUser,
    session: DbSession,
    campaign_id: UUID,
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[CampaignTaskRead]:
    """The stored rows of the board, for a viewer the live connection cannot serve."""
    with http_refusals():
        return await list_campaign_tasks(
            session, campaign_id, limit=limit, offset=offset
        )


@router.get(
    "/{campaign_id}/comparison",
    response_model=CampaignComparisonRead,
    responses={202: {"model": CampaignComparisonBuilding}},
    summary="Read the run groups a campaign is compared against",
)
async def read_campaign_comparison_route(
    principal: CurrentUser, session: DbSession, campaign_id: UUID
) -> CampaignComparisonRead | JSONResponse:
    """Return the shared snapshot, or Building while the first one is owed."""
    slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    with http_refusals():
        async with leaderboard_admission.admission(slot):
            comparison = await read_campaign_comparison(session, campaign_id)
    if comparison is None:
        return JSONResponse(
            CampaignComparisonBuilding().model_dump(),
            status_code=status.HTTP_202_ACCEPTED,
        )
    return comparison


@router.post(
    "/{campaign_id}/joins",
    response_model=CampaignJoinRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Join a campaign with a task range",
)
async def join_campaign_route(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
    campaign_id: UUID,
    body: CampaignJoinRequest,
) -> CampaignJoinRead:
    """Claim what is open in the range and launch it on the caller's credential, held
    while the campaign fills."""
    await refresh_missing_picks(
        session,
        [selected_launch_picks(body.run)],
        enabled=services.settings.harness_versions_enabled,
    )
    admission = ModelAdmission()

    async def prime(
        run: RunGroupLaunchRequest | None,
        can_be_held: bool,
        before_own_key_read: Callable[[], Awaitable[bool]] | None,
    ) -> None:
        """Prepare pricing for the join before it claims any tasks."""
        await admission.prime(
            session,
            catalogs,
            services=services,
            user_id=principal.user_id,
            runs=[run] if run is not None else [],
            can_be_held=can_be_held,
            before_own_key_read=before_own_key_read,
        )

    launch = campaign_launcher(
        principal,
        session,
        services,
        settings,
        catalogs,
        harness_registry,
        image_publisher,
        image_liveness,
        admission,
    )
    with http_refusals():
        return await join_campaign(
            session, principal, campaign_id, body, launch=launch, prime=prime
        )


@router.post(
    "/{campaign_id}/end",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="End a campaign without publishing it",
)
async def end_campaign_route(
    principal: CurrentUser, session: DbSession, campaign_id: UUID
) -> None:
    """An admin at any time, or the starter while they are the only contributor."""
    with http_refusals():
        await end_campaign(session, principal, campaign_id)
