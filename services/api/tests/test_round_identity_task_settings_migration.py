"""Migration e7b2c9d4a1f6: one setup is one round whether a task continued and however
its image was made."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from runpy import run_path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from round_identity_migration_support import (
    API_ROOT,
    _alembic,
    _dataset,
    _insert_round,
)

from ge_api.services.evaluation_config import round_identity_digest
from ge_api.testing import temporary_migrated_database

BEFORE = "c4e8a1f2b7d3"

#: The document `evaluation_config()` stores (shape of production trial rows).
PLAIN = {
    "model_provider": "openai",
    "model_name": "gpt-6-astra",
    "harness": "codex",
    "harness_version": "0.166.0",
    "reasoning_effort": "high",
    "agent_options": {"reasoning_effort": "high"},
    "credential_source": "byo_api_key",
    "environment": {"type": "docker", "source_build": False},
    "judge": {
        "backend": "claude-code",
        "model": "claude-haiku-4-5-20251001",
        "effort": "provider_default",
        "credential_source": "byo_oauth",
    },
}
CONTINUED = {
    **PLAIN,
    "agent_options": {"reasoning_effort": "high", "continue_until_budget": True},
}
BUILT = {**PLAIN, "environment": {"type": "docker", "source_build": True}}
OTHER_EFFORT = {
    **PLAIN,
    "reasoning_effort": "xhigh",
    "agent_options": {"reasoning_effort": "xhigh"},
}


def _split(document: dict) -> str:
    """The pre-migration digest: the document without its judge and credential route."""
    identity = {
        key: value
        for key, value in document.items()
        if key not in ("judge", "credential_source")
    }
    encoded = json.dumps(identity, separators=(",", ":"), sort_keys=True).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="round-task") as url:
        yield url


def _trial(conn: sa.Connection, document: dict, task: tuple) -> UUID:
    """A trial as ingest wrote it before the migration, with its stored outcome."""
    trial_id = uuid4()
    task_id, org, name = task
    conn.execute(
        sa.text(
            "INSERT INTO trials (trial_id, trial_name, task_id, task_name, agent_name, "
            "credential_source, harbor_payload, evaluation_config, "
            "evaluation_config_digest) VALUES (:id, :id, :task, :name, 'codex', "
            ":source, '{}', CAST(:doc AS jsonb), :digest)"
        ),
        {
            "id": trial_id,
            "task": task_id,
            "name": name,
            "source": document["credential_source"],
            "doc": json.dumps(document),
            "digest": _split(document),
        },
    )
    conn.execute(
        sa.text(
            "INSERT INTO trial_outcomes (trial_id, job_id, task_id, task_org, "
            "task_name, task_version, root_trial_id, authoritative, eligible, "
            "outcome_class, no_answer, score_reward, display_reward, "
            "evaluation_config_digest) VALUES (:id, :job, :task, :org, :name, 1, :id, "
            "true, true, 'scored', false, 0.75, 0.75, :digest)"
        ),
        {
            "id": trial_id,
            "job": uuid4(),
            "task": task_id,
            "org": org,
            "name": name,
            "digest": _split(document),
        },
    )
    return trial_id


def _campaign(
    conn: sa.Connection, dataset: UUID, trial: UUID, task: tuple, digest: str
) -> UUID:
    """A campaign on `dataset` holding `digest` whose one finished tile is `trial`."""
    campaign_id = uuid4()
    conn.execute(
        sa.text(
            "INSERT INTO campaigns (campaign_id, dataset_id, harness, harness_version, "
            "model, provider, setup, started_by, status, task_total, config_digest) "
            "VALUES (:id, :dataset, 'codex', '0.166.0', 'gpt-6-astra', 'openai', '{}', "
            "'dev-admin', 'open', 1, :digest)"
        ),
        {"id": campaign_id, "dataset": dataset, "digest": digest},
    )
    conn.execute(
        sa.text(
            "INSERT INTO campaign_tasks (campaign_id, ordinal, state, task_id, "
            "task_name, trial_id, reward, contributor_user_id, finished_at) VALUES "
            "(:id, 0, 'finished', :task, :name, :trial, 0.75, 'dev-admin', :at)"
        ),
        {
            "id": campaign_id,
            "task": task[0],
            "name": task[2],
            "trial": trial,
            "at": datetime(2026, 11, 11, tzinfo=UTC),
        },
    )
    return campaign_id


def _column(conn: sa.Connection, statement: str) -> dict:
    """Two columns of `statement` as a mapping."""
    return dict(conn.execute(sa.text(statement)).all())


async def test_task_settings_share_a_round_and_every_store_moves_and_restores(
    migration_database: str,
) -> None:
    """A continued trial, a source-built one and a plain one of one setup share a digest
    in trials, outcomes, rounds, a campaign and effort rows; downgrade splits them."""
    from alembic import command

    dataset = await _dataset(migration_database)
    config = _alembic(migration_database)
    command.downgrade(config, BEFORE)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    trials = "SELECT trial_id, evaluation_config_digest FROM trials"
    outcomes = "SELECT trial_id, evaluation_config_digest FROM trial_outcomes"
    rounds = "SELECT round_id, config_digest FROM completed_rounds"
    campaigns = "SELECT campaign_id, config_digest FROM campaigns"
    efforts = "SELECT config_digest, efforts FROM configuration_observed_efforts"
    scores = "SELECT trial_id, score_reward + display_reward FROM trial_outcomes"
    try:
        when = datetime(2026, 11, 10, tzinfo=UTC)
        with engine.begin() as conn:
            task = conn.execute(
                sa.text(
                    "SELECT t.task_id, t.org, t.name FROM tasks t "
                    "JOIN canonical_dataset_tasks c ON c.task_id = t.task_id "
                    "WHERE c.dataset_id = :dataset LIMIT 1"
                ),
                {"dataset": dataset},
            ).one()
            plain = _trial(conn, PLAIN, task)
            continued = _trial(conn, CONTINUED, task)
            built = _trial(conn, BUILT, task)
            other = _trial(conn, OTHER_EFFORT, task)
            first = _insert_round(conn, dataset, [plain], _split(PLAIN), when)
            _insert_round(
                conn, dataset, [continued], _split(CONTINUED), when + timedelta(1)
            )
            kept = _insert_round(conn, dataset, [other], _split(OTHER_EFFORT), when)
            campaign = _campaign(conn, dataset, continued, task, _split(CONTINUED))
            for digest, levels in (
                (_split(PLAIN), ["high"]),
                (_split(CONTINUED), ["medium"]),
                (_split(OTHER_EFFORT), ["xhigh"]),
            ):
                conn.execute(
                    sa.text(
                        "INSERT INTO configuration_observed_efforts VALUES "
                        "(:digest, CAST(:levels AS text[]))"
                    ),
                    {"digest": digest, "levels": levels},
                )
            conn.execute(sa.text("DELETE FROM score_refresh_queue"))
            before = _column(conn, scores)

        command.upgrade(config, "head")

        shared = round_identity_digest(PLAIN)
        apart = round_identity_digest(OTHER_EFFORT)
        assert shared == round_identity_digest(CONTINUED) != apart
        assert shared == round_identity_digest(BUILT)
        merged = {plain: shared, continued: shared, built: shared, other: apart}
        with engine.connect() as conn:
            assert _column(conn, trials) == merged
            assert _column(conn, outcomes) == merged
            # The later round of the merged setup lands on the taken position and goes.
            assert _column(conn, rounds) == {first: shared, kept: apart}
            assert _column(conn, campaigns) == {campaign: shared}
            assert _column(conn, efforts) == {
                shared: ["high", "medium"],
                apart: ["xhigh"],
            }
            assert _column(conn, scores) == before

        command.downgrade(config, BEFORE)

        split = {
            plain: _split(PLAIN),
            continued: _split(CONTINUED),
            built: _split(BUILT),
            other: _split(OTHER_EFFORT),
        }
        with engine.connect() as conn:
            assert _column(conn, trials) == split
            assert _column(conn, outcomes) == split
            assert _column(conn, rounds) == {
                first: _split(PLAIN),
                kept: _split(OTHER_EFFORT),
            }
            assert _column(conn, campaigns) == {campaign: _split(CONTINUED)}
            assert _column(conn, scores) == before
    finally:
        engine.dispose()


async def test_a_round_moving_onto_a_held_digest_is_re_keyed_in_order(
    migration_database: str,
) -> None:
    """A rule whose key is optional leaves a plain round where it is, so an earlier
    continued round moving onto its digest waits for the later round to be dropped."""
    dataset = await _dataset(migration_database)
    helper = run_path(str(API_ROOT / "migrations" / "round_identity_rekey.py"))
    continuation_only = (
        ("judge",),
        ("credential_source",),
        ("agent_options", "continue_until_budget"),
    )
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        when = datetime(2026, 11, 10, tzinfo=UTC)
        with engine.begin() as conn:
            task = conn.execute(
                sa.text(
                    "SELECT t.task_id, t.org, t.name FROM tasks t "
                    "JOIN canonical_dataset_tasks c ON c.task_id = t.task_id "
                    "WHERE c.dataset_id = :dataset LIMIT 1"
                ),
                {"dataset": dataset},
            ).one()
            continued = _trial(conn, CONTINUED, task)
            plain = _trial(conn, PLAIN, task)
            early = _insert_round(conn, dataset, [continued], _split(CONTINUED), when)
            _insert_round(conn, dataset, [plain], _split(PLAIN), when + timedelta(1))

            helper["rekey"](conn, continuation_only)

            assert _column(
                conn, "SELECT trial_id, evaluation_config_digest FROM trials"
            ) == {continued: _split(PLAIN), plain: _split(PLAIN)}
            assert _column(
                conn, "SELECT round_id, config_digest FROM completed_rounds"
            ) == {early: _split(PLAIN)}
    finally:
        engine.dispose()
