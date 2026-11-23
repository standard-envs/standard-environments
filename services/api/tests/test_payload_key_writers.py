"""A trial or job payload writer sets or clears only its own keys, so a key another
writer commits between its read and its write survives."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_backfill import _trial
from test_attempt_outcome_backfill_replacements import _batch_job, _scored_in

from ge_api.db.tables import Job, Trial, User
from ge_api.services.cli_run_import import _set_one_trial_stats
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    RETAINED_REASONING_EFFORTS_KEY,
    round_identity_digest,
)
from ge_api.services.payload_patch import patch_payload
from ge_api.services.reasoning_effort_backfill import (
    _default_trials,
    _store,
    logging_harnesses,
)
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
)
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

#: A retained-metrics summary as ingest stores one: the summary and its trajectories.
SUMMARY = {
    **summarize_trajectories(
        [{"agent": {"model_name": "claude-haiku-5-5"}}], [{"total_cost_usd": 0.1}]
    ),
    "trajectories": [
        {
            "name": "agent",
            "model_name": "claude-haiku-5-5",
            "metrics": {"total_cost_usd": 0.1},
        }
    ],
}


def _identity(model):
    """The column that names one row of *model*."""
    return Trial.trial_id if model is Trial else Job.job_id


async def _commit_a_key(factory, model, row_id: UUID) -> None:
    """Another writer commits the key `added` to the row's payload."""
    async with factory() as other:
        await other.execute(
            sa.update(model)
            .where(_identity(model) == row_id)
            .values(harbor_payload=model.harbor_payload.op("||")({"added": 7}))
        )
        await other.commit()


async def _stored(factory, model, row_id: UUID) -> dict:
    """The row's stored payload."""
    async with factory() as session:
        return dict(
            await session.scalar(
                sa.select(model.harbor_payload).where(_identity(model) == row_id)
            )
        )


async def test_a_trial_key_set_keeps_a_key_committed_since_the_row_was_read(
    isolated_engine,
) -> None:
    """The effort backfill writes to a trial read before another writer's commit: it
    sets its key and the other writer's key stays."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    trial = _trial(412)
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        seed.add(trial)
        await seed.commit()
    async with factory() as session:
        # Held, since the session's identity map drops a row nothing references.
        held = await session.get(Trial, trial.trial_id)
        await _commit_a_key(factory, Trial, trial.trial_id)
        row = SimpleNamespace(trial_id=trial.trial_id, evaluation_config_digest=None)

        await _store(session, row, ["high"])
        await session.commit()
        assert held is not None and held.harbor_payload["added"] == 7

    payload = await _stored(factory, Trial, trial.trial_id)
    assert payload["added"] == 7
    assert payload[RETAINED_REASONING_EFFORTS_KEY] == ["high"]


async def test_a_job_key_set_keeps_a_key_committed_since_the_row_was_read(
    isolated_engine,
) -> None:
    """The CLI import copies a trial's retained metrics onto a job read before another
    writer's commit: the job gains them and keeps the other writer's key."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        job_id = await _batch_job(seed)
        trial = await _scored_in(
            seed, _trial(412, payload_extra={RETAINED_METRICS_KEY: SUMMARY}), job_id
        )
        await seed.commit()
    async with factory() as session:
        # Held, since the session's identity map drops a row nothing references.
        held = await session.get(Job, job_id)
        await _commit_a_key(factory, Job, job_id)

        await _set_one_trial_stats(session, job_id, RunStatus.SUCCEEDED, trial.trial_id)
        await session.commit()
        assert held is not None and held.harbor_payload["added"] == 7

    payload = await _stored(factory, Job, job_id)
    assert payload["added"] == 7
    assert payload[RETAINED_METRICS_KEY] == SUMMARY


@pytest.mark.parametrize("model", [Trial, Job])
async def test_patch_payload_sets_and_clears_by_key_on_a_row_read_before_a_commit(
    isolated_engine, model
) -> None:
    """A set and a clear on a trial or job read before another writer's commit change
    only their keys in the stored payload, and the row carries that payload after."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        if model is Trial:
            seed.add(row := _trial(412, payload_extra={"dropped": 1}))
            row_id = row.trial_id
        else:
            row_id = await _batch_job(seed)
            await seed.execute(
                sa.update(Job)
                .where(Job.job_id == row_id)
                .values(harbor_payload={"dropped": 1})
            )
        await seed.commit()
    async with factory() as session:
        held = await session.get(model, row_id)
        assert held is not None
        await _commit_a_key(factory, model, row_id)

        assert await patch_payload(
            session, held, {RETAINED_METRICS_KEY: SUMMARY}, clear=("dropped",)
        )
        await session.commit()
        carried = dict(held.harbor_payload)

    stored = await _stored(factory, model, row_id)
    assert stored == carried
    assert stored["added"] == 7 and "dropped" not in stored
    assert stored[RETAINED_METRICS_KEY] == SUMMARY


async def test_the_effort_backfill_writes_the_trial_row_before_the_digest_row(
    isolated_engine,
) -> None:
    """Ingest writes a trial before its digest row, so the backfill does too and the two
    never lock the rows in opposite orders."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    trial = _trial(412)
    config = {
        "harness": "claude-code",
        "model_name": "claude-haiku-5-5",
        "reasoning_effort": PROVIDER_DEFAULT,
    }
    trial.agent_name = "claude-code"
    trial.evaluation_config = config
    trial.evaluation_config_digest = round_identity_digest(config)
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        seed.add(trial)
        await seed.commit()
    written: list[str] = []

    def record(conn, cursor, statement, *_) -> None:
        """Keep each statement that writes either row, in the order it was sent."""
        if statement.startswith("UPDATE trials "):
            written.append("trials")
        elif statement.startswith("INSERT INTO configuration_observed_efforts "):
            written.append("configuration_observed_efforts")

    sync_engine = isolated_engine.sync_engine
    sa.event.listen(sync_engine, "before_cursor_execute", record)
    try:
        async with factory() as session:
            row = (
                await session.execute(
                    sa.select(Trial.trial_id, Trial.evaluation_config_digest).where(
                        *_default_trials(logging_harnesses())
                    )
                )
            ).one()
            assert row.trial_id == trial.trial_id
            await _store(session, row, ["high"])
            await session.commit()
    finally:
        sa.event.remove(sync_engine, "before_cursor_execute", record)

    assert written == ["trials", "configuration_observed_efforts"]


@pytest.mark.parametrize("model", [Trial, Job])
async def test_a_patch_with_no_guard_works_on_a_row_whose_payload_is_expired(
    isolated_engine, model
) -> None:
    """Only a guard reads the row's held payload, so a patch without one writes through
    a row an ORM update expired, where a read would lazy-load outside the event loop."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await seed.flush()
        if model is Trial:
            seed.add(row := _trial(412))
            row_id = row.trial_id
        else:
            row_id = await _batch_job(seed)
        await seed.commit()
    async with factory() as session:
        held = await session.get(model, row_id)
        assert held is not None
        session.expire(held, ["harbor_payload"])

        assert await patch_payload(session, held, {"set": 1})

        assert held.harbor_payload["set"] == 1
