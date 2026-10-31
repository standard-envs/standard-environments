"""Migration b8e4f1a7c3d6: one setup is one round whichever credential ran it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_round_identity_migration import _alembic, _dataset, _insert_round

from ge_api.services.evaluation_config import round_identity_digest
from ge_api.testing import temporary_migrated_database

BEFORE = "8f2c6a1d9b43"

#: The document `evaluation_config()` stores (shape of production trial rows).
API_KEY = {
    "model_provider": "openai",
    "model_name": "gpt-6-luna",
    "harness": "codex",
    "harness_version": "0.159.2",
    "reasoning_effort": "xhigh",
    "agent_options": {"reasoning_effort": "xhigh"},
    "credential_source": "byo_api_key",
    "environment": {"type": "docker", "source_build": False},
    "judge": {
        "backend": "claude-code",
        "model": "claude-haiku-4-5-20251001",
        "effort": "provider_default",
        "credential_source": "byo_oauth",
    },
}
SIGN_IN = {**API_KEY, "credential_source": "byo_oauth"}
OTHER_EFFORT = {**API_KEY, "reasoning_effort": "high"}


def _with_route(document: dict) -> str:
    """The pre-migration digest: the document without its judge, route included."""
    identity = {key: value for key, value in document.items() if key != "judge"}
    encoded = json.dumps(identity, separators=(",", ":"), sort_keys=True).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="round-route") as url:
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
            "digest": _with_route(document),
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
            "digest": _with_route(document),
        },
    )
    return trial_id


def _column(conn: sa.Connection, statement: str) -> dict:
    """Two columns of `statement` as a mapping."""
    return dict(conn.execute(sa.text(statement)).all())


async def test_routes_share_a_round_and_every_digest_moves_and_restores(
    migration_database: str,
) -> None:
    """An API key and a sign-in of one setup share a digest in trials, outcomes and
    rounds, another effort stays apart, no score moves, and downgrade restores it."""
    from alembic import command

    dataset = await _dataset(migration_database)
    config = _alembic(migration_database)
    command.downgrade(config, BEFORE)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    trials = "SELECT trial_id, evaluation_config_digest FROM trials"
    outcomes = "SELECT trial_id, evaluation_config_digest FROM trial_outcomes"
    rounds = "SELECT round_id, config_digest FROM completed_rounds"
    scores = "SELECT trial_id, score_reward + display_reward FROM trial_outcomes"
    try:
        when = datetime(2026, 10, 30, tzinfo=UTC)
        with engine.begin() as conn:
            task = conn.execute(
                sa.text(
                    "SELECT t.task_id, t.org, t.name FROM tasks t "
                    "JOIN canonical_dataset_tasks c ON c.task_id = t.task_id "
                    "WHERE c.dataset_id = :dataset LIMIT 1"
                ),
                {"dataset": dataset},
            ).one()
            key = _trial(conn, API_KEY, task)
            sign_in = _trial(conn, SIGN_IN, task)
            other = _trial(conn, OTHER_EFFORT, task)
            first = _insert_round(conn, dataset, [key], _with_route(API_KEY), when)
            later = _insert_round(
                conn, dataset, [sign_in], _with_route(SIGN_IN), when + timedelta(1)
            )
            kept = _insert_round(
                conn, dataset, [other], _with_route(OTHER_EFFORT), when
            )
            conn.execute(sa.text("DELETE FROM score_refresh_queue"))
            before = _column(conn, scores)

        command.upgrade(config, "head")

        shared = round_identity_digest(API_KEY)
        apart = round_identity_digest(OTHER_EFFORT)
        assert shared == round_identity_digest(SIGN_IN) != apart
        with engine.connect() as conn:
            expected = {key: shared, sign_in: shared, other: apart}
            assert _column(conn, trials) == expected
            assert _column(conn, outcomes) == expected
            assert _column(conn, rounds) == {first: shared, kept: apart}
            assert later not in _column(conn, rounds)
            assert _column(conn, scores) == before
            queued = conn.execute(
                sa.text("SELECT DISTINCT task_org, task_name FROM score_refresh_queue")
            ).all()
            assert [tuple(row) for row in queued] == [(task.org, task.name)]

        command.downgrade(config, BEFORE)

        with engine.connect() as conn:
            restored = {
                key: _with_route(API_KEY),
                sign_in: _with_route(SIGN_IN),
                other: _with_route(OTHER_EFFORT),
            }
            assert _column(conn, trials) == restored
            assert _column(conn, outcomes) == restored
            assert _column(conn, rounds) == {
                first: _with_route(API_KEY),
                kept: _with_route(OTHER_EFFORT),
            }
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM completed_rounds"))
            conn.execute(sa.text("DELETE FROM trials"))
            conn.execute(sa.text("DELETE FROM score_refresh_queue"))
        command.upgrade(config, "head")
        engine.dispose()
