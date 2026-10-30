"""Any writer that changes what a plugin run, comparison or Task QA workflow acts on
leaves a due row, so an API cancel or a source ending wakes it (KTD1, KTD8)."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_plugin_run_activities import LAUNCHER, _producer, _seed

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import Analysis, AnalysisSource, TaskQaSession, User
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.user import Role


@pytest.fixture
def sessions(isolated_engine):  # noqa: ANN001, ANN201
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def _look(sessions, table, key, row_id: UUID):  # noqa: ANN001, ANN202
    """The row's committed `look_at`."""
    async with sessions() as session:
        return await session.scalar(sa.select(table.look_at).where(key == row_id))


async def _comparison(sessions, tmp_path: Path) -> tuple[UUID, UUID]:  # noqa: ANN001
    """A queued comparison listing one queued source, as a launch writes them."""
    comparison = await _seed(sessions, LocalFileSecretStore(tmp_path / "vault"))
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, comparison)
        assert row is not None
        row.target_kind = AnalysisTarget.COMPARISON
        source = Analysis(
            target_kind="jobs",
            producer=_producer(),
            agent="codex",
            submitted_by=LAUNCHER,
            status=AnalysisStatus.QUEUED,
        )
        session.add(source)
        await session.flush()
        row.baseline_analysis_id = source.analysis_id
        session.add(
            AnalysisSource(
                analysis_id=comparison, source_analysis_id=source.analysis_id
            )
        )
        row.look_at = None
    return comparison, source.analysis_id


async def test_a_source_that_fails_wakes_itself_and_its_comparison(
    sessions, tmp_path: Path
) -> None:
    """A failed source sets a look on itself and on the comparison listing it."""
    comparison, source = await _comparison(sessions, tmp_path)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == source)
            .values(status=AnalysisStatus.FAILED)
        )
    assert await _look(sessions, Analysis, Analysis.analysis_id, source) is not None
    assert await _look(sessions, Analysis, Analysis.analysis_id, comparison) is not None


async def test_the_owning_workflow_does_not_wake_itself_but_still_its_comparison(
    sessions, tmp_path: Path
) -> None:
    """A write marked as the owner's skips its own row, not the comparison."""
    comparison, source = await _comparison(sessions, tmp_path)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.text("SELECT set_config('ge.look_owner', :key, true)"),
            {"key": str(source)},
        )
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == source)
            .values(
                status=AnalysisStatus.READY,
                manifest_digest="sha256:" + "a" * 64,
                file_count=1,
                unpacked_bytes=1,
            )
        )
    assert await _look(sessions, Analysis, Analysis.analysis_id, source) is None
    assert await _look(sessions, Analysis, Analysis.analysis_id, comparison) is not None


async def test_a_task_qa_generation_change_wakes_its_session(sessions) -> None:
    """A new generation sets a look on its Task QA session."""
    async with sessions() as session, session.begin():
        session.add(User(user_id="qa-owner", role=Role.CONTRIBUTOR, is_active=True))
        await session.flush()
        row = TaskQaSession(owner_id="qa-owner", plugin_version="1", model="m")
        session.add(row)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id == row.session_id)
            .values(generation=TaskQaSession.generation + 1)
        )
    key = TaskQaSession.session_id
    assert await _look(sessions, TaskQaSession, key, row.session_id) is not None
