"""Starting, joining, ending and reading campaigns through the real launch path."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import test_z_harbor_dataset_concurrency as concurrency
from run_groups_api_support import (
    USER,
    _children,
    _listed_codex,
    _oauth_credential,
    _versioned_codex_launch,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_dataset_reads_api import CURATOR, _member, _publication
from test_jobs_api import _with_anthropic_byok, _with_gateway_registry
from test_platform_catalogs import _catalog, _Gateway
from test_round_completion_api import OTHER, _own_api_key

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    Contributor,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    PlatformCatalog,
    RunGroup,
    RunGroupJob,
    Task,
    User,
    UserCredential,
)
from ge_api.routers import campaigns as campaigns_router
from ge_api.schemas import RunGroupLaunchRequest
from ge_api.services import campaign_cells
from ge_api.services import campaigns as campaigns_service
from ge_api.services.campaigns import (
    CampaignRefused,
    CampaignSource,
    _claim,
    _Join,
    _reserve,
    contributor_ref,
    neutral_model,
)
from ge_api.services.credentials import CredentialNotFound
from ge_api.services.jobs import OWN_KEY_BUDGET_CONFIG_KEY
from ge_api.services.platform_catalogs import (
    StoredPlatformCatalog,
    store_platform_catalog,
)
from ge_api.services.trial_stream import _may_read_job_stream
from ge_api.settings import get_api_settings
from ge_api.testing import as_user, statement_log, worker_sessions
from ge_core.adapters.cheaperinference_catalog import (
    PRICE_MAX_AGE,
    cheaperinference_price_is_fresh,
)
from ge_core.adapters.model_catalogs import GatewayCatalogSource, unavailable_catalog
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.harness_releases import UNPINNED_VERSION
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.task import TaskVisibility
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.runner import RunStatus
from ge_worker.store import held_from_admission

race_database = concurrency.race_database
ADMIN = "dev-admin"
CAMPAIGN_LAUNCH_WRITE_PREFIXES = tuple(
    f"{operation} {table} "
    for operation in ("insert into", "update", "delete from")
    for table in (
        "campaign_tasks",
        "run_groups",
        "run_group_jobs",
        "job_submissions",
    )
)
#: A named judge other than the task default a plain launch keeps.
OWN_JUDGE = {
    "REWARDKIT_JUDGE": "claude-code",
    "REWARDKIT_MODEL": "claude-haiku-4-5-20251001",
}
#: The env a job judged by `OWN_JUDGE` stores; a judge naming no level runs at medium.
OWN_JUDGE_ENV = {**OWN_JUDGE, "CLAUDE_CODE_MODEL_EFFORT": "medium"}
_DRAFT = {"draft_id": str(uuid4()), "expected_revision_id": str(uuid4())}
SETUP_FIELDS = {
    "harness",
    "harness_version",
    "provider",
    "model",
    "reasoning_effort",
    "options",
    "n_attempts",
    "judge",
    "lane",
}
# Each launch field is decided here, so a new one cannot skip the lock unnoticed.
LOCKED_LAUNCH_FIELDS = {
    "agents",
    "models",
    "targets",
    "agent_options",
    "model_effort",
    "keeps_default_effort",
    "n_attempts",
    "sandbox",
    "harness_versions",
    "env",
}
REFUSED_LAUNCH_FIELDS = {"skill_overlay_id", "use_active_skill", "task_drafts"}
# A contributor's own credential, route and spend; `compaction` lands only on a
# self-hosted route, which a campaign refuses.
OWN_LAUNCH_FIELDS = {
    "automatic_retry",
    "compaction",
    "credential_id",
    "estimated_usd",
    "gateway",
    "judge_credential_id",
    "max_concurrency",
}


async def _bench(client, session, fake_catalogs, *, count: int = 6):
    """A public benchmark, the starter's API key, and the launch both carry."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=count
    )
    base = request("unused")
    credential = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.user_id == USER)
    )
    return base["dataset_id"], {**base["run"], "credential_id": str(credential)}


def _range(run: dict, first: int, last: int, key: str, **top: object) -> dict:
    """A start or join body over ordinals `first` to `last`."""
    return {
        "from_ordinal": first,
        "to_ordinal": last,
        "idempotency_key": key,
        "run": run,
        **top,
    }


async def _start(client, dataset_id, run, *, first=0, last=1, key="start") -> dict:
    """Start a campaign as the starter and hand back what it took."""
    started = await client.post(
        "/campaigns",
        json=_range(run, first, last, key, dataset_id=dataset_id),
        headers=as_user(USER),
    )
    assert started.status_code == 202, started.text
    return started.json()


async def _other_run(client, session, run: dict) -> dict:
    """The same launch on the second contributor's own API key."""
    return {**run, "credential_id": await _own_api_key(client, session, OTHER)}


async def _cells(session, campaign_id) -> list[CampaignTask]:
    """Every row of a campaign in benchmark order, read fresh."""
    session.expire_all()
    rows = await session.scalars(
        sa.select(CampaignTask)
        .where(CampaignTask.campaign_id == UUID(str(campaign_id)))
        .order_by(CampaignTask.ordinal)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _campaign_launch_state(session, campaign_id: UUID) -> tuple[object, ...]:
    """Read campaign claims, groups, and their jobs without stale ORM state."""
    session.expire_all()
    group_ids = sa.select(RunGroup.group_id).where(RunGroup.campaign_id == campaign_id)
    campaign = await session.get(Campaign, campaign_id)
    assert campaign is not None
    return (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CampaignTask)
            .where(CampaignTask.campaign_id == campaign_id)
        ),
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroup)
            .where(RunGroup.campaign_id == campaign_id)
        ),
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupJob)
            .where(RunGroupJob.group_id.in_(group_ids))
        ),
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
            .where(RunGroupJob.group_id.in_(group_ids))
        ),
        campaign.status,
        campaign.claimed_count,
        campaign.fired_at,
    )


async def test_start_launches_the_range_and_locks_what_resolved(
    client, session, users, fake_catalogs
) -> None:
    """The campaign fills with the frozen version, and each claim points at its job."""
    dataset_id, run = await _bench(client, session, fake_catalogs)

    started = await _start(client, dataset_id, run)

    session.expire_all()
    campaign_id = UUID(started["campaign_id"])
    group_id = UUID(started["group_id"])
    campaign = await session.get(Campaign, campaign_id)
    assert (campaign.status, campaign.fired_at) == ("filling", None)
    assert campaign.task_total == 6
    assert (campaign.harness, campaign.provider, campaign.model) == (
        "codex",
        "openai",
        "gpt-5.4-mini",
    )
    assert campaign.setup["harness_version"] == campaign.harness_version == "0.156.1"
    assert started["claimed"] == 2
    assert started["last_ordinal"] == 1
    group = await session.get(RunGroup, group_id)
    assert group.campaign_id == campaign_id
    cells = await _cells(session, campaign_id)
    jobs = dict(
        (
            await session.execute(
                sa.select(RunGroupJob.task_id, RunGroupJob.job_id).where(
                    RunGroupJob.group_id == group_id
                )
            )
        ).all()
    )
    assert [cell.ordinal for cell in cells] == [0, 1]
    assert {cell.state for cell in cells} == {"claimed"}
    assert {cell.group_id for cell in cells} == {group_id}
    assert {cell.task_id: cell.job_id for cell in cells} == jobs


async def test_the_setup_holds_only_its_named_fields(
    client, session, users, fake_catalogs
) -> None:
    """A credential id, an env value outside the judge or a sandbox field never lands
    in a document every reader of the campaign can see."""
    dataset_id, run = await _bench(client, session, fake_catalogs)

    started = await _start(client, dataset_id, run)

    session.expire_all()
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert set(campaign.setup) == SETUP_FIELDS
    assert run["credential_id"] not in str(campaign.setup)
    assert campaign.setup["lane"] == "docker"
    assert campaign.setup["n_attempts"] == 1


async def test_a_start_that_runs_immediately_fires_as_it_starts(
    client, session, users, fake_catalogs
) -> None:
    """Ticked, the starter's range runs now, with open tasks still left to pledge."""
    dataset_id, run = await _bench(client, session, fake_catalogs)

    started = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", dataset_id=dataset_id, run_immediately=True),
        headers=as_user(USER),
    )

    assert started.status_code == 202, started.text
    campaign = await _campaign_row(session, started.json())
    assert campaign.status == "open"
    assert campaign.fired_at is not None
    assert campaign.claimed_count == 2 < campaign.task_total


async def test_a_join_runs_on_the_campaigns_named_judge(
    client, session, users, fake_catalogs
) -> None:
    """A join names the judge the campaign locked, and its jobs grade with it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, {**run, "env": OWN_JUDGE})
    judged = {**await _other_run(client, session, run), "env": OWN_JUDGE}

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(judged, 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    rows = await session.execute(
        sa.select(JobEnv.name, JobEnv.value)
        .join(RunGroupJob, RunGroupJob.job_id == JobEnv.job_id)
        .where(RunGroupJob.group_id == UUID(joined.json()["group_id"]))
        .distinct()
    )
    assert dict(rows.all()) == OWN_JUDGE_ENV


async def test_a_harness_with_no_release_to_lock_starts_and_joins_unpinned(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A harness with no release row runs unpinned, and a join launches as well."""
    monkeypatch.setattr("ge_api.services.campaigns.harness_release", lambda _: None)
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=False, count=6
    )
    base = request("unused")
    credential = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.user_id == USER)
    )
    run = {**base["run"], "credential_id": str(credential)}

    started = await _start(client, base["dataset_id"], run)
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    session.expire_all()
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert (campaign.harness, campaign.harness_version) == ("codex", UNPINNED_VERSION)
    assert [cell.ordinal for cell in await _cells(session, campaign.campaign_id)] == [
        0,
        1,
        2,
        3,
    ]


async def test_a_duplicate_start_on_another_judge_names_the_judge(
    client, session, users, fake_catalogs
) -> None:
    """The judge is locked like the model, so a second start on another is told the
    judge is what differs."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)

    duplicate = await client.post(
        "/campaigns",
        json=_range({**run, "env": OWN_JUDGE}, 2, 3, "second", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert duplicate.status_code == 409, duplicate.text
    detail = duplicate.json()["detail"]
    assert detail["campaign_id"] == started["campaign_id"]
    assert detail["differences"] == ["judge"]


async def test_a_holder_gone_by_the_lookup_is_a_refusal_not_a_crash(
    session, users, monkeypatch
) -> None:
    """The index's holder can close between the failed insert and the lookup."""

    async def conflict() -> None:
        """Lose the insert to a holder that is gone before the lookup."""
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    monkeypatch.setattr(session, "flush", conflict)
    body = SimpleNamespace(dataset_id=uuid4(), run=None)

    with pytest.raises(CampaignRefused, match="try again"):
        await _reserve(
            session,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            body,
            CampaignSource(dataset_id=body.dataset_id),
            provider="openai",
            model="gpt-5.4-mini",
            harness="codex",
            version="0.155.0",
            effort=None,
            task_total=1,
        )


async def test_a_start_meeting_one_still_starting_is_told_to_retry(
    client, session, users, fake_catalogs
) -> None:
    """A campaign mid-start has no readable board, so a 409 cannot send anyone to it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="starting")
    )
    await session.commit()

    second = await client.post(
        "/campaigns",
        json=_range(
            await _other_run(client, session, run),
            2,
            3,
            "again",
            dataset_id=dataset_id,
        ),
        headers=as_user(OTHER),
    )

    assert second.status_code == 409, second.text
    assert "try again" in second.json()["detail"]


@pytest.mark.parametrize("field", ["credential_id", "judge_credential_id"])
async def test_an_unknown_credential_is_refused_before_anything_is_written(
    client, session, users, fake_catalogs, monkeypatch, field
) -> None:
    """A launch would refuse it too, but only after the claims had committed."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    launch = campaigns_router.submit_group
    launched = []

    async def recorded(*args, **kwargs):
        """Note that the request got as far as launching."""
        launched.append(True)
        return await launch(*args, **kwargs)

    monkeypatch.setattr(campaigns_router, "submit_group", recorded)

    refused = await client.post(
        "/campaigns",
        json=_range({**run, field: str(uuid4())}, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 404, refused.text
    assert not launched


async def test_a_run_only_judge_credential_is_refused_when_the_campaign_launches(
    client, session, users, fake_catalogs
) -> None:
    """A campaign launches through the ordinary group launch, so it refuses a Meta
    key named as its judge credential there, not only a launch typed by hand."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    meta = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "api_key",
            "label": "muse_judge_key",
            "secret": "meta_" + "Ab3" * 12,
        },
        headers=as_user(USER),
    )
    assert meta.status_code == 201, meta.text

    refused = await client.post(
        "/campaigns",
        json=_range(
            {**run, "judge_credential_id": meta.json()["credential_id"]},
            0,
            1,
            "start",
            dataset_id=dataset_id,
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "credentials cannot judge this run" in refused.json()["detail"]


async def test_a_start_names_its_effort_before_it_launches(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Round completion matches a start's committed claims on it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    launch = campaigns_router.submit_group
    seen = []

    async def peek(*args, **kwargs):
        """Read the stored row at the moment the launch begins."""
        seen.append(await session.scalar(sa.select(Campaign.reasoning_effort)))
        return await launch(*args, **kwargs)

    monkeypatch.setattr(campaigns_router, "submit_group", peek)

    await _start(
        client, dataset_id, {**run, "agent_options": {"reasoning_effort": "high"}}
    )

    assert seen == ["high"]


async def test_a_join_on_a_campaign_locked_at_the_default_names_no_level(
    client, session, users, fake_catalogs
) -> None:
    """A campaign converted from a default round locks no level, so a join sends none,
    as that round ran; the lock, not the joiner, decides it."""
    from ge_api.services.run_groups import execution_snapshot

    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert campaign is not None
    campaign.reasoning_effort = None
    campaign.setup = {**campaign.setup, "reasoning_effort": None}
    await session.commit()
    other = {**await _other_run(client, session, run), "agent_options": {}}

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    jobs = await session.scalars(
        sa.select(JobSubmission)
        .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
        .where(RunGroupJob.group_id == UUID(joined.json()["group_id"]))
    )
    kwargs = [dict(execution_snapshot(job).agent_kwargs) for job in jobs]
    assert kwargs and all("reasoning_effort" not in named for named in kwargs)


def test_every_launch_field_is_locked_refused_or_the_contributors_own() -> None:
    """A new launch field fails here until someone decides what a campaign does."""
    decided = LOCKED_LAUNCH_FIELDS | REFUSED_LAUNCH_FIELDS | OWN_LAUNCH_FIELDS
    assert set(RunGroupLaunchRequest.model_fields) == decided


async def test_a_join_cannot_name_continuation(
    client, session, users, fake_catalogs
) -> None:
    """Each task decides its own continuation, so a launch has no field for it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(
            {
                **await _other_run(client, session, run),
                "continue_until_budget": True,
            },
            2,
            3,
            "join",
        ),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 422, refused.text
    assert "continue_until_budget" in refused.text


async def test_a_self_hosted_judge_cannot_start_a_campaign(
    client, session, users, fake_catalogs
) -> None:
    """Its trials have no evaluation config, so no task of it could ever finish."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    judged = {**run, "env": {"REWARDKIT_JUDGE": "openai/sh-a08ef901-judge-model"}}

    refused = await client.post(
        "/campaigns",
        json=_range(judged, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "a campaign cannot use a self-hosted judge"
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


@pytest.mark.parametrize("judge", ["codex", "claude-code", "agy"])
async def test_a_cli_judge_with_no_named_model_cannot_start_a_campaign(
    client, session, users, fake_catalogs, judge: str
) -> None:
    """A CLI's default is a model no record names, so no task of it could finish."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    judged = {**run, "env": {"REWARDKIT_JUDGE": judge}}

    refused = await client.post(
        "/campaigns",
        json=_range(judged, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "a campaign needs a named judge model"
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


async def test_a_refused_start_leaves_no_campaign(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A launch refusal removes the reserved row and the claims it committed."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    claimed = []

    async def refused_launch(*args, **kwargs):
        """A credential revoked after the check, once the claims are committed."""
        claimed.append(
            await session.scalar(sa.select(sa.func.count()).select_from(CampaignTask))
        )
        raise CredentialNotFound("revoked")

    monkeypatch.setattr(campaigns_router, "submit_group", refused_launch)

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 404, refused.text
    assert claimed == [2]
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(CampaignTask)) == 0
    )


async def test_a_duplicate_start_names_the_campaign_and_what_differs(
    client, session, users, fake_catalogs
) -> None:
    """AE7: a start at another effort lands on the live campaign and names effort."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    high = {**run, "agent_options": {"reasoning_effort": "high"}}
    started = await _start(client, dataset_id, high)

    duplicate = await client.post(
        "/campaigns",
        json=_range(
            {**run, "agent_options": {"reasoning_effort": "xhigh"}},
            2,
            3,
            "second",
            dataset_id=dataset_id,
        ),
        headers=as_user(USER),
    )

    assert duplicate.status_code == 409, duplicate.text
    detail = duplicate.json()["detail"]
    assert detail["campaign_id"] == started["campaign_id"]
    assert detail["differences"] == ["reasoning_effort"]
    assert detail["message"] == "a campaign already holds this model and version"
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"skill_overlay_id": str(uuid4())}, "skill overlay"),
        ({"use_active_skill": True}, "skill overlay"),
        ({"credential_id": None}, "own API key or sign-in"),
        ({"models": ["self-hosted/unsloth/Qwen3.8-GGUF"]}, "self-hosted"),
        ({"task_drafts": {str(uuid4()): _DRAFT}}, "task draft"),
    ],
    ids=("overlay", "active-skill", "platform", "self-hosted", "draft"),
)
async def test_a_start_refuses_what_a_campaign_cannot_lock(
    client, session, users, fake_catalogs, change, reason
) -> None:
    """Each refusal names its reason and writes nothing."""
    dataset_id, run = await _bench(client, session, fake_catalogs)

    refused = await client.post(
        "/campaigns",
        json=_range({**run, **change}, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert reason in refused.json()["detail"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


async def test_a_start_refuses_a_harness_with_a_release_row_but_nothing_to_lock(
    client, session, users, fake_catalogs
) -> None:
    """A harness with a release row keeps its exact lock: none frozen refuses."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.services = replace(
        app.state.services,
        settings=app.state.services.settings.model_copy(
            update={"harness_versions_enabled": False}
        ),
    )

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "versioned release" in refused.json()["detail"]


async def test_a_start_identifies_the_uncataloged_version(
    client, session, users, fake_catalogs
) -> None:
    """Return release metadata beside the existing string detail before any write."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    refused = await client.post(
        "/campaigns",
        json=_range(
            {**run, "harness_versions": {"codex": "0.153.0"}},
            0,
            1,
            "start-unknown-version",
            dataset_id=dataset_id,
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json() == {
        "detail": "'0.153.0' is not a cataloged codex release",
        "harness_version_refusal": {
            "code": "uncataloged_harness_version",
            "harness": "codex",
            "version": "0.153.0",
        },
    }
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


async def test_a_start_refuses_a_benchmark_that_is_not_public(
    client, session, users, fake_catalogs
) -> None:
    """One private member keeps a benchmark out of campaigns."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    task_id = await session.scalar(sa.select(Task.task_id).limit(1))
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", dataset_id=dataset_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "public benchmark" in refused.json()["detail"]


@pytest.mark.parametrize("named", ["both", "neither"])
async def test_a_start_names_exactly_one_benchmark(
    client, session, users, fake_catalogs, named
) -> None:
    """A start runs on a dataset or a custom benchmark, so naming both or neither is
    refused before anything is written."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    sources = (
        {"dataset_id": dataset_id, "custom_benchmark_id": str(uuid4())}
        if named == "both"
        else {}
    )

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", **sources),
        headers=as_user(USER),
    )

    assert refused.status_code == 422, refused.text


async def test_a_launch_body_cannot_set_a_campaign(
    client, session, users, fake_catalogs
) -> None:
    """Only the server sets `campaign_id`: a plain launch naming one is refused."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    body = {
        "dataset_id": dataset_id,
        "selection": {"mode": "all"},
        "idempotency_key": "plain",
    }

    top = await client.post(
        "/run-groups",
        json={**body, "run": run, "campaign_id": str(uuid4())},
        headers=as_user(USER),
    )
    nested = await client.post(
        "/run-groups",
        json={**body, "run": {**run, "campaign_id": str(uuid4())}},
        headers=as_user(USER),
    )

    assert top.status_code == 422, top.text
    assert nested.status_code == 422, nested.text


async def test_a_join_over_a_partly_taken_range_claims_only_the_open_tasks(
    client, session, users, fake_catalogs
) -> None:
    """AE1: taken tasks inside the range are skipped, and the reply says how many."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run, first=0, last=2)
    other = await _other_run(client, session, run)

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 1, 4, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 2
    assert joined.json()["last_ordinal"] == 4
    cells = await _cells(session, started["campaign_id"])
    assert [(cell.ordinal, cell.contributor_user_id) for cell in cells] == [
        (0, USER),
        (1, USER),
        (2, USER),
        (3, OTHER),
        (4, OTHER),
    ]


async def test_a_join_claims_no_more_than_its_form_showed(
    client, session, users, fake_catalogs
) -> None:
    """Tasks given back just before the click stay open: this is the count approved."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run, first=0, last=1)
    other = await _other_run(client, session, run)

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 2, 5, "join", max_tasks=2),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 2
    assert joined.json()["last_ordinal"] == 3
    cells = await _cells(session, started["campaign_id"])
    assert [c.ordinal for c in cells if c.contributor_user_id == OTHER] == [2, 3]


async def test_a_start_and_a_join_reach_the_counts_in_their_own_commit(
    client, session, users, fake_catalogs
) -> None:
    """A card reads the counts, so they move before any job reports a change."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run, first=0, last=2)
    other = await _other_run(client, session, run)

    async def counts() -> tuple[int, int]:
        """The stored claimed tasks and team size, as committed."""
        row = await session.scalar(
            sa.select(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .execution_options(populate_existing=True)
        )
        return row.claimed_count, row.contributor_count

    assert await counts() == (3, 1)

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 3, 4, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    assert await counts() == (5, 2)


async def _race_campaign(
    sessions: async_sessionmaker, people: list[Principal], seed: str
) -> tuple[UUID, UUID]:
    """A committed five-task campaign for two real connections to race over."""
    async with sessions() as session:
        session.add_all([User(user_id=p.user_id, role=p.role) for p in people])
        await session.execute(
            insert(User)
            .values(user_id=CURATOR, role=Role.ADMIN)
            .on_conflict_do_nothing()
        )
        await session.execute(
            insert(Contributor)
            .values(user_id=CURATOR, handle=CURATOR, status=ContributorStatus.ACTIVE)
            .on_conflict_do_nothing()
        )
        dataset_id = await _publication(
            session, name=f"race-{seed}", seed=seed, task_count=5
        )
        for ordinal in range(5):
            await _member(session, dataset_id, ordinal=ordinal, seed=seed)
        # A real commit runs the deferred app binding check; these name no app.
        await session.execute(
            sa.update(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
            .values(app_identities=[])
        )
        campaign = Campaign(
            dataset_id=dataset_id,
            started_by=people[0].user_id,
            status="open",
            setup={},
            harness="codex",
            harness_version="0.156.1",
            provider="openai",
            model="gpt-5.4-mini",
            task_total=5,
        )
        session.add(campaign)
        await session.flush()
        campaign_id = campaign.campaign_id
        await session.commit()
    return campaign_id, dataset_id


def _race_join(
    campaign_id: UUID, dataset_id: UUID, key: str, first: int, last: int
) -> _Join:
    """One range of a racing campaign under its own key."""
    return _Join(
        campaign_id=campaign_id,
        source=CampaignSource(dataset_id=dataset_id),
        task_total=5,
        key=key,
        from_ordinal=first,
        to_ordinal=last,
        harness="codex",
        version="0.156.1",
        provider="openai",
        model="gpt-5.4-mini",
        run=None,  # type: ignore[arg-type]
    )


async def test_two_joins_over_one_range_never_share_a_task(race_database) -> None:
    """Two real connections: the second waits on the first's claim, then takes only
    what stayed open, so no task lands with both."""
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    seed = uuid4().hex
    people = [
        Principal(user_id=f"race-{seed}-{name}", role=Role.CONTRIBUTOR)
        for name in ("first", "second")
    ]
    try:
        campaign_id, dataset_id = await _race_campaign(sessions, people, seed)

        def join(key: str, first: int, last: int) -> _Join:
            """One range of this campaign under its own key."""
            return _race_join(campaign_id, dataset_id, key, first, last)

        async def overlapping() -> list[tuple[UUID, int]]:
            """The second join, in its own transaction, over the first's tail."""
            async with sessions() as session:
                taken, _, _ = await _claim(session, join("second", 1, 4), people[1])
                await session.commit()
                return taken

        async with sessions() as session:
            mine, _, _ = await _claim(session, join("first", 0, 2), people[0])
            waiting = asyncio.create_task(overlapping())
            await asyncio.sleep(0.5)
            assert not waiting.done()
            await session.commit()

        theirs = await asyncio.wait_for(waiting, timeout=10)

        assert [ordinal for _, ordinal in mine] == [0, 1, 2]
        assert [ordinal for _, ordinal in theirs] == [3, 4]
        async with sessions() as session:
            owners = dict(
                (
                    await session.execute(
                        sa.select(
                            CampaignTask.ordinal, CampaignTask.contributor_user_id
                        ).where(CampaignTask.campaign_id == campaign_id)
                    )
                ).all()
            )
        assert owners == {
            0: people[0].user_id,
            1: people[0].user_id,
            2: people[0].user_id,
            3: people[1].user_id,
            4: people[1].user_id,
        }
    finally:
        await engine.dispose()


async def test_a_join_that_loses_its_rows_claims_the_next_open_ones(
    race_database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows an overlapping join held are lost only after the second has picked them, so
    it looks again: a short claim always means the range has nothing left."""
    monkeypatch.setattr(campaigns_service, "RUN_GROUP_SUBSET_LIMIT", 2)
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    seed = uuid4().hex
    people = [
        Principal(user_id=f"race-{seed}-{name}", role=Role.CONTRIBUTOR)
        for name in ("first", "second")
    ]
    try:
        campaign_id, dataset_id = await _race_campaign(sessions, people, seed)

        async def overlapping() -> list[tuple[UUID, int]]:
            """The second join, over the tasks the first still holds uncommitted."""
            async with sessions() as session:
                claim = _race_join(campaign_id, dataset_id, "second", 0, 4)
                taken, _, _ = await _claim(session, claim, people[1])
                await session.commit()
                return taken

        async with sessions() as session:
            first = _race_join(campaign_id, dataset_id, "first", 0, 1)
            mine, _, _ = await _claim(session, first, people[0])
            waiting = asyncio.create_task(overlapping())
            await asyncio.sleep(0.5)
            assert not waiting.done()
            await session.commit()

        theirs = await asyncio.wait_for(waiting, timeout=10)

        assert [ordinal for _, ordinal in mine] == [0, 1]
        assert [ordinal for _, ordinal in theirs] == [2, 3]
    finally:
        await engine.dispose()


async def test_repeating_a_join_replays_it(
    client, session, users, fake_catalogs
) -> None:
    """The same key returns the same group and claims nothing more."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"
    first = await client.post(
        url, json=_range(other, 2, 3, "join"), headers=as_user(OTHER)
    )
    assert first.status_code == 202, first.text

    repeat = await client.post(
        url, json=_range(other, 2, 5, "join"), headers=as_user(OTHER)
    )

    assert repeat.status_code == 202, repeat.text
    assert repeat.json() == first.json()
    assert len(await _cells(session, started["campaign_id"])) == 4


async def test_a_repeat_whose_twin_binds_after_its_replay_check_replays_it(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A repeat that checked for its run before its twin's bind committed still
    answers that run, without claiming or launching anything more."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"
    first = await client.post(
        url, json=_range(other, 2, 3, "join"), headers=as_user(OTHER)
    )
    assert first.status_code == 202, first.text
    original = campaigns_service._replay
    checks: list[bool] = []

    async def early(*args, **kwargs):
        """The repeat's entry check runs before the twin commits, so it finds no run."""
        checks.append(True)
        return None if len(checks) == 1 else await original(*args, **kwargs)

    monkeypatch.setattr(campaigns_service, "_replay", early)
    repeat = await client.post(
        url, json=_range(other, 2, 5, "join"), headers=as_user(OTHER)
    )

    assert repeat.status_code == 202, repeat.text
    assert repeat.json() == first.json()
    assert len(await _cells(session, started["campaign_id"])) == 4


async def test_one_key_used_by_two_people_stays_two_joins(
    client, session, users, fake_catalogs
) -> None:
    """A join key is the caller's own, so nobody can replay another person's group."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"

    mine = await client.post(url, json=_range(run, 2, 3, "same"), headers=as_user(USER))
    theirs = await client.post(
        url, json=_range(other, 4, 5, "same"), headers=as_user(OTHER)
    )

    assert mine.status_code == theirs.status_code == 202, theirs.text
    assert mine.json()["group_id"] != theirs.json()["group_id"]


async def test_a_refused_join_gives_its_claims_back(
    client, session, users, fake_catalogs
) -> None:
    """A launch refusal reopens the tasks, so the next person can claim them."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"

    refused = await client.post(
        url,
        json=_range({**run, "credential_id": str(uuid4())}, 2, 3, "bad"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 404, refused.text
    cells = await _cells(session, started["campaign_id"])
    held = [cell.ordinal for cell in cells if cell.state != "open"]
    assert held == [0, 1]
    retry = await client.post(
        url, json=_range(other, 2, 3, "good"), headers=as_user(OTHER)
    )
    assert retry.status_code == 202, retry.text
    assert retry.json()["claimed"] == 2


async def test_a_campaign_ended_during_a_join_launches_nothing(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """An end landing between the claim and the bind refuses the join: its launch rolls
    back and the claim goes back, so no run outlives the end's group cancel."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    launch = campaigns_router.submit_group

    async def ended_first(*args, **kwargs):
        """The end commits while this join's launch is still on its way."""
        await session.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="ended")
        )
        await session.commit()
        return await launch(*args, **kwargs)

    monkeypatch.setattr(campaigns_router, "submit_group", ended_first)

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert "ended" in refused.json()["detail"]
    cells = await _cells(session, started["campaign_id"])
    assert [cell.ordinal for cell in cells if cell.state != "open"] == [0, 1]
    groups = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroup)
        .where(RunGroup.submitted_by == OTHER)
    )
    assert groups == 0


async def test_an_end_that_a_join_overtakes_refuses_then_cancels_its_group(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A join committing between the end's group read and its campaign lock is never
    left running: the end refuses, and its retry cancels the joined group."""
    from ge_api.services import score_projection

    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}"
    project = score_projection.project_before_locks
    joined: list[int] = []

    async def join_then_project(*args, **kwargs):
        """The first call, the end's own, lets a whole join commit before it returns."""
        if not joined:
            joined.append(1)
            reply = await client.post(
                f"{url}/joins", json=_range(other, 2, 5, "join"), headers=as_user(OTHER)
            )
            assert reply.status_code == 202, reply.text
        return await project(*args, **kwargs)

    monkeypatch.setattr(score_projection, "project_before_locks", join_then_project)

    first = await client.post(f"{url}/end", headers=as_user(ADMIN))
    assert first.status_code == 409, first.text
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.submitted_by == OTHER)
    )
    assert group is not None and group.cancel_requested_at is None

    second = await client.post(f"{url}/end", headers=as_user(ADMIN))
    assert second.status_code == 204, second.text
    await session.refresh(group)
    assert group.cancel_requested_at is not None


async def test_a_join_at_another_effort_is_refused_and_released(
    client, session, users, fake_catalogs
) -> None:
    """The lock reads what resolved: the mismatch names effort and launches nothing."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    high = {**run, "agent_options": {"reasoning_effort": "high"}}
    started = await _start(client, dataset_id, high)
    other = await _other_run(client, session, run)

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range({**other, "agent_options": {"reasoning_effort": "low"}}, 2, 3, "x"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert "reasoning_effort" in refused.json()["detail"]
    cells = await _cells(session, started["campaign_id"])
    assert [cell.ordinal for cell in cells if cell.state != "open"] == [0, 1]
    groups = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroup)
        .where(RunGroup.submitted_by == OTHER)
    )
    assert groups == 0


async def test_a_join_on_another_model_is_refused_before_any_claim(
    client, session, users, fake_catalogs
) -> None:
    """A different model cannot fill this round, so nothing is claimed for it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range({**other, "models": ["openai/gpt-5.5"]}, 2, 3, "x"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert "openai/gpt-5.4-mini" in refused.json()["detail"]
    assert len(await _cells(session, started["campaign_id"])) == 2


async def test_a_join_on_another_version_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """A pick of another release is a mismatch, never silently moved to the lock."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range({**other, "harness_versions": {"codex": "0.155.0"}}, 2, 3, "x"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert "0.156.1" in refused.json()["detail"]


async def test_an_api_key_joins_a_campaign_started_on_a_sign_in(
    client, session, users, fake_catalogs
) -> None:
    """The two routes of one model compare equal, so they fill one campaign."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    sign_in = _oauth_credential(label="codex subscription", default=True)
    session.add(sign_in)
    await session.commit()
    await _listed_codex(
        session,
        str(sign_in.credential_id),
        version="0.159.3",
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )
    started = await _start(
        client,
        dataset_id,
        {
            **run,
            "credential_id": str(sign_in.credential_id),
            "harness_versions": {"codex": "0.155.0"},
        },
    )
    other = await _other_run(client, session, run)

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 2


async def test_a_range_with_nothing_open_says_how_many_are(
    client, session, users, fake_catalogs
) -> None:
    """R9: the refusal carries the number still open."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run, first=0, last=3)
    other = await _other_run(client, session, run)

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 1, 2, "join"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert "2 still open" in refused.json()["detail"]


@pytest.mark.parametrize("status", ["ended", "complete"])
async def test_a_finished_campaign_takes_no_join(
    client, session, users, fake_catalogs, status
) -> None:
    """Only an open campaign claims tasks."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status=status)
    )
    await session.commit()

    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert status in refused.json()["detail"]


@pytest.mark.parametrize(
    ("harness", "model", "expected"),
    [
        ("codex", "openai/gpt-5.4-mini", ("openai", "gpt-5.4-mini")),
        ("codex", "gpt-5.4-mini", ("openai", "gpt-5.4-mini")),
        (
            "antigravity-cli",
            "google/gemini-3.8-flash",
            ("antigravity", "gemini-3.8-flash"),
        ),
        (
            "antigravity-cli",
            "antigravity/gemini-3.8-flash",
            ("antigravity", "gemini-3.8-flash"),
        ),
        ("codex", "deepseek/deepseek-flash", ("deepseek", "deepseek-flash")),
        ("opencode", "deepseek/deepseek-flash", ("deepseek", "deepseek-flash")),
    ],
    ids=(
        "native",
        "bare",
        "earlier-prefix",
        "agy",
        "own-key-gateway",
        "no-provider-row",
    ),
)
def test_a_model_names_one_identity_on_every_route(harness, model, expected) -> None:
    """Fixtures are the shapes launches and stored rows carry on production."""
    assert neutral_model(harness, model) == expected


def test_a_contributor_ref_cannot_link_two_campaigns() -> None:
    """One person keeps one ref on a board and a different one on the next."""
    first, second = uuid4(), uuid4()
    assert contributor_ref(first, USER) == contributor_ref(first, USER)
    assert contributor_ref(first, USER) != contributor_ref(second, USER)
    assert contributor_ref(first, USER) != contributor_ref(first, OTHER)


async def test_a_claim_shows_the_display_name_never_the_email(
    client, session, users, fake_catalogs
) -> None:
    """The cell stores the label the board shows, read from the user's own row."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    await session.execute(
        sa.update(User).where(User.user_id == USER).values(display_name="Ana Ruiz")
    )
    await session.commit()

    started = await _start(client, dataset_id, run)

    [first, _] = await _cells(session, started["campaign_id"])
    assert first.contributor_label == "Ana Ruiz"
    assert first.contributor_ref == contributor_ref(UUID(started["campaign_id"]), USER)


async def test_the_sole_starter_can_end_a_campaign(
    client, session, users, fake_catalogs
) -> None:
    """AE6: ending stops the group's waiting jobs and the campaign takes no more."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)

    ended = await client.post(
        f"/campaigns/{started['campaign_id']}/end", headers=as_user(USER)
    )

    assert ended.status_code == 204, ended.text
    session.expire_all()
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    group = await session.get(RunGroup, UUID(started["group_id"]))
    assert campaign.status == "ended"
    assert campaign.ended_at is not None
    assert group.cancel_requested_at is not None
    waiting = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
        .where(
            RunGroupJob.group_id == group.group_id,
            JobSubmission.cancel_requested_at.is_(None),
        )
    )
    assert waiting == 0


@pytest.mark.parametrize("action", ["end", "give_back"])
async def test_campaign_release_lets_a_started_batch_trial_finish_grading(
    client, session, users, fake_catalogs, action
) -> None:
    """Ending or leaving a campaign cancels waiting jobs and lets grading finish."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    response = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", dataset_id=dataset_id, run_immediately=True),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    started = response.json()
    group_id = UUID(started["group_id"])
    grader, waiting = await session.scalars(
        sa.select(JobSubmission)
        .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
        .where(RunGroupJob.group_id == group_id)
    )
    grader.status = RunStatus.RUNNING
    grader.environment = waiting.environment = "gcpbatch"
    grader.external_ref = GcpBatchHandle(
        job_id=grader.job_id,
        project="project",
        region="us-central1",
        bucket="bucket",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(job_name="agent", state="SUCCEEDED"),
        grader=PhaseRecord(),
    ).model_dump_json()
    await session.commit()

    if action == "end":
        closed = await client.post(
            f"/campaigns/{started['campaign_id']}/end", headers=as_user(USER)
        )
        assert closed.status_code == 204, closed.text
    else:
        closed = await client.post(
            f"/run-groups/{group_id}/cancel", headers=as_user(USER)
        )
        assert closed.status_code == 202, closed.text

    await session.refresh(grader)
    await session.refresh(waiting)
    group = await session.get_one(RunGroup, group_id)
    assert group.cancel_requested_at is not None
    assert waiting.cancel_requested_at is not None
    assert grader.cancel_requested_at is None
    assert grader.batch_grader_cancel_requested_at is None


async def test_nobody_but_an_admin_ends_a_campaign_someone_else_joined(
    client, session, users, fake_catalogs
) -> None:
    """AE6: once it runs, the starter, the joiner and any other user are refused."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}"
    joined = await client.post(
        f"{url}/joins", json=_range(other, 2, 5, "join"), headers=as_user(OTHER)
    )
    assert joined.status_code == 202, joined.text

    by_starter = await client.post(f"{url}/end", headers=as_user(USER))
    by_joiner = await client.post(f"{url}/end", headers=as_user(OTHER))
    by_admin = await client.post(f"{url}/end", headers=as_user(ADMIN))

    assert by_starter.status_code == 403, by_starter.text
    assert by_joiner.status_code == 403, by_joiner.text
    assert by_admin.status_code == 204, by_admin.text


async def test_a_join_that_finished_still_blocks_the_starter(
    client, session, users, fake_catalogs
) -> None:
    """AE6: a contributor whose tasks all came back still counts as having joined."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}"
    joined = await client.post(
        f"{url}/joins", json=_range(other, 2, 5, "join"), headers=as_user(OTHER)
    )
    assert joined.status_code == 202, joined.text
    await session.execute(
        sa.update(CampaignTask)
        .where(CampaignTask.contributor_user_id == OTHER)
        .values(
            state="open",
            contributor_user_id=None,
            contributor_ref=None,
            contributor_label=None,
        )
    )
    await session.commit()

    refused = await client.post(f"{url}/end", headers=as_user(USER))

    assert refused.status_code == 403, refused.text


async def test_the_list_shows_live_campaigns_first(
    client, session, users, fake_catalogs
) -> None:
    """A finished campaign sorts after an open one, and a row carries no user id."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    live = await client.post(
        "/campaigns",
        json=_range(
            {**run, "harness_versions": {"codex": "0.155.0"}},
            2,
            3,
            "second",
            dataset_id=dataset_id,
        ),
        headers=as_user(USER),
    )
    assert live.status_code == 202, live.text
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="ended")
    )
    await session.commit()

    listed = await client.get("/campaigns", headers=as_user(OTHER))

    assert listed.status_code == 200, listed.text
    rows = listed.json()["items"]
    assert rows[0]["benchmark_org"]
    assert [row["campaign_id"] for row in rows] == [
        live.json()["campaign_id"],
        started["campaign_id"],
    ]
    assert "started_by" not in rows[0]


async def test_a_board_read_names_no_user_and_no_join_key(
    client, session, users, fake_catalogs
) -> None:
    """Any signed-in viewer reads the rows, which hold only what the board shows."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)

    tasks = await client.get(
        f"/campaigns/{started['campaign_id']}/tasks", headers=as_user(OTHER)
    )

    assert tasks.status_code == 200, tasks.text
    [row, _] = tasks.json()["items"]
    assert row["ordinal"] == 0
    assert row["contributor_ref"] == contributor_ref(UUID(started["campaign_id"]), USER)
    assert not {"contributor_user_id", "join_key", "group_id"} & set(row)


async def test_a_read_shows_a_viewer_only_their_own_groups(
    client, session, users, fake_catalogs
) -> None:
    """A contributor gets the groups to give tasks back through, nobody else's."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    url = f"/campaigns/{started['campaign_id']}"

    mine = await client.get(url, headers=as_user(USER))
    theirs = await client.get(url, headers=as_user(OTHER))

    assert mine.status_code == theirs.status_code == 200
    assert mine.json()["viewer_group_ids"] == [started["group_id"]]
    assert mine.json()["viewer_can_end"] is True
    assert theirs.json()["viewer_group_ids"] == []
    assert theirs.json()["viewer_can_end"] is False
    assert theirs.json()["setup"]["harness"] == "codex"


async def test_an_unknown_campaign_is_a_404(client, session, users) -> None:
    """Every read and write answers the same for an id that does not exist."""
    url = f"/campaigns/{uuid4()}"

    read = await client.get(url, headers=as_user(USER))
    tasks = await client.get(f"{url}/tasks", headers=as_user(USER))
    ended = await client.post(f"{url}/end", headers=as_user(USER))

    assert read.status_code == tasks.status_code == ended.status_code == 404


async def test_a_join_is_an_ordinary_run_group(
    client, session, users, fake_catalogs
) -> None:
    """The contributor's group reads like any run, with one child per claimed task."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)

    group = await client.get(
        f"/run-groups/{started['group_id']}", headers=as_user(USER)
    )

    assert group.status_code == 200, group.text
    assert len(await _children(session, group)) == 2


async def test_a_board_opens_a_running_task_to_any_signed_in_user(
    client, session, users, fake_catalogs
) -> None:
    """A teammate reads the job and its live stream; the logs stay with the owner."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    stranger = Principal(user_id=OTHER, role=Role.CONTRIBUTOR)

    read = await client.get(f"/jobs/{job_id}", headers=as_user(OTHER))
    logs = await client.get(f"/jobs/{job_id}/logs", headers=as_user(OTHER))

    assert read.status_code == 200, read.text
    assert logs.status_code == 404
    assert (await _may_read_job_stream(session, stranger, job, None, "trial-0"))[0]


async def test_a_board_that_closes_takes_its_job_grant_with_it(
    client, session, users, fake_catalogs
) -> None:
    """A member gone private ends the board, and with it the read of its jobs."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    cell = (await _cells(session, started["campaign_id"]))[0]
    job = await session.get(JobSubmission, cell.job_id)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == cell.task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()
    stranger = Principal(user_id=OTHER, role=Role.CONTRIBUTOR)

    read = await client.get(f"/jobs/{cell.job_id}", headers=as_user(OTHER))

    assert read.status_code == 404
    assert not (await _may_read_job_stream(session, stranger, job, None, "trial-0"))[0]


async def test_a_board_that_closes_takes_no_more_joins(
    client, session, users, fake_catalogs
) -> None:
    """A join passes the board's own read rule, so a hidden campaign answers 404."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=3)
    started = await _start(client, dataset_id, run, last=0)
    [cell] = await _cells(session, started["campaign_id"])
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == cell.task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 1, 1, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 404, joined.text


async def test_a_job_outside_a_campaign_stays_with_its_owner(
    client, session, users, fake_catalogs
) -> None:
    """The board's grant follows the campaign, so a plain public run is not opened."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    cell = (await _cells(session, started["campaign_id"]))[0]
    plain = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=cell.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(plain)
    await session.commit()
    stranger = Principal(user_id=OTHER, role=Role.CONTRIBUTOR)

    read = await client.get(f"/jobs/{plain.job_id}", headers=as_user(OTHER))

    assert read.status_code == 404
    assert not (await _may_read_job_stream(session, stranger, plain, None, "t"))[0]


async def _campaign_row(session, started: dict) -> Campaign:
    """The stored campaign, read fresh."""
    session.expire_all()
    return await session.get(Campaign, UUID(started["campaign_id"]))


async def _aged_anthropic_campaign(client, api_app, session, fake_catalogs, tmp_path):
    """A versioned own-key campaign with a committed, nearly expired public quote."""
    account_requests = []
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    dataset_id, _ = await _bench(client, session, fake_catalogs, count=3)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    now = await database_now(session)
    aged = now - timedelta(hours=23, minutes=50)
    await store_platform_catalog(
        session, "openrouter", _catalog(aged, "anthropic/claude-haiku-5.5")
    )
    await session.commit()
    transactions = []

    class WatchingGateway(_Gateway):
        """Record whether the public lookup preceded the submit transaction."""

        async def list_models(self, credential, freshness):
            """Observe the request's transaction before returning the public list."""
            transactions.append(session.in_transaction())
            return await super().list_models(credential, freshness)

    gateway = WatchingGateway(
        _catalog(now, "anthropic/claude-haiku-5.5", price="0.000007")
    )
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    return SimpleNamespace(
        dataset_id=dataset_id,
        run={
            "targets": [
                {"harness": "codex", "provider_model_id": "anthropic/claude-haiku-5-5"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
            "sandbox": {"provider": "docker"},
        },
        gateway=gateway,
        account_requests=account_requests,
        transactions=transactions,
        now=now,
        aged=aged,
    )


async def test_a_duplicate_own_key_campaign_start_returns_before_pricing(
    client, api_app, session, users, fake_catalogs, tmp_path
) -> None:
    """A visible holder answers a duplicate start without another provider lookup."""
    case = await _aged_anthropic_campaign(
        client, api_app, session, fake_catalogs, tmp_path
    )
    started = await _start(client, case.dataset_id, case.run, last=0)
    public_count = len(case.gateway.asked)
    account_count = len(case.account_requests)
    assert public_count == account_count == 1

    duplicate = await client.post(
        "/campaigns",
        json=_range(case.run, 1, 1, "duplicate", dataset_id=case.dataset_id),
        headers=as_user(USER),
    )

    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["detail"]["campaign_id"] == started["campaign_id"]
    assert len(case.gateway.asked) == public_count
    assert len(case.account_requests) == account_count


@pytest.mark.parametrize(
    ("catalog_state", "provider_available"),
    [
        pytest.param("fresh", True, id="fresh"),
        pytest.param("expired", True, id="expired-provider-available"),
        pytest.param("expired", False, id="expired-provider-unavailable"),
        pytest.param("missing", True, id="missing-provider-available"),
        pytest.param("missing", False, id="missing-provider-unavailable"),
    ],
)
async def test_a_fully_claimed_range_needs_no_own_key_pricing(
    client,
    api_app,
    session,
    users,
    fake_catalogs,
    tmp_path,
    catalog_state: str,
    provider_available: bool,
) -> None:
    """An occupied range refuses before a cold catalog refresh or key listing."""
    case = await _aged_anthropic_campaign(
        client, api_app, session, fake_catalogs, tmp_path
    )
    started = await _start(client, case.dataset_id, case.run, last=0)
    public_count = len(case.gateway.asked)
    account_count = len(case.account_requests)
    assert public_count == account_count == 1
    if catalog_state == "missing":
        await session.execute(
            sa.delete(PlatformCatalog).where(
                PlatformCatalog.provider_id == "openrouter"
            )
        )
    elif catalog_state == "expired":
        expired_at = (
            (await database_now(session)) - PRICE_MAX_AGE - timedelta(seconds=1)
        )
        await session.execute(
            sa.update(PlatformCatalog)
            .where(PlatformCatalog.provider_id == "openrouter")
            .values(observed_at=expired_at)
        )
    else:
        stored = await session.get(PlatformCatalog, "openrouter")
        assert stored is not None
        assert cheaperinference_price_is_fresh(
            stored.observed_at, now=await database_now(session)
        )
    if not provider_available:
        case.gateway.catalog = unavailable_catalog(
            MODEL_PROVIDERS["openrouter"],
            "openrouter",
            CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
        )
    await session.commit()

    campaign_id = UUID(started["campaign_id"])
    before = await _campaign_launch_state(session, campaign_id)

    with statement_log(session) as statements:
        refused = []
        for key in ("occupied-range-first", "occupied-range-second"):
            refused.append(
                await client.post(
                    f"/campaigns/{started['campaign_id']}/joins",
                    json=_range(case.run, 0, 0, key),
                    headers=as_user(USER),
                )
            )

    assert [response.status_code for response in refused] == [409, 409]
    assert [response.json()["detail"] for response in refused] == [
        "no open task in this range; 2 still open",
        "no open task in this range; 2 still open",
    ]
    provider_call_deltas = (
        len(case.gateway.asked) - public_count,
        len(case.account_requests) - account_count,
    )
    assert provider_call_deltas == (0, 0), (
        f"unexpected public/account listing calls after start: {provider_call_deltas}"
    )
    sql = [statement.lower().lstrip() for statement in statements]
    launch_writes = [
        statement
        for statement in sql
        if statement.startswith(CAMPAIGN_LAUNCH_WRITE_PREFIXES)
    ]
    assert launch_writes == []
    assert await _campaign_launch_state(session, campaign_id) == before


async def test_a_cold_open_join_refreshes_before_claim_and_replay_keeps_its_quote(
    client, api_app, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """A valid cold join refreshes before claim; its replay keeps the first quote."""
    case = await _aged_anthropic_campaign(
        client, api_app, session, fake_catalogs, tmp_path
    )
    started_response = await client.post(
        "/campaigns",
        json=_range(
            case.run,
            0,
            0,
            "immediate-start",
            dataset_id=case.dataset_id,
            run_immediately=True,
        ),
        headers=as_user(USER),
    )
    assert started_response.status_code == 202, started_response.text
    started = started_response.json()
    assert (await _campaign_row(session, started)).status == "open"
    assert len(case.gateway.asked) == 0
    assert len(case.account_requests) == 1

    from ge_api.services.jobs import ModelAdmission

    preflight_results = []
    original_prime = ModelAdmission.prime

    async def observe_prime(self, *args, **kwargs):
        """Count the join's can-price check without changing its result."""
        before_own_key_read = kwargs.get("before_own_key_read")
        if before_own_key_read is not None:

            async def observed_check():
                """Record the eligibility result and return it to the primer."""
                result = await before_own_key_read()
                preflight_results.append(result)
                return result

            kwargs["before_own_key_read"] = observed_check
        return await original_prime(self, *args, **kwargs)

    monkeypatch.setattr(ModelAdmission, "prime", observe_prime)

    await session.execute(
        sa.delete(PlatformCatalog).where(PlatformCatalog.provider_id == "openrouter")
    )
    await session.commit()
    join_url = f"/campaigns/{started['campaign_id']}/joins"
    join_body = _range(case.run, 1, 1, "cold-open-join")
    with statement_log(session) as statements:
        joined = await client.post(join_url, json=join_body, headers=as_user(USER))

    assert joined.status_code == 202, joined.text
    assert len(case.gateway.asked) == 1
    assert len(case.account_requests) == 2
    assert case.transactions == [False]
    assert preflight_results == [True]
    sql = [statement.lower().lstrip() for statement in statements]
    refresh = next(
        i
        for i, statement in enumerate(sql)
        if statement.startswith(
            ("insert into platform_catalogs", "update platform_catalogs")
        )
    )
    claim = next(
        i
        for i, statement in enumerate(sql)
        if statement.startswith("insert into campaign_tasks")
    )
    assert refresh < claim

    campaign_id = UUID(started["campaign_id"])
    joined_group_id = UUID(joined.json()["group_id"])
    cells = await _cells(session, campaign_id)
    assert len(cells) == 2
    joined_cell = next(cell for cell in cells if cell.group_id == joined_group_id)
    assert joined_cell.job_id is not None
    joined_job_id = joined_cell.job_id
    route = await session.get(JobGatewayRoute, joined_job_id)
    job = await session.get(JobSubmission, joined_job_id)
    assert route is not None and job is not None
    original_quote = (
        route.catalog_observed_at,
        route.input_cost_per_token,
        route.output_cost_per_token,
        route.cache_read_input_token_cost,
        route.cache_creation_input_token_cost,
        job.estimated_usd,
    )

    before_replay = await _campaign_launch_state(session, campaign_id)
    await session.execute(
        sa.delete(PlatformCatalog).where(PlatformCatalog.provider_id == "openrouter")
    )
    await session.commit()
    public_count = len(case.gateway.asked)
    account_count = len(case.account_requests)
    with statement_log(session) as replay_statements:
        replayed = await client.post(
            join_url,
            json=_range(case.run, 2, 2, "cold-open-join"),
            headers=as_user(USER),
        )

    assert replayed.status_code == 202, replayed.text
    assert replayed.json() == joined.json()
    assert len(case.gateway.asked) == public_count + 1
    assert len(case.account_requests) == account_count
    assert case.transactions == [False, False]
    assert preflight_results == [True]
    replay_sql = [statement.lower().lstrip() for statement in replay_statements]
    replay_writes = [
        statement
        for statement in replay_sql
        if statement.startswith(CAMPAIGN_LAUNCH_WRITE_PREFIXES)
    ]
    assert replay_writes == []
    assert await _campaign_launch_state(session, campaign_id) == before_replay
    session.expire_all()
    replayed_route = await session.get(JobGatewayRoute, joined_job_id)
    replayed_job = await session.get(JobSubmission, joined_job_id)
    assert replayed_route is not None and replayed_job is not None
    assert (
        replayed_route.catalog_observed_at,
        replayed_route.input_cost_per_token,
        replayed_route.output_cost_per_token,
        replayed_route.cache_read_input_token_cost,
        replayed_route.cache_creation_input_token_cost,
        replayed_job.estimated_usd,
    ) == original_quote


async def test_a_legacy_held_pledge_replays_its_campaign_group(
    client, api_app, session, users, fake_catalogs, tmp_path
) -> None:
    """A legacy held budget without trial_count replays without rewriting it."""
    case = await _aged_anthropic_campaign(
        client, api_app, session, fake_catalogs, tmp_path
    )
    started = await _start(client, case.dataset_id, case.run, last=0)
    join_url = f"/campaigns/{started['campaign_id']}/joins"
    body = _range(case.run, 1, 1, "legacy-held-join")
    joined = await client.post(join_url, json=body, headers=as_user(USER))
    assert joined.status_code == 202, joined.text
    cells = await _cells(session, started["campaign_id"])
    cell = next(
        cell for cell in cells if str(cell.group_id) == joined.json()["group_id"]
    )
    job_id = cell.job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    config = dict(job.harbor_job_config)
    budget = dict(config[OWN_KEY_BUDGET_CONFIG_KEY])
    budget.pop("trial_count")
    config[OWN_KEY_BUDGET_CONFIG_KEY] = budget
    job.harbor_job_config = config
    await session.commit()

    replay = await client.post(join_url, json=body, headers=as_user(USER))

    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == joined.json()["group_id"]
    session.expire_all()
    stored = await session.get(JobSubmission, job_id)
    assert stored is not None
    assert stored.harbor_job_config[OWN_KEY_BUDGET_CONFIG_KEY] == budget


async def test_held_own_key_campaign_pledges_refresh_before_waiting_twenty_minutes(
    client, api_app, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """Held starts and joins get a new quote before writing, so a later fire admits
    their jobs even after the stored quote they found would have expired."""
    api_app.state.api_settings = get_api_settings().model_copy(
        update={
            "job_estimated_tokens_per_trial": 120_000,
            "job_blended_usd_per_million_tokens": 8.0,
        }
    )
    case = await _aged_anthropic_campaign(
        client, api_app, session, fake_catalogs, tmp_path
    )
    started = await _start(client, case.dataset_id, case.run, last=0)
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("filling", None)
    assert len(case.gateway.asked) == 1
    assert case.transactions == [False]

    # A second pledge independently encounters the same still-valid aged quote.
    await session.execute(
        sa.update(PlatformCatalog)
        .where(PlatformCatalog.provider_id == "openrouter")
        .values(observed_at=case.aged)
    )
    await session.commit()
    join_url = f"/campaigns/{started['campaign_id']}/joins"
    join_body = _range(case.run, 1, 1, "held-join")
    headers = as_user(USER)
    joined = await client.post(join_url, json=join_body, headers=headers)
    assert joined.status_code == 202, joined.text
    replayed = await client.post(join_url, json=join_body, headers=headers)
    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["group_id"] == joined.json()["group_id"]
    assert len(case.gateway.asked) == 2
    assert case.transactions == [False, False]
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("filling", None)
    cells = await _cells(session, started["campaign_id"])
    job_ids = [cell.job_id for cell in cells]
    assert len(job_ids) == 2
    held = await session.scalars(
        sa.select(JobSubmission).where(
            JobSubmission.job_id.in_(job_ids), held_from_admission()
        )
    )
    held_jobs = list(held)
    assert {job.job_id for job in held_jobs} == set(job_ids)
    budget = {
        "base_estimated_usd": 0.96,
        "estimated_tokens": 120_000,
        "additional_estimated_usd": 0.0,
        "trial_count": 1,
    }
    assert all(
        job.harbor_job_config[OWN_KEY_BUDGET_CONFIG_KEY] == budget for job in held_jobs
    )
    assert all(job.estimated_usd == pytest.approx(1.68) for job in held_jobs)
    routes = list(
        await session.scalars(
            sa.select(JobGatewayRoute).where(JobGatewayRoute.job_id.in_(job_ids))
        )
    )
    assert len(routes) == 2
    assert all(route.catalog_observed_at >= case.now for route in routes)
    assert all(route.input_cost_per_token == 0.000007 for route in routes)
    fire_at = case.now + timedelta(minutes=20)
    assert cheaperinference_price_is_fresh(case.aged, now=case.now)
    assert not cheaperinference_price_is_fresh(case.aged, now=fire_at)
    assert all(
        cheaperinference_price_is_fresh(route.catalog_observed_at, now=fire_at)
        for route in routes
    )

    class FireClock(datetime):
        """The campaign's fire occurs twenty minutes after the pledges."""

        @classmethod
        def now(cls, tz=None):
            """Advance the fire without changing stored price evidence."""
            return fire_at

    monkeypatch.setattr(campaign_cells, "datetime", FireClock)
    await session.execute(
        sa.update(PlatformCatalog)
        .where(PlatformCatalog.provider_id == "openrouter")
        .values(observed_at=case.aged)
    )
    await session.commit()
    final_pledge = _range(case.run, 2, 2, "fire")
    case.gateway.catalog = unavailable_catalog(
        MODEL_PROVIDERS["openrouter"],
        "openrouter",
        CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
    )
    refused = await client.post(join_url, json=final_pledge, headers=headers)
    assert refused.status_code == 409, refused.text
    assert case.transactions == [False, False, False]
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at, campaign.claimed_count) == (
        "filling",
        None,
        2,
    )

    case.gateway.catalog = _catalog(
        await database_now(session), "anthropic/claude-haiku-5.5", price="0.000011"
    )
    with statement_log(session) as statements:
        last = await client.post(join_url, json=final_pledge, headers=headers)
    assert last.status_code == 202, last.text
    assert case.transactions == [False, False, False, False]
    sql = [statement.lower().lstrip() for statement in statements]
    refresh = next(
        i
        for i, statement in enumerate(sql)
        if statement.startswith(
            ("insert into platform_catalogs", "update platform_catalogs")
        )
    )
    claim = next(
        i
        for i, statement in enumerate(sql)
        if statement.startswith("insert into campaign_tasks")
    )
    assert refresh < claim
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("open", fire_at)
    assert campaign.claimed_count == campaign.task_total == 3
    final_cell = (await _cells(session, started["campaign_id"]))[-1]
    assert final_cell.job_id is not None
    final_route = await session.get(JobGatewayRoute, final_cell.job_id)
    assert final_route is not None and final_route.input_cost_per_token == 0.000011
    assert not list(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id.in_(job_ids), held_from_admission()
            )
        )
    )


async def test_immediate_own_key_campaign_start_and_join_keep_the_aged_quote(
    client, api_app, session, users, fake_catalogs, tmp_path
) -> None:
    """A fired campaign's start and join borrow a valid stored quote without a read."""
    case = await _aged_anthropic_campaign(
        client, api_app, session, fake_catalogs, tmp_path
    )
    started = await client.post(
        "/campaigns",
        json=_range(
            case.run,
            0,
            0,
            "immediate",
            dataset_id=case.dataset_id,
            run_immediately=True,
        ),
        headers=as_user(USER),
    )
    assert started.status_code == 202, started.text
    started = started.json()
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(case.run, 1, 1, "immediate-join"),
        headers=as_user(USER),
    )
    assert joined.status_code == 202, joined.text
    campaign = await _campaign_row(session, started)
    assert campaign.status == "open" and campaign.fired_at is not None
    assert case.gateway.asked == []
    cells = await _cells(session, started["campaign_id"])
    routes = list(
        await session.scalars(
            sa.select(JobGatewayRoute).where(
                JobGatewayRoute.job_id.in_([cell.job_id for cell in cells])
            )
        )
    )
    assert len(routes) == 2
    assert {route.catalog_observed_at for route in routes} == {case.aged}
    assert all(route.input_cost_per_token == 0.000002 for route in routes)


async def test_the_pledge_that_fills_the_benchmark_fires_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """Pledges wait while the campaign fills; the one taking the last task fires it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"

    partial = await client.post(
        url, json=_range(other, 2, 3, "part"), headers=as_user(OTHER)
    )

    assert partial.status_code == 202, partial.text
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("filling", None)

    last = await client.post(
        url, json=_range(other, 4, 5, "last"), headers=as_user(OTHER)
    )

    assert last.status_code == 202, last.text
    campaign = await _campaign_row(session, started)
    assert campaign.status == "open"
    assert campaign.fired_at is not None
    assert campaign.claimed_count == campaign.task_total == 6


async def test_claims_whose_launch_has_not_bound_do_not_fire_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A join commits its claims before it launches; until they bind, that launch can
    still be refused and reopen them, so the campaign keeps filling."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    campaign_id = UUID(started["campaign_id"])
    pending = await session.execute(
        sa.select(
            CanonicalDatasetTask.task_id,
            CanonicalDatasetTask.ordinal,
            CanonicalDatasetTask.harbor_name,
        ).where(
            CanonicalDatasetTask.dataset_id == UUID(str(dataset_id)),
            CanonicalDatasetTask.ordinal.between(2, 3),
        )
    )
    session.add_all(
        CampaignTask(
            campaign_id=campaign_id,
            task_id=task_id,
            ordinal=ordinal,
            task_name=name,
            state="claimed",
            contributor_user_id=ADMIN,
            contributor_ref="admin-ref",
            contributor_label="Admin",
            join_key="mid-launch",
            claimed_at=datetime.now(UTC),
        )
        for task_id, ordinal, name in pending
    )
    await session.commit()

    last = await client.post(
        f"/campaigns/{campaign_id}/joins",
        json=_range(await _other_run(client, session, run), 4, 5, "last"),
        headers=as_user(OTHER),
    )

    assert last.status_code == 202, last.text
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("filling", None)
    assert campaign.claimed_count == campaign.task_total == 6


async def test_a_pledge_given_back_while_filling_does_not_fire_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A given-back group's cells stay claimed until the worker cancels its jobs; the
    join that covers the rest must not fire a campaign with that hole in it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"
    middle = await client.post(
        url, json=_range(other, 2, 3, "middle"), headers=as_user(OTHER)
    )
    assert middle.status_code == 202, middle.text

    back = await client.post(
        f"/run-groups/{started['group_id']}/cancel", headers=as_user(USER)
    )
    assert back.status_code == 202, back.text
    last = await client.post(
        url, json=_range(other, 4, 5, "last"), headers=as_user(OTHER)
    )

    assert last.status_code == 202, last.text
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("filling", None)


async def test_a_start_that_takes_every_task_fires_at_once(
    client, session, users, fake_catalogs
) -> None:
    """Nothing is left to pledge, so the starter's range runs as it starts."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=2)

    started = await _start(client, dataset_id, run, first=0, last=1)

    campaign = await _campaign_row(session, started)
    assert campaign.status == "open"
    assert campaign.fired_at is not None


async def test_a_fired_campaign_never_goes_back_to_filling(
    client, session, users, fake_catalogs
) -> None:
    """A task that comes back after the fire is joined and launched at once."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=2)
    started = await _start(client, dataset_id, run, first=0, last=1)
    fired_at = (await _campaign_row(session, started)).fired_at
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == UUID(started["campaign_id"]),
            CampaignTask.ordinal == 1,
        )
        .values(
            state="open",
            contributor_user_id=None,
            contributor_ref=None,
            contributor_label=None,
            group_id=None,
            job_id=None,
        )
    )
    await session.commit()

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 1, 1, "back"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("open", fired_at)


async def test_the_starter_cancels_a_filling_campaign_others_pledged_to(
    client, session, users, fake_catalogs
) -> None:
    """Nothing has run while it fills, so the starter may call it off for everyone."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    url = f"/campaigns/{started['campaign_id']}"
    joined = await client.post(
        f"{url}/joins",
        json=_range(await _other_run(client, session, run), 2, 3, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    read = await client.get(url, headers=as_user(USER))
    assert read.json()["viewer_can_end"] is True
    by_joiner = await client.post(f"{url}/end", headers=as_user(OTHER))
    assert by_joiner.status_code == 403, by_joiner.text

    ended = await client.post(f"{url}/end", headers=as_user(USER))

    assert ended.status_code == 204, ended.text
    campaign = await _campaign_row(session, started)
    assert (campaign.status, campaign.fired_at) == ("ended", None)
    groups = await session.scalars(
        sa.select(RunGroup.cancel_requested_at).where(
            RunGroup.campaign_id == campaign.campaign_id
        )
    )
    assert all(at is not None for at in groups)


async def test_the_list_shows_filling_then_running_then_history(
    client, session, users, fake_catalogs
) -> None:
    """The landing list puts what still needs pledges first, and history last."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    running = await _start(client, dataset_id, run)
    filling = await client.post(
        "/campaigns",
        json=_range(
            {**run, "harness_versions": {"codex": "0.155.0"}},
            2,
            3,
            "second",
            dataset_id=dataset_id,
        ),
        headers=as_user(USER),
    )
    assert filling.status_code == 202, filling.text
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(running["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    finished = Campaign(
        dataset_id=dataset_id,
        started_by=USER,
        status="complete",
        setup={},
        harness="codex",
        harness_version="0.154.0",
        provider="openai",
        model="gpt-5.4-mini",
        task_total=6,
        fired_at=sa.func.now(),
        completed_at=sa.func.now(),
    )
    session.add(finished)
    await session.commit()

    listed = await client.get("/campaigns", headers=as_user(OTHER))

    assert listed.status_code == 200, listed.text
    assert [row["campaign_id"] for row in listed.json()["items"]] == [
        filling.json()["campaign_id"],
        running["campaign_id"],
        str(finished.campaign_id),
    ]


async def test_the_list_puts_the_newest_added_campaign_first(
    client, session, users, fake_catalogs
) -> None:
    """History puts the newest-added first, though an older campaign finished later."""
    dataset_id, _ = await _bench(client, session, fake_catalogs)
    now = datetime.now(UTC)
    setup = {
        "dataset_id": dataset_id,
        "started_by": USER,
        "setup": {},
        "harness": "codex",
        "provider": "openai",
        "model": "gpt-5.4-mini",
        "task_total": 6,
    }
    older = Campaign(
        **setup,
        status="complete",
        harness_version="0.154.0",
        created_at=now - timedelta(days=2),
        fired_at=now - timedelta(days=2),
        completed_at=now,
    )
    newer = Campaign(
        **setup,
        status="ended",
        harness_version="0.155.0",
        created_at=now - timedelta(days=1),
        fired_at=now - timedelta(days=1),
        ended_at=now - timedelta(hours=12),
    )
    session.add_all([older, newer])
    await session.commit()

    listed = await client.get("/campaigns", headers=as_user(OTHER))

    assert listed.status_code == 200, listed.text
    assert [row["campaign_id"] for row in listed.json()["items"]] == [
        str(newer.campaign_id),
        str(older.campaign_id),
    ]


async def test_a_start_claims_at_most_the_tasks_it_asks_for(
    client, session, users, fake_catalogs
) -> None:
    """A start's `max_tasks` caps its claims, so a converter can leave tasks open."""
    dataset_id, run = await _bench(client, session, fake_catalogs)

    started = await client.post(
        "/campaigns",
        json=_range(run, 0, 5, "start", dataset_id=dataset_id, max_tasks=2),
        headers=as_user(USER),
    )

    assert started.status_code == 202, started.text
    assert started.json()["claimed"] == 2
    assert [
        cell.state for cell in await _cells(session, started.json()["campaign_id"])
    ] == [
        "claimed",
        "claimed",
    ]
