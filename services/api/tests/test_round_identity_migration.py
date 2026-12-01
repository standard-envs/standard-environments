"""Migration a7d2c9e4b1f3: rounds are keyed by the model, not the judge."""

from __future__ import annotations

import hashlib
import json
from argparse import Namespace
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _member, _publication
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables.identity import User
from ge_api.services.evaluation_config import round_identity_digest
from ge_api.testing import API_ROOT, temporary_migrated_database
from ge_core.ports.identity import Role

BEFORE = "c4e1d8a2f6b9"

#: The document `evaluation_config()` stores (shape of production trial rows).
DOCUMENT = {
    "model_provider": "self-hosted",
    "model_name": "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF",
    "model_quantization": "UD-Q4_K_XL",
    "model_parameters": {"temperature": 0.65, "top_p": 0.95},
    "harness": "claude-code",
    "harness_version": "2.1.292",
    "reasoning_effort": "provider_default",
    "agent_options": {},
    "credential_source": "platform",
    "environment": {"type": "docker", "source_build": False},
    "judge": {
        "backend": "claude-code",
        "model": "claude-haiku-4-5-20251001",
        "effort": "provider_default",
        "credential_source": "byo_oauth",
    },
}
LARGER_JUDGE = {**DOCUMENT, "judge": {**DOCUMENT["judge"], "model": "claude-x-1m"}}


def _whole(document: dict) -> str:
    """The pre-migration digest: the whole document, judge included."""
    encoded = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@pytest.fixture
def migration_database(database_url: str) -> Iterator[str]:
    """A physical database at head this test may move between revisions."""
    with temporary_migrated_database(database_url, purpose="round-identity") as url:
        yield url


def _alembic(url: str):
    """Alembic aimed at `url` through the documented `-x url=` override."""
    from alembic.config import Config

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.cmd_opts = Namespace(x=[f"url={url}"])
    return config


async def _dataset(url: str) -> UUID:
    """One published dataset the completed-round rows may reference."""
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine)() as session:
            session.add(User(user_id="dev-admin", role=Role.ADMIN))
            await session.flush()
            dataset = await _publication(session, name="pb", seed="pb", task_count=2)
            for ordinal in range(2):
                await _member(session, dataset, ordinal=ordinal, seed="pb")
            # A committed dataset must bind each app identity; these tasks name none.
            await session.execute(
                sa.text("UPDATE canonical_dataset_tasks SET app_identities = '{}'")
            )
            await session.commit()
            return dataset
    finally:
        await engine.dispose()


def _insert_trial(conn: sa.Connection, document: dict) -> UUID:
    """A trial as ingest wrote it before the migration: whole-document digest."""
    trial_id = uuid4()
    conn.execute(
        sa.text(
            "INSERT INTO trials (trial_id, trial_name, task_name, agent_name, "
            "credential_source, harbor_payload, evaluation_config, "
            "evaluation_config_digest) VALUES (:id, :id, 'task', 'claude-code', "
            "'platform', '{}', CAST(:doc AS jsonb), :digest)"
        ),
        {"id": trial_id, "doc": json.dumps(document), "digest": _whole(document)},
    )
    return trial_id


def _insert_round(
    conn: sa.Connection, dataset: UUID, members: list[UUID], digest: str, at: datetime
) -> UUID:
    """A completed round row the registrar stored under `digest` at position 1."""
    round_id = uuid4()
    conn.execute(
        sa.text(
            "INSERT INTO completed_rounds (round_id, dataset_id, config_digest, "
            "round_pool, round_number, member_trial_ids, membership_digest, "
            "revision, completed_at) VALUES (:id, :dataset, :digest, 'community', "
            "1, :members, :membership, 1, :at)"
        ),
        {
            "id": round_id,
            "dataset": dataset,
            "digest": digest,
            "members": members,
            "membership": "sha256:" + "0" * 64,
            "at": at,
        },
    )
    return round_id


async def test_rounds_are_rekeyed_without_the_judge_and_restored_on_downgrade(
    migration_database: str,
) -> None:
    """Two judges of one model share one round after upgrade; a later round that
    lands on a taken position is dropped for the sweep; downgrade restores digests."""
    from alembic import command

    dataset = await _dataset(migration_database)
    config = _alembic(migration_database)
    command.downgrade(config, BEFORE)
    engine = sa.create_engine(migration_database.replace("+asyncpg", "+psycopg"))
    try:
        when = datetime(2026, 10, 8, tzinfo=UTC)
        with engine.begin() as conn:
            haiku = _insert_trial(conn, DOCUMENT)
            larger = _insert_trial(conn, LARGER_JUDGE)
            first = _insert_round(conn, dataset, [haiku], _whole(DOCUMENT), when)
            later = _insert_round(
                conn, dataset, [larger], _whole(LARGER_JUDGE), when + timedelta(1)
            )

        command.upgrade(config, "head")
        with engine.connect() as conn:
            digests = dict(
                conn.execute(
                    sa.text("SELECT trial_id, evaluation_config_digest FROM trials")
                ).all()
            )
            rounds = dict(
                conn.execute(
                    sa.text("SELECT round_id, config_digest FROM completed_rounds")
                ).all()
            )
        shared = round_identity_digest(DOCUMENT)
        assert digests == {haiku: shared, larger: shared}
        assert rounds == {first: shared}
        assert later not in rounds

        command.downgrade(config, BEFORE)
        with engine.connect() as conn:
            restored = dict(
                conn.execute(
                    sa.text("SELECT trial_id, evaluation_config_digest FROM trials")
                ).all()
            )
            kept = dict(
                conn.execute(
                    sa.text("SELECT round_id, config_digest FROM completed_rounds")
                ).all()
            )
        assert restored == {haiku: _whole(DOCUMENT), larger: _whole(LARGER_JUDGE)}
        assert kept == {first: _whole(DOCUMENT)}
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM completed_rounds"))
            conn.execute(sa.text("DELETE FROM trials"))
        command.upgrade(config, "head")
        engine.dispose()
