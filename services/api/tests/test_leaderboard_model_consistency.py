"""Model metadata follows selectable members and saves read one definition snapshot."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import prepare_personal_model_pages
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _dataset
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER, _benchmark, _group
from test_leaderboard_model_refresh import _current, _settings

from ge_api.db.tables import CustomBenchmarkTask, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import analyze_rebuild
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.score_projection import project_pending
from ge_api.services.visibility import grant_share, revoke_share
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _save(session, owner, tasks):
    """Save one exact model using only the chosen subset of eligible member tasks."""
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    return await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name="First model",
                    model_provider="openai",
                    model_name="model-a",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
            ],
        ),
    )


@pytest.mark.parametrize("audience", ["benchmark", "custom", "public"])
@pytest.mark.parametrize("action", ["grant", "revoke"])
async def test_unselected_member_share_updates_model_choices_and_preparation(
    session, users, monkeypatch, audience, action
):
    """Unselected member grants signal affected audiences and refresh creator caches."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    if audience == "benchmark":
        benchmark, tasks = await _benchmark(session, 2)
        await _group(session, benchmark, tasks)
        await session.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkTask.task_id == tasks[1].task_id,
            )
        )
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=STRANGER,
                can_edit=False,
                granted_by=OWNER,
            )
        )
        owner = groups.ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
        reader = groups.ModelGroupOwner(
            benchmark.benchmark_id,
            Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
            benchmark,
            can_edit=False,
        )
    else:
        dataset, tasks, _ = await _dataset(session, tasks=2)
        creator = (
            Principal(user_id=ADMIN, role=Role.ADMIN)
            if audience == "public"
            else principal
        )
        owner = groups.ModelGroupOwner(dataset, creator, kind=audience)
        reader = owner
    tasks[1].contributor_id = ADMIN
    tasks[1].visibility = TaskVisibility.SHARED
    await session.flush()
    if audience == "public":
        target = OWNER
    else:
        assert reader.principal is not None
        target = reader.principal.user_id
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    if action == "revoke":
        await grant_share(session, tasks[1], admin, target)
    context = await _save(session, owner, tasks[:1])
    settings = context.row
    unrelated, unrelated_tasks = await _benchmark(session, 1)
    untouched, _ = await _settings(session, unrelated, unrelated_tasks)
    await drain_score_queue(session)
    if audience == "custom":
        assert owner.principal is not None
        await prepare_personal_model_pages(
            worker_sessions(session), owner.owner_id, [owner.principal.user_id]
        )
    await _current(session, settings)
    await _current(session, untouched)
    before = settings.updated_at
    untouched_updated = untouched.updated_at
    session.sync_session.info.pop(REBUILD_KEY, None)
    if action == "grant":
        await grant_share(session, tasks[1], admin, target)
    else:
        assert await revoke_share(session, tasks[1], admin, target)
    await _current(session, settings)
    if audience == "public":
        assert not settings.dirty and settings.updated_at == before
    else:
        assert settings.dirty and settings.aggregate_page is None
        assert settings.updated_at > before
        # The production commit hook also collects authorization-only owner requests.
        await project_pending(session)
        await drain_score_queue(session, rebuild=False)
        assert session.sync_session.info[REBUILD_KEY] == {
            ("benchmark" if audience == "benchmark" else "dataset", owner.owner_id)
        }
    assert (await _current(session, untouched)).updated_at == untouched_updated
    latest = await groups.read_model_settings(
        session, await groups.model_group_context(session, reader)
    )
    assert (tasks[1].task_id in {t.task_id for t in latest.tasks}) == (
        audience != "public" and action == "grant"
    )
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    if audience == "custom":
        await _current(session, settings)
        assert settings.dirty
        assert owner.principal is not None
        await prepare_personal_model_pages(
            worker_sessions(session), owner.owner_id, [owner.principal.user_id]
        )
    await _current(session, settings)
    assert not settings.dirty and settings.aggregate_page is not None
    creator_context = await groups.model_group_context(session, owner)
    assert settings.aggregate_fingerprint == await groups._fingerprint(
        session, creator_context
    )

    async def forbidden(*args, **kwargs):
        """Reject live scoring after the creator's prepared page was rebuilt."""
        raise AssertionError("rebuilt creator page should reuse preparation")

    monkeypatch.setattr(groups, "score_samples", forbidden)
    await groups.model_group_page(session, creator_context)


async def test_context_reads_task_selection_and_groups_from_one_snapshot(
    isolated_engine, monkeypatch
):
    """A writer committing after the settings read cannot mix two saved definitions."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 2)
        owner = groups.ModelGroupOwner(
            benchmark.benchmark_id,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            benchmark,
        )
        old = await _save(seed, owner, tasks[:1])
        old_version = groups._version(old)
        old_selection = old.row.definition["task_ids"]
        await seed.commit()
    async with factory() as writer, factory() as reader:
        current = await groups.model_group_context(writer, owner)
        replacement = LeaderboardModelSettingsWrite(
            version=groups._version(current),
            task_ids=[tasks[1].task_id],
            groups=[current.groups[0].model_copy(update={"name": "Replacement model"})],
        )
        pending = [True]
        scalar, execute = reader.scalar, reader.execute

        async def interleave(call, statement, *args, **kwargs):
            """Commit a real independent save after the reader's settings statement."""
            result = await call(statement, *args, **kwargs)
            if pending and "FROM leaderboard_model_settings" in str(statement):
                pending.pop()
                await groups.write_model_settings(writer, current, replacement)
                await writer.commit()
            return result

        async def scalar_read(statement, *args, **kwargs):
            """Interleave the original scalar settings reader."""
            return await interleave(scalar, statement, *args, **kwargs)

        async def execute_read(statement, *args, **kwargs):
            """Interleave the combined settings-and-groups statement."""
            return await interleave(execute, statement, *args, **kwargs)

        monkeypatch.setattr(reader, "scalar", scalar_read)
        monkeypatch.setattr(reader, "execute", execute_read)
        observed = await groups.model_group_context(reader, owner)
        assert not pending
        assert observed.row is not None
        assert observed.row.definition["task_ids"] == old_selection
        assert [g.name for g in observed.groups] == ["First model"]
        assert groups._version(observed) == old_version
