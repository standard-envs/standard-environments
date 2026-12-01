"""Shared model setup outlives its preparer; personal setup follows its owner."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _group, _trial
from leaderboard_model_consistency_support import _save
from test_analyze_board_public import _dataset, _round

from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeModelStats,
    CanonicalDatasetPublication,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services import leaderboard_model_refresh
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import ModelPageSelection, readable_pages
from ge_api.testing import build_setup, drain_score_queue, setup_page, stored_setup
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _setup(session, audience, *, evidence=False):
    """Write ordered groups as a real editor, admin or personal dataset owner."""
    actor = User(
        user_id=str(uuid4()),
        role=Role.ADMIN if audience == "public" else Role.CONTRIBUTOR,
    )
    session.add(actor)
    await session.flush()
    principal = Principal(user_id=actor.user_id, role=actor.role)
    if audience == "benchmark":
        if evidence:
            benchmark, tasks, _ = await _scored(session)
        else:
            benchmark, tasks = await _benchmark(session, 1)
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=actor.user_id,
                can_edit=True,
                granted_by=OWNER,
            )
        )
        await session.flush()
        owner = groups.ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    else:
        dataset, tasks, _ = await _dataset(session, tasks=1)
        owner = groups.ModelGroupOwner(dataset, principal, kind=audience)
        if evidence and audience == "public":
            await _round(session, tasks, rewards=(0.7,))
    context = await _save(session, owner, tasks)
    current = await groups.read_model_settings(session, context)
    first = current.groups[0].model_copy(
        update={"model_name": "gpt-test"} if audience == "public" else {}
    )
    context = await groups.write_model_settings(
        session,
        context,
        groups.LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=current.task_ids,
            groups=[
                first,
                first.model_copy(update={"group_id": uuid4(), "name": "Second model"}),
            ],
        ),
    )
    await drain_score_queue(session)
    assert context.row is not None
    await session.refresh(context.row)
    # A personal setup is built as its creator, as shared ones are.
    assert await setup_page(session, context.row) is not None
    return actor, context


async def _stored_rows(session, settings_id):
    """How many stored rows (page and board) the setup keeps, in either table."""
    return sum(
        [
            await session.scalar(
                sa.select(sa.func.count()).where(table.settings_id == settings_id)
            )
            for table in (AnalyzeModelStats, AnalyzeDatasetModelStats)
        ]
    )


async def _stored_groups(session, settings_id):
    """Read stable row IDs, ordering and exact rules directly from storage."""
    return (
        await session.execute(
            sa.select(
                LeaderboardModelGroup.id,
                LeaderboardModelGroup.group_id,
                LeaderboardModelGroup.position,
                LeaderboardModelGroup.definition,
            )
            .where(LeaderboardModelGroup.settings_id == settings_id)
            .order_by(LeaderboardModelGroup.position)
        )
    ).all()


@pytest.mark.parametrize("audience", ["benchmark", "public", "custom"])
async def test_account_delete_preserves_shared_setup_and_cleans_personal_setup(
    session, users, audience, monkeypatch
):
    """Actual user deletion leaves shared pages valid; none used the saver's access."""
    actor, context = await _setup(session, audience, evidence=True)
    assert not context.row.dirty
    row = context.row
    saved_id, definition = row.id, row.definition
    stored = await _stored_groups(session, saved_id)
    before = row.updated_at
    await session.execute(sa.delete(User).where(User.user_id == actor.user_id))
    session.expire_all()
    surviving = await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.id == saved_id
        )
    )
    parent = await session.get(
        CustomBenchmark if audience == "benchmark" else CanonicalDatasetPublication,
        context.owner.owner_id,
    )
    assert parent is not None
    if audience == "custom":
        assert surviving is None
        assert await _stored_groups(session, saved_id) == []
        assert await _stored_rows(session, saved_id) == 0
        return
    assert surviving is not None
    assert surviving.created_by is None
    assert surviving.definition == definition
    assert await _stored_groups(session, saved_id) == stored
    assert not surviving.dirty and surviving.updated_at == before
    page = await setup_page(session, surviving)
    assert page is not None
    assert [item["model_group_name"] for item in page["items"]] == [
        "First model",
        "Second model",
    ]
    assert page["items"][0]["mean_score"] == pytest.approx(
        0.6 if audience == "benchmark" else 0.7
    )
    reader = groups.ModelGroupOwner(
        context.owner.owner_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        parent if audience == "benchmark" else None,
        kind=audience,
    )
    current = await groups.model_group_context(session, reader)
    assert (await groups.read_model_settings(session, current)).groups == context.groups
    stored_row = await stored_setup(session, surviving)
    selection = ModelPageSelection(
        settings_id=saved_id,
        owner="benchmark" if audience == "benchmark" else "dataset",
    )
    assert await readable_pages(session, reader.principal, [selection]) == [
        {**selection.key(), "page_id": str(stored_row.page_id)}
    ]

    async def forbidden(*args, **kwargs):
        """Require a prepared read after the surviving shared setup rebuilds."""
        raise AssertionError("prepared page was not reusable")

    monkeypatch.setattr(groups, "score_samples", forbidden)
    assert (await groups.model_group_page(session, current)).total == 2


@pytest.mark.parametrize("audience", ["benchmark", "public", "custom"])
async def test_parent_delete_cascades_settings_and_all_groups(session, users, audience):
    """Each parent retains cascade ownership independently of the setup preparer."""
    _, context = await _setup(session, audience)
    settings_id = context.row.id
    parent: type[CustomBenchmark] | type[CanonicalDatasetPublication]
    if audience == "benchmark":
        parent = CustomBenchmark
        key = CustomBenchmark.benchmark_id
    else:
        parent = CanonicalDatasetPublication
        key = CanonicalDatasetPublication.dataset_id
    assert await _stored_rows(session, settings_id) == 1
    await session.execute(sa.delete(parent).where(key == context.owner.owner_id))
    assert await _stored_rows(session, settings_id) == 0
    assert (
        await session.scalar(
            sa.select(LeaderboardModelSettings.id).where(
                LeaderboardModelSettings.id == settings_id
            )
        )
        is None
    )
    assert await _stored_groups(session, settings_id) == []


async def test_public_refresh_does_not_resolve_a_preparer_principal(
    session, users, monkeypatch
):
    """Public preparation counts community evidence without any actor authorization."""
    _, context = await _setup(session, "public", evidence=True)

    async def forbidden(*args, **kwargs):
        """Reject an account lookup for community-only evidence."""
        raise AssertionError("public evidence depended on an actor")

    monkeypatch.setattr(DatabasePrincipalRepository, "read_principal", forbidden)
    await build_setup(session, context.row)
    page = await setup_page(session, context.row)
    assert page["items"][0]["mean_score"] == pytest.approx(0.7)


async def test_inactive_owner_fails_closed_and_keeps_the_saved_rules(session, users):
    """With no active owner to prepare as, the stored row goes and the rules survive."""
    _, context = await _setup(session, "benchmark", evidence=True)
    stored = await _stored_groups(session, context.row.id)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await leaderboard_model_refresh.mark_model_group_settings(
        session, "benchmark", context.owner.owner_id
    )
    await drain_score_queue(session)
    await session.refresh(context.row)
    assert not context.row.dirty
    assert await stored_setup(session, context.row) is None
    assert await _stored_groups(session, context.row.id) == stored


async def test_reader_demotion_changes_that_readers_next_read(session, users):
    """A reader who keeps their share loses operator-only choices on the next read."""
    _, context = await _setup(session, "benchmark")
    reader = User(user_id=str(uuid4()), role=Role.ADMIN)
    session.add(reader)
    await session.flush()
    session.add(
        CustomBenchmarkShare(
            benchmark_id=context.owner.owner_id,
            user_id=reader.user_id,
            can_edit=False,
            granted_by=OWNER,
        )
    )
    _, private_tasks = await _benchmark(session, 1)
    private_tasks[0].visibility = TaskVisibility.PRIVATE
    # A member whose skill2env import awaits security approval: operators see it, a
    # benchmark grant does not (`shared_task`), so it is an operator-only choice.
    session.add(
        CustomBenchmarkTask(
            benchmark_id=context.owner.owner_id,
            ordinal=1,
            task_id=private_tasks[0].task_id,
            task_digest=private_tasks[0].digest,
        )
    )
    await session.flush()
    # Saved narrower than its members, so its stored page leaves the new one out.
    context = await groups.model_group_context(session, context.owner)
    context = await groups.write_model_settings(
        session,
        context,
        groups.LeaderboardModelSettingsWrite(
            version=(await groups.read_model_settings(session, context)).version,
            task_ids=[UUID(task) for task in context.row.definition["task_ids"]],
            groups=context.groups,
        ),
    )
    run = await _group(session, context.owner.benchmark, private_tasks)
    job, _ = await _trial(session, run, private_tasks[0])
    source = Skill2EnvSource(
        owner_id=OWNER, manifest_digest=private_tasks[0].digest, snapshot={}
    )
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id=OWNER,
        idempotency_key=str(run.group_id),
        options={},
    )
    session.add(generation)
    await session.flush()
    private_tasks[0].generated_origin = "unapproved"
    session.add(
        Skill2EnvTaskOrigin(
            task_id=private_tasks[0].task_id,
            digest=private_tasks[0].digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()
    await drain_score_queue(session)

    async def choices(role):
        """Read this reader's editor choices as the role they hold now."""
        owner = groups.ModelGroupOwner(
            context.owner.owner_id,
            Principal(user_id=reader.user_id, role=role),
            context.owner.benchmark,
            can_edit=False,
        )
        current = await groups.model_group_context(session, owner)
        read = await groups.read_model_settings(session, current)
        return {task.task_id for task in read.tasks}

    assert private_tasks[0].task_id in await choices(Role.ADMIN)
    await session.execute(
        sa.update(User)
        .where(User.user_id == reader.user_id)
        .values(role=Role.CONTRIBUTOR)
    )
    assert private_tasks[0].task_id not in await choices(Role.CONTRIBUTOR)
    principal = Principal(user_id=reader.user_id, role=Role.CONTRIBUTOR)
    stored_row = await stored_setup(session, context.row)
    selection = ModelPageSelection(settings_id=context.row.id, owner="benchmark")
    assert await readable_pages(session, principal, [selection]) == [
        {**selection.key(), "page_id": str(stored_row.page_id)}
    ]
