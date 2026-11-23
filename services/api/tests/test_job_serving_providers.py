"""Serving-provider totals: a replay replaces them, and a job delete removes them."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from ge_api.db.tables import (
    Job,
    JobGatewayRoute,
    JobServingProvider,
    JobSubmission,
    Trial,
)
from ge_api.services.job_serving_providers import (
    cache_share_by_provider,
    record_job_serving_providers,
    record_trial_serving_providers,
)
from ge_api.testing import API_ROOT, temporary_migrated_database
from ge_core.harbor.trajectory_metrics import MAX_METRIC_COUNT
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayUsage, ProviderUsage
from ge_core.ports.runner import RunStatus

MODEL = "openrouter/deepseek/deepseek-v4-flash"
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261107_job_serving_providers.py"
)


def test_the_serving_provider_migration_follows_the_head_and_cascades() -> None:
    """The migration is the next head and deletes its rows with the job."""
    text = Path(MIGRATION).read_text()
    assert 'revision = "b7c41e8a2d90"' in text
    assert 'down_revision = "a8d41f6c0e92"' in text
    assert "job_serving_providers" in text
    assert 'ondelete="CASCADE"' in text
    assert '"job_submissions.job_id"' in text


def test_the_calls_only_downgrade_keeps_measured_rows(database_url: str) -> None:
    """Downgrading past the calls-only migration deletes only rows with null prompt
    tokens; a measured row survives unchanged and prompt_tokens is required again."""
    with temporary_migrated_database(database_url, purpose="calls-only") as url:
        sync_url = url.replace("+asyncpg", "+psycopg")
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        engine = sa.create_engine(sync_url)
        job_id = uuid4()
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, status, harbor_job_config) "
                    "VALUES (:job_id, 'succeeded', '{}'::jsonb)"
                ),
                {"job_id": job_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO job_serving_providers (job_id, model, provider, "
                    "calls, prompt_tokens, cached_tokens, cache_write_tokens) VALUES "
                    "(:job_id, :model, 'Wafer', 2, 10000, 9600, 0), "
                    "(:job_id, :model, 'DeepInfra', 3, NULL, NULL, NULL)"
                ),
                {"job_id": job_id, "model": MODEL},
            )

        # Review finding shown invalid: later migrations' downgrades run here, as in the
        # taxonomy and round-trip tests, and a broken one fails those too. The target is
        # the calls-only migration's parent, so a later head cannot absorb the step.
        command.downgrade(config, "8c3e5a17d924")
        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    "SELECT provider, calls, prompt_tokens, cached_tokens, "
                    "cache_write_tokens FROM job_serving_providers"
                )
            ).all()
            nullable = connection.scalar(
                sa.text(
                    "SELECT is_nullable FROM information_schema.columns WHERE "
                    "table_name = 'job_serving_providers' "
                    "AND column_name = 'prompt_tokens'"
                )
            )
        engine.dispose()

        assert [tuple(row) for row in rows] == [("Wafer", 2, 10000, 9600, 0)]
        assert nullable == "NO"


def _usage(*providers: ProviderUsage) -> GatewayUsage:
    """Gateway usage whose provider groups are exactly `providers`."""
    return GatewayUsage(
        requests=sum(item.calls for item in providers),
        prompt_tokens=sum(item.prompt_tokens for item in providers),
        completion_tokens=0,
        spend_usd=0.0,
        providers=providers,
    )


async def _job(session) -> Job:
    """A settled job row the serving-provider totals can reference."""
    submission = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(submission)
    await session.flush()
    job = Job(job_id=submission.job_id, harbor_payload={})
    session.add(job)
    await session.flush()
    return job


async def _rows(session, job_id):
    """This job's serving-provider rows, ordered by provider."""
    return (
        await session.scalars(
            sa.select(JobServingProvider)
            .where(JobServingProvider.job_id == job_id)
            .order_by(JobServingProvider.provider)
            .execution_options(populate_existing=True)
        )
    ).all()


async def test_job_serving_providers_upsert_is_idempotent_on_replay(
    session, users
) -> None:
    """Writing the same totals again does not add them; a later total replaces them."""
    job = await _job(session)
    usage = _usage(
        ProviderUsage(
            MODEL,
            "Wafer",
            calls=2,
            prompt_tokens=10000,
            cached_tokens=9600,
            cache_write_tokens=0,
        )
    )

    await record_job_serving_providers(session, job.job_id, usage)
    await record_job_serving_providers(session, job.job_id, usage)
    stored = await _rows(session, job.job_id)

    assert len(stored) == 1
    assert (stored[0].calls, stored[0].prompt_tokens, stored[0].cached_tokens) == (
        2,
        10000,
        9600,
    )

    await record_job_serving_providers(
        session,
        job.job_id,
        _usage(
            ProviderUsage(
                MODEL,
                "Wafer",
                calls=3,
                prompt_tokens=15000,
                cached_tokens=14000,
                cache_write_tokens=10,
            )
        ),
    )
    replaced = await _rows(session, job.job_id)

    assert len(replaced) == 1
    assert (
        replaced[0].calls,
        replaced[0].prompt_tokens,
        replaced[0].cached_tokens,
        replaced[0].cache_write_tokens,
    ) == (3, 15000, 14000, 10)


async def test_an_empty_spend_read_leaves_stored_provider_rows(session, users) -> None:
    """A missing or empty provider list does not delete totals already stored."""
    job = await _job(session)
    await record_job_serving_providers(
        session,
        job.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 2, 10000, 9600, 0)),
    )

    await record_job_serving_providers(session, job.job_id, None)
    await record_job_serving_providers(session, job.job_id, _usage())
    stored = await _rows(session, job.job_id)

    assert len(stored) == 1
    assert (stored[0].provider, stored[0].calls, stored[0].prompt_tokens) == (
        "Wafer",
        2,
        10000,
    )


async def test_job_delete_removes_its_serving_provider_rows(session, users) -> None:
    """Deleting the submission deletes the provider totals that reference it."""
    job = await _job(session)
    await record_job_serving_providers(
        session,
        job.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 1, 5000, 4800, 0)),
    )
    assert await _rows(session, job.job_id)

    submission = await session.get(JobSubmission, job.job_id)
    await session.delete(submission)
    await session.flush()

    assert await _rows(session, job.job_id) == []


async def test_cache_share_by_provider_returns_read_share_per_provider(
    session, users
) -> None:
    """Read share is cache reads over prompt tokens, else unknown."""
    job = await _job(session)
    other = await _job(session)
    await record_job_serving_providers(
        session,
        job.job_id,
        _usage(
            ProviderUsage(MODEL, "Wafer", 2, 10000, 9600, 0),
            ProviderUsage(MODEL, "DeepInfra", 1, 100, None, 10),
        ),
    )
    await record_job_serving_providers(
        session,
        other.job_id,
        _usage(ProviderUsage(MODEL, "Other", 9, 9000, 9000, 0)),
    )

    shares = await cache_share_by_provider(session, job_ids=[job.job_id])

    assert [(item.provider, item.calls, item.read_share) for item in shares] == [
        ("DeepInfra", 1, None),
        ("Wafer", 2, 9600 / 10000),
    ]
    assert shares[1].cached_tokens == 9600
    assert shares[0].cache_write_tokens == 10
    assert await cache_share_by_provider(session, job_ids=[]) == ()


async def test_cache_share_sums_one_provider_across_jobs_and_unknown_stays_unknown(
    session, users
) -> None:
    """Two jobs on one provider add; one unknown cache count makes the total unknown."""
    first = await _job(session)
    second = await _job(session)
    await record_job_serving_providers(
        session,
        first.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 2, 10000, 9600, 0)),
    )
    await record_job_serving_providers(
        session,
        second.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 3, 5000, 4000, 1)),
    )

    summed = await cache_share_by_provider(
        session, job_ids=[first.job_id, second.job_id]
    )

    assert len(summed) == 1
    assert (
        summed[0].calls,
        summed[0].prompt_tokens,
        summed[0].cached_tokens,
        summed[0].cache_write_tokens,
        summed[0].read_share,
    ) == (5, 15000, 13600, 1, 13600 / 15000)

    await record_job_serving_providers(
        session,
        second.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 3, 5000, None, 1)),
    )
    unknown = await cache_share_by_provider(
        session, job_ids=[first.job_id, second.job_id]
    )

    assert unknown[0].cached_tokens is None
    assert unknown[0].read_share is None
    assert unknown[0].calls == 5


def _direct_trial(job_id: UUID, served_by_calls: Any = None) -> Trial:
    """A direct-lane trial row as ingest stores it, with the port's metadata."""
    trial_id = uuid4()
    metadata: dict[str, Any] = {"port_identity": "atlas-direct-harbor"}
    if served_by_calls is not None:
        metadata["served_by_calls"] = served_by_calls
    return Trial(
        trial_id=trial_id,
        job_id=job_id,
        trial_name=f"trial-{trial_id.hex[:6]}",
        task_name="atlas/widget",
        agent_name="atlas",
        model_name="deepseek/deepseek-v4-flash",
        model_provider="openrouter",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "id": str(trial_id),
            "agent_info": {
                "name": "atlas",
                "version": "1.0.0",
                "model_info": {
                    "name": "deepseek/deepseek-v4-flash",
                    "provider": "openrouter",
                },
            },
            "agent_result": {
                "n_input_tokens": 1200,
                "n_output_tokens": 300,
                "metadata": metadata,
            },
        },
    )


def _tokens(row: JobServingProvider) -> tuple[Any, ...]:
    """A row's calls and token columns, in table order."""
    return (row.calls, row.prompt_tokens, row.cached_tokens, row.cache_write_tokens)


async def test_trial_counts_record_calls_only_rows_per_provider(session, users) -> None:
    """Trial counts add per provider with null tokens; bad or absent ones add 0."""
    job = await _job(session)
    session.add_all(
        [
            _direct_trial(job.job_id, {"Wafer": 2, "DeepInfra": 1}),
            _direct_trial(job.job_id, {"Wafer": 3}),
            _direct_trial(job.job_id),
            _direct_trial(job.job_id, {"Wafer": -4}),
        ]
    )
    await session.flush()

    await record_trial_serving_providers(session, job.job_id)
    stored = await _rows(session, job.job_id)

    assert [(row.model, row.provider) for row in stored] == [
        (MODEL, "DeepInfra"),
        (MODEL, "Wafer"),
    ]
    assert [_tokens(row) for row in stored] == [
        (1, None, None, None),
        (5, None, None, None),
    ]


async def test_trial_counts_replay_does_not_double_count(session, users) -> None:
    """Recording the same trials again writes the same totals, not twice them."""
    job = await _job(session)
    session.add(_direct_trial(job.job_id, {"Wafer": 2}))
    await session.flush()

    await record_trial_serving_providers(session, job.job_id)
    await record_trial_serving_providers(session, job.job_id)
    stored = await _rows(session, job.job_id)

    assert [_tokens(row) for row in stored] == [(2, None, None, None)]


async def test_a_trial_count_total_past_bigint_is_dropped(session, users) -> None:
    """Two counts at the per-trial cap sum past the column's range: that total is
    dropped and the job's other totals are stored."""
    job = await _job(session)
    session.add_all(
        [
            _direct_trial(job.job_id, {"Wafer": MAX_METRIC_COUNT, "DeepInfra": 1}),
            _direct_trial(job.job_id, {"Wafer": 1}),
        ]
    )
    await session.flush()

    await record_trial_serving_providers(session, job.job_id)
    stored = await _rows(session, job.job_id)

    assert [(row.provider, _tokens(row)) for row in stored] == [
        ("DeepInfra", (1, None, None, None))
    ]


async def test_a_trial_count_total_at_the_bigint_max_is_kept(session, users) -> None:
    """Counts summing to exactly the column's largest value are stored."""
    job = await _job(session)
    session.add_all(
        [
            _direct_trial(job.job_id, {"Wafer": MAX_METRIC_COUNT - 1}),
            _direct_trial(job.job_id, {"Wafer": 1}),
        ]
    )
    await session.flush()

    await record_trial_serving_providers(session, job.job_id)
    stored = await _rows(session, job.job_id)

    assert [(row.provider, _tokens(row)) for row in stored] == [
        ("Wafer", (MAX_METRIC_COUNT, None, None, None))
    ]


async def test_a_calls_only_row_keeps_gateway_measured_tokens(session, users) -> None:
    """A trial count for a key the gateway measured changes nothing on that row."""
    job = await _job(session)
    await record_job_serving_providers(
        session,
        job.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 2, 10000, 9600, 0)),
    )
    session.add(_direct_trial(job.job_id, {"Wafer": 5}))
    await session.flush()

    await record_trial_serving_providers(session, job.job_id)
    stored = await _rows(session, job.job_id)

    assert [_tokens(row) for row in stored] == [(2, 10000, 9600, 0)]


async def test_a_gateway_row_fills_a_calls_only_row(session, users) -> None:
    """A gateway total replaces a calls-only row and fills its token columns."""
    job = await _job(session)
    session.add(_direct_trial(job.job_id, {"Wafer": 5}))
    await session.flush()
    await record_trial_serving_providers(session, job.job_id)

    await record_job_serving_providers(
        session,
        job.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 2, 10000, 9600, 0)),
    )
    stored = await _rows(session, job.job_id)

    assert [_tokens(row) for row in stored] == [(2, 10000, 9600, 0)]


async def test_trial_counts_are_not_recorded_for_a_gateway_routed_job(
    session, users
) -> None:
    """A job on a gateway route takes its rows from the gateway's own log only."""
    job = await _job(session)
    session.add(
        JobGatewayRoute(
            job_id=job.job_id,
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{job.job_id}",
            model=MODEL,
            protocol="openai_compatible",
            secret_ref=f"secret://gateway/{job.job_id}",
        )
    )
    session.add(_direct_trial(job.job_id, {"Wafer": 5}))
    await session.flush()

    await record_trial_serving_providers(session, job.job_id)

    assert await _rows(session, job.job_id) == []


async def test_cache_share_leaves_tokens_unknown_when_a_row_is_calls_only(
    session, users
) -> None:
    """A calls-only job's calls add, and its unknown tokens make the totals unknown."""
    measured = await _job(session)
    direct = await _job(session)
    await record_job_serving_providers(
        session,
        measured.job_id,
        _usage(ProviderUsage(MODEL, "Wafer", 2, 10000, 9600, 0)),
    )
    session.add(_direct_trial(direct.job_id, {"Wafer": 3}))
    await session.flush()
    await record_trial_serving_providers(session, direct.job_id)

    shares = await cache_share_by_provider(
        session, job_ids=[measured.job_id, direct.job_id]
    )

    assert [
        (
            item.calls,
            item.prompt_tokens,
            item.cached_tokens,
            item.cache_write_tokens,
            item.read_share,
        )
        for item in shares
    ] == [(5, None, None, None, None)]
