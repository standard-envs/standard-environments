"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import sqlalchemy as sa
import test_z_harbor_dataset_concurrency as concurrency
from dataset_reads_api_support import CURATOR, _member, _publication
from run_groups_api_support import (
    USER,
    _versioned_codex_launch,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_jobs_api import _with_anthropic_byok, _with_gateway_registry
from test_platform_catalogs import _catalog, _Gateway
from test_round_completion_api import OTHER, _own_api_key

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    Contributor,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    User,
    UserCredential,
)
from ge_api.services.campaigns import (
    CampaignSource,
    _Join,
)
from ge_api.services.platform_catalogs import (
    StoredPlatformCatalog,
    store_platform_catalog,
)
from ge_api.testing import as_user, worker_sessions
from ge_core.adapters.model_catalogs import GatewayCatalogSource
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role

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
