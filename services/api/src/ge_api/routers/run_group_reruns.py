"""Run again: a finished run group's launch submitted again as a new group."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, status

from ge_api.db.tables import RunGroup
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

# Reviewed: a route reusing a peer router's submit flow is how this API shares one
# (rounds.py, forks.py, tasks.py do); a rerun must submit exactly as a launch does.
from ge_api.routers.campaigns import campaign_launcher
from ge_api.routers.run_groups import http_refusals, submit_comparison, submit_group
from ge_api.schemas import RunGroupLaunchRequest, RunGroupRead, RunGroupRerunRequest
from ge_api.services.campaigns import join_campaign
from ge_api.services.jobs import ModelAdmission
from ge_api.services.launch_organization import retry_organization
from ge_api.services.run_group_reruns import (
    CampaignRejoin,
    ComparisonRerun,
    RerunReplay,
    require_rerun_of,
    rerun_request,
)
from ge_api.services.run_groups import read_run_group

router = APIRouter(tags=["run-groups"])


@router.post(
    "/run-groups/{group_id}/rerun",
    response_model=RunGroupRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run a group's launch again over its source's current tasks",
)
async def rerun_run_group(
    group_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    body: RunGroupRerunRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> RunGroupRead:
    """A new group from the stored launch over its source's current tasks; a comparison
    sibling reruns the whole comparison, linked again, and answers with its new self."""
    admission = ModelAdmission()

    async def prime(
        runs: list[RunGroupLaunchRequest],
        can_be_held: bool,
        before_own_key_read: Callable[[], Awaitable[bool]] | None,
    ) -> None:
        """Resolve prices for the stored launches before the rerun takes its lock."""
        await admission.prime(
            session,
            catalogs,
            services=services,
            user_id=principal.user_id,
            runs=runs,
            can_be_held=can_be_held,
            before_own_key_read=before_own_key_read,
        )

    with http_refusals():
        source = await session.get(RunGroup, group_id)
        submit = await rerun_request(
            session,
            group_id,
            principal,
            body.idempotency_key,
            body.scope,
            body.newer_task_id,
            prime=prime,
        )
        if isinstance(submit, RerunReplay):
            return await read_run_group(session, submit.group_id, principal)
        organization_id = (
            await retry_organization(session, source, principal.user_id)
            if source is not None
            else None
        )
        if isinstance(submit, CampaignRejoin):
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
                rerun_of=group_id,
                organization_id=organization_id,
            )
            joined = await join_campaign(
                session,
                principal,
                submit.campaign_id,
                submit.request,
                launch=launch,
                only=submit.only,
            )
            # Review finding shown invalid: a refusal here leaves no new run. A group
            # already under this key is replayed by the join before any tile is
            # claimed, and a group the join launches carries the marker.
            await require_rerun_of(session, [joined.group_id], group_id)
            return await read_run_group(session, joined.group_id, principal)
        if isinstance(submit, ComparisonRerun):
            from ge_api.services.task_qa_proposals import (
                record_experiment_result,
                validate_experiment,
            )

            proposal = None
            if submit.request.qa_proposal_id:
                proposal = await validate_experiment(
                    session,
                    principal,
                    submit.request.qa_proposal_id,
                    submit.request,
                    rerun=True,
                )
            compared = await submit_comparison(
                principal,
                session,
                services,
                settings,
                catalogs,
                harness_registry,
                submit.request,
                image_publisher,
                image_liveness,
                rerun_of=submit.rerun_of,
                model_admission=admission,
                organization_id=organization_id,
            )
            # The submit replays by key and launch; only this source's rerun counts.
            await require_rerun_of(
                session, [group.group_id for group in compared.groups], submit.rerun_of
            )
            if proposal is not None:
                await record_experiment_result(session, proposal, compared)
            return compared.groups[submit.position]
        landed = await submit_group(
            principal,
            session,
            services,
            settings,
            catalogs,
            harness_registry,
            submit,
            image_publisher,
            image_liveness,
            rerun_of=group_id,
            model_admission=admission,
            organization_id=organization_id,
        )
        await require_rerun_of(session, [landed.group_id], group_id)
        return landed
