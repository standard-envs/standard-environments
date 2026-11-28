"""The effort-count check is dropped, and rollback refuses longer lists."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.testing import temporary_migrated_database
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
from ge_core.ports.identity import Role

PARENT = "75f64c52890d"
REVISION = "9a3e5c71b2d4"
CHECK_NAME = "ck_endpoint_models_reasoning_efforts_bounded"
LEVELS = [f"level-{index}" for index in range(17)]


def _validated(engine: sa.engine.Engine) -> bool | None:
    """The check's `convalidated` flag, or None when `endpoint_models` has no check."""
    with engine.begin() as connection:
        return connection.scalar(
            sa.text(
                "SELECT convalidated FROM pg_constraint WHERE conname = :name "
                "AND conrelid = 'endpoint_models'::regclass"
            ),
            {"name": CHECK_NAME},
        )


def _seed(engine: sa.engine.Engine) -> object:
    """Store a model with 17 effort levels; return its endpoint id."""
    endpoint_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.insert(User).values(
                user_id="effort-owner", role=Role.CONTRIBUTOR, display_name="owner"
            )
        )
        connection.execute(
            sa.insert(ModelEndpoint).values(
                endpoint_id=endpoint_id,
                user_id="effort-owner",
                label="studio",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.test",
                status=EndpointStatus.CONNECTED,
            )
        )
        connection.execute(_insert_model(endpoint_id, "first", LEVELS))
    return endpoint_id


def _insert_model(endpoint_id: object, name: str, levels: list[str]) -> sa.Insert:
    """An `endpoint_models` insert of *name* stating *levels*."""
    return sa.insert(EndpointModel).values(
        endpoint_id=endpoint_id,
        model_id=name,
        display_name=name,
        gateway_alias=f"sh-{str(endpoint_id)[:8]}-{name}",
        reasoning_efforts=levels,
        seen_at=datetime.now(UTC),
    )


def test_the_effort_count_check_is_dropped_and_rollback_refuses_longer_lists(
    database_url: str,
) -> None:
    """Rollback refuses a 17-level row, then restores the check validated."""
    with temporary_migrated_database(database_url, purpose="effort-check") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        first = EndpointModel.model_id == "first"
        try:
            assert _validated(engine) is None
            endpoint_id = _seed(engine)

            with pytest.raises(RuntimeError, match="more than 16 effort levels"):
                command.downgrade(config, PARENT)

            assert _validated(engine) is None
            with engine.begin() as connection:
                kept = connection.scalar(
                    sa.select(EndpointModel.reasoning_efforts).where(first)
                )
                assert kept == LEVELS
                connection.execute(
                    sa.update(EndpointModel)
                    .where(first)
                    .values(reasoning_efforts=LEVELS[:16])
                )

            command.downgrade(config, PARENT)

            assert _validated(engine) is True
            with engine.begin() as connection:
                connection.execute(
                    sa.update(EndpointModel).where(first).values(display_name="edited")
                )
            with (
                pytest.raises(sa.exc.IntegrityError, match=CHECK_NAME),
                engine.begin() as connection,
            ):
                connection.execute(_insert_model(endpoint_id, "second", LEVELS))

            command.upgrade(config, REVISION)

            assert _validated(engine) is None
        finally:
            engine.dispose()
