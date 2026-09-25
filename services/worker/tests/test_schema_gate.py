"""138.E: a worker cannot poll against a database behind its code."""

from __future__ import annotations

import logging
from typing import cast

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.schema_revision import ALEMBIC_HEAD
from ge_worker import main as worker_main
from ge_worker.schema_gate import (
    DatabaseSchemaMismatch,
    DatabaseSchemaUnreadable,
    assert_database_schema_current,
)


async def test_startup_refuses_a_database_behind_the_worker_code(engine) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        current = await connection.scalar(
            sa.text("SELECT version_num FROM alembic_version")
        )
        await connection.execute(
            sa.text("UPDATE alembic_version SET version_num = '136a1b2c3d4e'")
        )

    try:
        try:
            await assert_database_schema_current(factory)
        except DatabaseSchemaMismatch as exc:
            assert exc.code_revision == ALEMBIC_HEAD
            assert exc.database_revisions == ("136a1b2c3d4e",)
        else:  # pragma: no cover - the assertion explains the contract
            raise AssertionError("stale database was allowed to start polling")
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": current},
            )


async def test_worker_refuses_before_verifier_checks_or_polling(monkeypatch) -> None:
    events: list[str] = []

    async def refuse_schema(_sessionmaker) -> None:
        events.append("schema")
        raise DatabaseSchemaMismatch(("136a1b2c3d4e",))

    async def inspect_verifier(_image: str) -> None:
        events.append("verifier")

    monkeypatch.setattr(worker_main, "assert_database_schema_current", refuse_schema)
    monkeypatch.setattr(worker_main, "assert_verifier_parity", inspect_verifier)

    with pytest.raises(DatabaseSchemaMismatch):
        await worker_main.run()

    assert events == ["schema"]


async def test_startup_refuses_when_the_schema_revision_cannot_be_read() -> None:
    class BrokenSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

        async def scalars(self, _statement):
            raise sa.exc.ProgrammingError(
                "SELECT version_num FROM alembic_version",
                {},
                RuntimeError("relation does not exist"),
            )

    class BrokenSessionmaker:
        def __call__(self):
            return BrokenSession()

    with pytest.raises(DatabaseSchemaUnreadable, match="ProgrammingError"):
        factory = cast(async_sessionmaker[AsyncSession], BrokenSessionmaker())
        await assert_database_schema_current(factory)


def test_entrypoint_logs_one_fail_fast_line_and_exits(monkeypatch, caplog) -> None:
    async def refuse() -> None:
        raise DatabaseSchemaMismatch(("136a1b2c3d4e",))

    monkeypatch.setattr(worker_main, "run", refuse)
    monkeypatch.setattr(worker_main.logger, "disabled", False)

    with (
        caplog.at_level(logging.CRITICAL, logger="ge_worker"),
        pytest.raises(SystemExit) as stopped,
    ):
        worker_main.main()

    assert stopped.value.code == 1
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "worker refused to poll: database schema mismatch: "
        f"code={ALEMBIC_HEAD} database=136a1b2c3d4e"
    ]


async def test_a_worker_serving_a_batch_lane_builds_its_wheels_before_claiming(
    monkeypatch,
) -> None:
    """The VM installs this process's code; building it at the first launch
    would ship whatever the checkout holds by then."""
    from ge_worker import main

    built: list[str] = []
    monkeypatch.setattr(main, "process_wheels", lambda: built.append("built"))

    await main.warm_runner_code({"docker": object()})
    assert built == []
    await main.warm_runner_code({"docker": object(), "gcpbatch": object()})
    assert built == ["built"]


async def test_a_worker_that_cannot_build_its_wheels_still_starts(
    monkeypatch, caplog
) -> None:
    from ge_core.runner_code import CodeBundleUnavailable
    from ge_worker import main

    def unavailable():
        raise CodeBundleUnavailable("this worker is not running from a checkout")

    monkeypatch.setattr(main, "process_wheels", unavailable)
    with caplog.at_level("ERROR"):
        await main.warm_runner_code({"awsbatch": object()})
    assert "runner_code_unavailable" in caplog.text
