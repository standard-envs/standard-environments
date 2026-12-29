"""Leaderboard groups on a public dataset: an admin's public groups, which every
signed-in user reads, and each user's custom groups, which only their creator reads."""

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, Literal, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    AnalyzeDatasetStats,
    CanonicalDatasetTask,
    CompletedRound,
    LeaderboardGroup,
    Task,
    Trial,
)
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    DatasetLeaderboardGroup,
    DatasetLeaderboardGroupsRead,
    DatasetLeaderboardGroupWrite,
    LeaderboardComparisonGroup,
    LeaderboardGroupTaskChoice,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
)
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    community_scope,
    creator_scope,
)
from ge_api.services.group_owners import dataset_owner
from ge_api.services.leaderboard_groups import (
    GroupEvidence,
    group_evidence,
    group_page,
    group_unavailable,
    observed_harness_choices,
    saved_definitions,
    selected_families,
    selected_family_rows,
    stored_definition,
    validate_groups,
)
from ge_api.services.leaderboard_sort import SortKey
from ge_api.services.leaderboard_workflows import workflow_descriptor
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.stored_leaderboard import (
    dataset_opening_group,
    dataset_read_evidence,
    stored_dataset_page,
)
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal, Role

#: A dataset's pool is shared, not one per run, so each group has this one partition.
POOL_PARTITION = ("", "All allowed values combined")
#: The public group finished campaigns publish into, kept by key through any rename.
COMMUNITY_KEY = "community"
COMMUNITY_NAME = "Community"
#: Reads a dataset's public pool for a publish; nobody signs in as it.
_PUBLISHER = Principal(user_id="campaign-publisher", role=Role.ADMIN)
AUTOMATIC_GROUP_KEY = "automatic"
AUTOMATIC_GROUP_NAME = "All runs"


def automatic_group_id(dataset_id: UUID) -> UUID:
    """The deterministic id of a dataset's automatic default group."""
    return uuid5(NAMESPACE_URL, f"ge:dataset-automatic:{dataset_id}")


def automatic_group_row(
    dataset_id: UUID, members: Sequence[Task]
) -> LeaderboardGroup | None:
    """A public group over every member task for team/multi-step datasets; the
    rebuild path persists it by its deterministic id and system key."""
    modes = workflow_descriptor(members, ()).modes
    if not any(mode in modes for mode in ("team", "multi_step")):
        return None
    group_id = automatic_group_id(dataset_id)
    group = LeaderboardComparisonGroup(
        group_id=group_id,
        name=AUTOMATIC_GROUP_NAME,
        task_ids=[task.task_id for task in members],
        # Review (mixed pins) checked on live and folded evidence. Each family
        # already stops at its own pin before this shared range applies.
        task_version_to=max(task.version for task in members),
    )
    return LeaderboardGroup(
        system_key=AUTOMATIC_GROUP_KEY,
        group_id=group_id,
        dataset_id=dataset_id,
        kind="public",
        created_by=None,
        position=-1,
        definition=stored_definition(
            group,
            [
                LeaderboardGroupTaskChoice(
                    task_id=task.task_id,
                    task_name=task.name,
                    org=task.org,
                    versions=[task.version],
                )
                for task in members
            ],
        ),
    )


class DatasetGroupForbidden(PermissionError):
    """Only an admin may create, change or remove a dataset's public groups."""


def _scope(
    dataset_id: UUID, row: LeaderboardGroup | None, kind: str, creator: str
) -> RoundScope:
    """A public group's community pool, or a custom group's pool with its creator's
    own runs; an unsaved group is its would-be creator's."""
    if kind == "public":
        return community_scope(dataset_id)
    return creator_scope(dataset_id, _pool_creator(row, kind, creator))


def _pool_creator(row: LeaderboardGroup | None, kind: str, creator: str) -> str:
    """Whose pool a group reads: no one's for a public group, else its creator's, or
    *creator*'s for an unsaved one."""
    if kind == "public":
        return ""
    return row.created_by if row and row.created_by else creator


def _version(row: LeaderboardGroup) -> str:
    """The token an update of *row* must send back."""
    return canonical_run_group_digest({"position": row.position, **row.definition})


def _editable(row: LeaderboardGroup, principal: Principal) -> bool:
    """Whether *principal* may change or remove *row*."""
    if row.system_key == AUTOMATIC_GROUP_KEY:
        return False
    if row.kind == "public":
        return principal.is_admin
    return row.created_by == principal.user_id


async def _members(
    session: AsyncSession, dataset_id: UUID, principal: Principal | None
) -> list[Task]:
    """The dataset's member tasks this viewer (None: anyone) can see, in its order."""
    return list(
        await session.scalars(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == dataset_id, visible_to(principal))
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )


async def _rows(
    session: AsyncSession,
    dataset_id: UUID,
    principal: Principal,
    *,
    group_id: UUID | None = None,
    for_update: bool = False,
) -> list[LeaderboardGroup]:
    """The dataset's public groups, then the viewer's own custom groups, each list in
    its saved order; another user's custom group is never among them."""
    statement = (
        sa.select(LeaderboardGroup)
        .where(
            LeaderboardGroup.dataset_id == dataset_id,
            LeaderboardGroup.system_key.is_distinct_from(AUTOMATIC_GROUP_KEY),
            sa.or_(
                LeaderboardGroup.kind == "public",
                LeaderboardGroup.created_by == principal.user_id,
            ),
            *([LeaderboardGroup.group_id == group_id] if group_id else []),
        )
        .order_by(
            sa.case((LeaderboardGroup.kind == "public", 0), else_=1),
            LeaderboardGroup.position,
        )
    )
    if for_update:
        statement = statement.with_for_update()
    return list(await session.scalars(statement))


async def automatic_group(
    session: AsyncSession, dataset_id: UUID, rows: Sequence[LeaderboardGroup]
) -> LeaderboardGroup | None:
    """Derive the default from public members without a saved public group."""
    if any(r.kind == "public" and r.system_key != AUTOMATIC_GROUP_KEY for r in rows):
        return None
    return automatic_group_row(dataset_id, await _members(session, dataset_id, None))


async def sync_automatic_group(
    session: AsyncSession, dataset_id: UUID, rows: list[LeaderboardGroup]
) -> bool:
    """Under both dataset locks, update the default and report any definition change."""
    old: LeaderboardGroup | None = next(
        (r for r in rows if r.system_key == AUTOMATIC_GROUP_KEY), None
    )
    new = await automatic_group(session, dataset_id, rows)
    if old is None:
        if new is None:
            return False
        session.add(new)
        rows.append(new)
    elif new is None:
        await session.delete(old)
        rows.remove(old)
    elif old.definition != new.definition:
        old.definition = new.definition
    else:
        return False
    await session.flush()
    return True


def _read(
    row: LeaderboardGroup, principal: Principal, members: list[Task]
) -> DatasetLeaderboardGroup:
    """*row* as *principal* reads it, masked when a chosen family is not visible."""
    group = LeaderboardComparisonGroup.model_validate(row.definition)
    visible = {(task.org, task.name) for task in members}
    chosen = selected_families(
        saved_definitions([row.definition]), group, [(t,) for t in members]
    )
    if group_unavailable(group, chosen, visible, set()):
        group = group.model_copy(
            update={
                "task_ids": [],
                "harness_versions": {},
                "harness_models": {},
                "unavailable": True,
            }
        )
    return DatasetLeaderboardGroup(
        **group.model_dump(),
        kind=cast(Literal["public", "custom"], row.kind),
        version=_version(row),
        editable=_editable(row, principal),
    )


async def read_dataset_groups(
    session: AsyncSession, dataset_id: UUID, principal: Principal
) -> DatasetLeaderboardGroupsRead:
    """The groups this viewer reads, with the member families and the harness versions
    observed in the viewer's own pool as the editor's choices."""
    members = await _members(session, dataset_id, principal)
    families = {(task.org, task.name): task for task in members}
    versions: dict[tuple[str, str], set[int]] = defaultdict(set)
    if families:
        family_rows = selected_family_rows({key: "" for key in families})
        for org, name, version in await session.execute(
            sa.select(Task.org, Task.name, Task.version)
            .join(
                family_rows,
                sa.and_(Task.org == family_rows.c.org, Task.name == family_rows.c.name),
            )
            .where(visible_to(principal))
        ):
            if version <= families[(org, name)].version:
                versions[(org, name)].add(version)
    tasks = [
        LeaderboardGroupTaskChoice(
            task_id=task.task_id,
            task_name=task.name,
            org=task.org,
            versions=sorted(versions[(task.org, task.name)] | {task.version}),
        )
        for task in members
    ]
    harness_versions, harness_models = await observed_harness_choices(
        session, group_evidence(creator_scope(dataset_id, principal.user_id))
    )
    rows = await _rows(session, dataset_id, principal)
    if automatic := await automatic_group(session, dataset_id, rows):
        rows.insert(0, automatic)
    groups = [_read(row, principal, members) for row in rows]
    return DatasetLeaderboardGroupsRead(
        version=canonical_run_group_digest([g.version for g in groups]),
        archived=False,
        groups=groups,
        tasks=tasks,
        run_groups=[],
        task_versions=sorted({v for task in tasks for v in task.versions}),
        harness_versions=harness_versions,
        harness_models=harness_models,
        workflows=workflow_descriptor(members, ()),
    )


async def read_dataset_groups_to_open(
    session: AsyncSession, dataset_id: UUID, principal: Principal
) -> DatasetLeaderboardGroupsRead:
    """The groups this viewer reads, with the one Analyze opens; no save asks for it."""
    read = await read_dataset_groups(session, dataset_id, principal)
    read.opens_group_id = await dataset_opening_group(
        session, dataset_id, principal, read.groups
    )
    automatic = automatic_group_id(dataset_id)
    if (
        read.opens_group_id is None
        and len(read.groups) == 1
        and read.groups[0].group_id == automatic
    ):
        read.opens_group_id = automatic
    return read


def _validate(
    current: DatasetLeaderboardGroupsRead,
    group: LeaderboardComparisonGroup,
    others: Sequence[LeaderboardComparisonGroup],
) -> None:
    """The custom benchmark rules, plus what a shared pool cannot do (a legacy group,
    or versions kept apart by run); a name is unique among *others*, of one kind."""
    if group.legacy:
        raise CustomBenchmarkInvalid("a dataset has no legacy group")
    if group.task_versions == "separate":
        raise CustomBenchmarkInvalid(
            "a dataset's pool has no runs to keep task versions apart; combine them"
        )
    taken = {g.name.strip().casefold() for g in others}
    if group.name.strip().casefold() in taken:
        raise CustomBenchmarkInvalid("use unique group names and identities")
    validate_groups(current, [group])


async def lock_dataset_groups(session: AsyncSession, dataset_id: UUID) -> None:
    """Serialize group writes on one dataset, as a custom benchmark's row lock does."""
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"dataset-groups:{dataset_id}")
            )
        )
    )


async def _one(
    session: AsyncSession, dataset_id: UUID, group_id: UUID, principal: Principal
) -> LeaderboardGroup:
    """One group this viewer reads, locked for a write; anything else is not found."""
    rows = await _rows(
        session, dataset_id, principal, group_id=group_id, for_update=True
    )
    if not rows:
        raise CustomBenchmarkNotFound("no such leaderboard group")
    return rows[0]


async def create_dataset_group(
    session: AsyncSession,
    dataset_id: UUID,
    principal: Principal,
    body: DatasetLeaderboardGroupWrite,
) -> DatasetLeaderboardGroup:
    """Save a new group of *body*'s kind, last in its owner's list; a public one is an
    admin's to create, and a custom one is its creator's alone."""
    if body.kind == "public" and not principal.is_admin:
        raise DatasetGroupForbidden("only an admin can create a public group")
    await lock_dataset_groups(session, dataset_id)
    taken = await session.scalar(
        sa.select(sa.func.count()).where(
            LeaderboardGroup.dataset_id == dataset_id,
            LeaderboardGroup.group_id == body.group.group_id,
        )
    )
    if taken or body.group.group_id == automatic_group_id(dataset_id):
        raise CustomBenchmarkConflict("that group id is already saved")
    current = await read_dataset_groups(session, dataset_id, principal)
    # Review finding (PR 1259, an admin's public group can compare a private member)
    # does not hold: on 2026-10-28 all 157,876 members of 304 datasets were visible to
    # visitors, and a member made private later leaves its public group unavailable.
    _validate(current, body.group, [g for g in current.groups if g.kind == body.kind])
    owner = dataset_owner(dataset_id, body.kind, principal.user_id)
    last = await session.scalar(
        sa.select(sa.func.max(LeaderboardGroup.position)).where(owner.holds())
    )
    row = owner.row(
        body.group.group_id,
        0 if last is None else last + 1,
        stored_definition(body.group, current.tasks),
    )
    session.add(row)
    await session.flush()
    if body.kind == "custom":
        from ge_api.services.leaderboard_totals import unstore_new_creator

        await unstore_new_creator(session, dataset_id, principal.user_id)
    await _notify_definition(session, row)
    return _read(row, principal, await _members(session, dataset_id, principal))


async def _notify_definition(session: AsyncSession, row: LeaderboardGroup) -> None:
    """Wake the dataset's public readers or this personal group's creator."""
    from ge_api.services.live_changes import notify_comparison_definition

    assert row.dataset_id is not None
    await notify_comparison_definition(
        session,
        row.dataset_id,
        public=row.kind == "public",
        recipients=(row.created_by,) if row.created_by is not None else (),
    )


async def _completed_models(
    session: AsyncSession, dataset_id: UUID
) -> list[tuple[str, str, str, str]]:
    """The (harness, version, provider, model) of each complete round on the dataset."""
    config = Trial.evaluation_config
    rows = await session.execute(
        sa.select(
            config["harness"].astext,
            config["harness_version"].astext,
            config["model_provider"].astext,
            config["model_name"].astext,
        )
        .join(CompletedRound, CompletedRound.member_trial_ids[1] == Trial.trial_id)
        .where(
            CompletedRound.dataset_id == dataset_id,
            CompletedRound.incomplete_since.is_(None),
        )
        .distinct()
    )
    return [tuple(row) for row in rows]


def _with_models(
    definition: dict[str, Any], models: Sequence[tuple[str, str, str, str]]
) -> dict[str, Any]:
    """*definition* also counting *models*; a version with no model list counts every
    model already, so it stays as it is."""
    versions = {h: list(v) for h, v in definition.get("harness_versions", {}).items()}
    chosen: dict[str, dict[str, list[list[str]]]] = {
        h: {v: [list(pair) for pair in pairs] for v, pairs in by_version.items()}
        for h, by_version in definition.get("harness_models", {}).items()
    }
    for harness, version, provider, model in models:
        listed = version in versions.get(harness, [])
        if listed and version not in chosen.get(harness, {}):
            continue
        versions.setdefault(harness, [])
        if not listed:
            versions[harness] = sorted({*versions[harness], version})
        pairs = chosen.setdefault(harness, {}).setdefault(version, [])
        if [provider, model] not in pairs:
            pairs.append([provider, model])
            pairs.sort()
    return {**definition, "harness_versions": versions, "harness_models": chosen}


async def _community_row(
    session: AsyncSession, dataset_id: UUID
) -> LeaderboardGroup | None:
    """The dataset's Community group, adopting an admin's public group of that name so
    the unique-name rule never fails a publish."""
    public = await session.scalars(
        sa.select(LeaderboardGroup)
        .where(
            LeaderboardGroup.dataset_id == dataset_id,
            LeaderboardGroup.kind == "public",
        )
        .with_for_update()
    )
    rows = list(public)
    for row in rows:
        if row.system_key == COMMUNITY_KEY:
            return row
    for row in rows:
        name = str(row.definition.get("name", ""))
        if name.strip().casefold() == COMMUNITY_NAME.casefold():
            row.system_key = COMMUNITY_KEY
            return row
    return None


async def publish_campaign_group(
    session: AsyncSession, dataset_id: UUID, model: tuple[str, str, str, str]
) -> UUID | None:
    """Make the dataset's Community group count a finished campaign's (harness, version,
    provider, model), seeding a new one from complete rounds; returns it if changed."""
    # Every group writer takes the lock itself; one the caller already holds is
    # re-taken as a no-op, so a caller that does not hold it is still serialized.
    await lock_dataset_groups(session, dataset_id)
    row = await _community_row(session, dataset_id)
    if row is not None:
        extended = _with_models(row.definition, [model])
        if extended == row.definition:
            return None
        row.definition = extended
        await session.flush()
        await _notify_definition(session, row)
        return row.group_id
    current = await read_dataset_groups(session, dataset_id, _PUBLISHER)
    choices = [*await _completed_models(session, dataset_id), model]
    group = LeaderboardComparisonGroup.model_validate(
        _with_models(
            {
                "group_id": uuid4(),
                "name": COMMUNITY_NAME,
                "task_ids": [task.task_id for task in current.tasks],
                "task_version_from": min(current.task_versions),
                "task_version_to": max(current.task_versions),
            },
            choices,
        )
    )
    _validate(current, group, [g for g in current.groups if g.kind == "public"])
    owner = dataset_owner(dataset_id, "public", _PUBLISHER.user_id)
    last = await session.scalar(
        sa.select(sa.func.max(LeaderboardGroup.position)).where(owner.holds())
    )
    created = owner.row(
        group.group_id,
        0 if last is None else last + 1,
        stored_definition(group, current.tasks),
    )
    created.system_key = COMMUNITY_KEY
    session.add(created)
    await session.flush()
    await _notify_definition(session, created)
    return group.group_id


async def update_dataset_group(
    session: AsyncSession,
    dataset_id: UUID,
    group_id: UUID,
    principal: Principal,
    body: DatasetLeaderboardGroupWrite,
) -> DatasetLeaderboardGroup:
    """Replace one group read at *body*'s version; its stored kind stands, so `kind`
    here is ignored, and a public group is an admin's to change."""
    await lock_dataset_groups(session, dataset_id)
    row = await _one(session, dataset_id, group_id, principal)
    if not _editable(row, principal):
        raise DatasetGroupForbidden("only an admin can change a public group")
    if body.version != _version(row):
        raise CustomBenchmarkConflict("this group changed; reload it and try again")
    if body.group.group_id != group_id:
        raise CustomBenchmarkInvalid("a group keeps its identity")
    current = await read_dataset_groups(session, dataset_id, principal)
    others = [g for g in current.groups if g.group_id != group_id]
    _validate(current, body.group, [g for g in others if g.kind == row.kind])
    # An unavailable group keeps its stored definition, which the viewer cannot see.
    changed = False
    if not body.group.unavailable:
        definition = stored_definition(body.group, current.tasks)
        changed = row.definition != definition
        row.definition = definition
    await session.flush()
    if changed:
        await _notify_definition(session, row)
    return _read(row, principal, await _members(session, dataset_id, principal))


async def delete_dataset_group(
    session: AsyncSession, dataset_id: UUID, group_id: UUID, principal: Principal
) -> None:
    """Remove one group; a public group is an admin's to remove."""
    await lock_dataset_groups(session, dataset_id)
    row = await _one(session, dataset_id, group_id, principal)
    if not _editable(row, principal):
        raise DatasetGroupForbidden("only an admin can remove a public group")
    await session.delete(row)
    await session.flush()
    await _notify_definition(session, row)


async def _score(
    session: AsyncSession,
    dataset_id: UUID,
    principal: Principal | None,
    group: LeaderboardComparisonGroup,
    definition: dict[str, Any],
    scope: RoundScope,
    partition_id: str | None,
    limit: int,
    offset: int,
    sort: Sequence[SortKey],
    evidence: sa.CTE | None = None,
    automatic: bool = False,
) -> BenchmarkLeaderboardPage:
    """Score *group* over *scope*'s single pool, or *evidence* folded from it, as a
    custom group's page is scored."""

    async def partitions(families: dict[tuple[str, str], str]) -> dict[str, Any]:
        """The whole pool, keyed by the pool the scope names, is one partition."""
        return {"community": POOL_PARTITION}

    return await group_page(
        session,
        principal,
        group,
        GroupEvidence(
            owner_id=dataset_id,
            evidence=group_evidence(scope) if evidence is None else evidence,
            runs=[],
            visible_tasks=await _members(
                session, dataset_id, None if automatic else principal
            ),
            stored=[definition],
            partitions=partitions,
            run_pools=False,
            automatic=automatic,
        ),
        partition_id,
        limit,
        offset,
        sort=sort,
    )


async def preview_dataset_group(
    session: AsyncSession,
    dataset_id: UUID,
    principal: Principal,
    body: DatasetLeaderboardGroupWrite,
) -> BenchmarkLeaderboardPage:
    """Score an unsaved group of *body*'s kind as it would be saved, storing nothing."""
    current = await read_dataset_groups(session, dataset_id, principal)
    _validate(current, body.group, [])
    return await _score(
        session,
        dataset_id,
        principal,
        body.group,
        stored_definition(body.group, current.tasks),
        _scope(dataset_id, None, body.kind, principal.user_id),
        None,
        50,
        0,
        (),
        await dataset_read_evidence(
            session,
            dataset_id,
            _pool_creator(None, body.kind, principal.user_id),
            principal,
        ),
    )


async def readable_group(
    session: AsyncSession, dataset_id: UUID, principal: Principal, group_id: UUID
) -> LeaderboardGroup | None:
    """One group this viewer reads: a public group, the viewer's own custom group, or
    the automatic default group when the dataset has no saved public group."""
    if group_id == automatic_group_id(dataset_id):
        return await automatic_group(
            session, dataset_id, await _rows(session, dataset_id, principal)
        )
    rows = await _rows(session, dataset_id, principal, group_id=group_id)
    return rows[0] if rows else None


async def score_saved_group(
    session: AsyncSession,
    dataset_id: UUID,
    row: LeaderboardGroup,
    viewer: Principal | None,
    *,
    partition_id: str | None,
    limit: int,
    offset: int,
    sort: Sequence[SortKey] = (),
    evidence: sa.CTE | None = None,
) -> BenchmarkLeaderboardPage:
    """A saved group's page over its kind's pool (or *evidence*) as *viewer* sees the
    members; a board scores a public group as no one, a custom one as its creator."""
    return await _score(
        session,
        dataset_id,
        viewer,
        LeaderboardComparisonGroup.model_validate(row.definition),
        row.definition,
        _scope(dataset_id, row, row.kind, viewer.user_id if viewer else ""),
        partition_id,
        limit,
        offset,
        sort,
        evidence,
        automatic=row.system_key == AUTOMATIC_GROUP_KEY,
    )


async def dataset_group_page(
    session: AsyncSession,
    dataset_id: UUID,
    group_id: UUID,
    principal: Principal,
    *,
    partition_id: str | None,
    limit: int,
    offset: int,
    sort: Sequence[SortKey] = (),
) -> BenchmarkLeaderboardPage:
    """One saved group's ranked page, from the store when its rebuild left one this
    viewer may read; another user's custom group is not found."""
    row = await readable_group(session, dataset_id, principal, group_id)
    if row is None:
        raise CustomBenchmarkNotFound("no such leaderboard group")
    if stored := await stored_dataset_page(
        session,
        dataset_id,
        group_id,
        principal,
        partition_id=partition_id,
        sort=sort,
        offset=offset,
        limit=limit,
    ):
        from ge_api.services.leaderboard_workflows import attach_workflows

        if stored.workflows is None:
            viewer = None if row.kind == "public" else principal
            tasks = await _members(session, dataset_id, viewer)
            group = LeaderboardComparisonGroup.model_validate(row.definition)
            chosen = selected_families(
                saved_definitions([row.definition]), group, [(t,) for t in tasks]
            )
            families = set(chosen.values())
            attach_workflows(stored, (t for t in tasks if (t.org, t.name) in families))
        return stored
    page = await score_saved_group(
        session,
        dataset_id,
        row,
        principal,
        partition_id=partition_id,
        limit=limit,
        offset=offset,
        sort=sort,
        evidence=await dataset_read_evidence(
            session,
            dataset_id,
            _pool_creator(row, row.kind, principal.user_id),
            principal,
        ),
    )
    board = AnalyzeDatasetStats
    built = await session.scalar(
        sa.select(board.computed_at).where(
            board.dataset_id == dataset_id,
            board.group_id == group_id,
            board.partition_id == POOL_PARTITION[0],
        )
    )
    return page.model_copy(update={"board_computed_at": built})
