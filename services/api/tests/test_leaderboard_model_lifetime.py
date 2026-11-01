"""Shared model setup outlives its preparer; personal setup follows its owner."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_analyze_board import _scored
from test_analyze_board_public import _dataset, _round
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _group
from test_leaderboard_model_consistency import _save

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CustomBenchmark,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services import leaderboard_model_refresh
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import SyncResource, readable_resources
from ge_api.testing import drain_score_queue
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
    if audience != "custom":
        assert context.row.aggregate_page is not None
    return actor, context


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
    if audience == "custom":
        assert not context.row.dirty and context.row.aggregate_page is None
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
        return
    assert surviving is not None
    assert surviving.created_by is None
    assert surviving.definition == definition
    assert await _stored_groups(session, saved_id) == stored
    assert not surviving.dirty and surviving.updated_at == before
    assert surviving.aggregate_page is not None
    assert [item["model_group_name"] for item in surviving.aggregate_page["items"]] == [
        "First model",
        "Second model",
    ]
    assert surviving.aggregate_page["items"][0]["mean_score"] == pytest.approx(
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
    resource = SyncResource(kind="model_group_settings", id=saved_id)
    assert await readable_resources(session, reader.principal, [resource]) == [resource]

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
    await session.execute(sa.delete(parent).where(key == context.owner.owner_id))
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
    await groups.refresh_model_group_settings(session, context.row)
    assert context.row.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.7)


async def test_inactive_owner_fails_closed_and_keeps_the_saved_rules(session, users):
    """With no active owner to prepare as, the page clears and the rules survive."""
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
    assert not context.row.dirty and context.row.aggregate_page is None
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
    await session.flush()
    await _group(session, context.owner.benchmark, private_tasks)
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
    resource = SyncResource(kind="model_group_settings", id=context.row.id)
    assert await readable_resources(session, principal, [resource]) == [resource]
