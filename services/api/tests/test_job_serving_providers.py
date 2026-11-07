"""Serving-provider totals: a replay replaces them, and a job delete removes them."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa

from ge_api.db.tables import Job, JobServingProvider, JobSubmission
from ge_api.services.job_serving_providers import (
    cache_share_by_provider,
    record_job_serving_providers,
)
from ge_core.ports.gateway_route import GatewayUsage, ProviderUsage
from ge_core.ports.runner import RunStatus

MODEL = "openrouter/deepseek/deepseek-v4-flash"
MIGRATION = "services/api/migrations/versions/20261107_job_serving_providers.py"


def test_the_serving_provider_migration_follows_the_head_and_cascades() -> None:
    """The migration is the next head and deletes its rows with the job."""
    text = Path(MIGRATION).read_text()
    assert 'revision = "b7c41e8a2d90"' in text
    assert 'down_revision = "a8d41f6c0e92"' in text
    assert "job_serving_providers" in text
    assert 'ondelete="CASCADE"' in text
    assert '"job_submissions.job_id"' in text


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
