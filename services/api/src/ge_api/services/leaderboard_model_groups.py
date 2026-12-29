"""Pool proven eligible rounds into independent, fixed-task model group rows."""

import json
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    Task,
)
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelPage,
    LeaderboardModelRow,
    LeaderboardModelSettingsRead,
    LeaderboardModelSettingsWrite,
    LeaderboardModelSummary,
    ModelChoice,
    ModelGroupAudience,
    ModelIdentity,
)
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import (
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
    LeaderboardGroupTaskChoice,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    load_owned,
)
from ge_api.services.dataset_groups import DatasetGroupForbidden
from ge_api.services.dataset_leaderboard import community_scope, creator_scope
from ge_api.services.effective_effort import (
    effective_effort,
    logged_levels,
    mixed_label,
    observed_efforts,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_facets import FacetFilter, filtered_rows
from ge_api.services.leaderboard_groups import (
    benchmark_evidence,
    benchmark_member_families,
    group_evidence,
    harness_choices,
    merge_original_configurations,
    observed_configurations,
    projected_configuration_id,
    selected_family_rows,
    visible_benchmark_group_tasks,
)
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    ScoredConfiguration,
    leaderboard_row,
    rank_rows,
    sample_roots,
    score_samples,
)
from ge_api.services.leaderboard_sort import SortKey, order_page
from ge_api.services.leaderboard_workflows import (
    scored_workflows,
    workflow_descriptor,
)
from ge_api.services.model_setup_tables import SETUP_KINDS, setup_kind
from ge_api.services.ordinary_reader import reader_stored_page
from ge_api.services.pass_timing import pass_lap
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import (
    answer_from_store,
    benchmark_read_evidence,
    building_page,
    coverage_of,
    dataset_read_evidence,
    store_read,
    stored_columns,
    viewer_may_read_stored_page,
    viewer_reads_dataset_page,
)
from ge_api.services.task_access import is_live_public, newest_family_tasks
from ge_api.services.visibility import public_task_clause, visible_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True)
class ModelGroupOwner:
    """A benchmark's shared setup or one dataset audience's setup."""

    owner_id: UUID
    principal: Principal | None
    benchmark: CustomBenchmark | None = None
    kind: str = "custom"
    can_edit: bool = True
    member: bool = False

    def holds(self) -> sa.ColumnElement[bool]:
        """The settings row this reader may see."""
        if self.benchmark is not None:
            return LeaderboardModelSettings.custom_benchmark_id == self.owner_id
        clauses = [
            LeaderboardModelSettings.dataset_id == self.owner_id,
            LeaderboardModelSettings.kind == self.kind,
        ]
        if self.kind == "custom":
            assert self.principal is not None
            clauses.append(
                LeaderboardModelSettings.created_by == self.principal.user_id
            )
        return sa.and_(*clauses)

    def editable(self) -> bool:
        """Dataset write authority; benchmark routes check editors."""
        if self.principal is None:
            return False
        return (
            (self.benchmark is not None and self.can_edit)
            or self.benchmark is None
            and self.kind == "custom"
            or self.principal.is_admin
        )


@dataclass(frozen=True)
class ModelGroupContext:
    """A request's single eligible evidence source and visible family choices."""

    owner: ModelGroupOwner
    evidence: sa.CTE
    tasks: list[Task]
    row: LeaderboardModelSettings | None
    groups: list[LeaderboardModelGroupDefinition]
    #: Member families; a saved task outside them is dropped. None for a dataset.
    members: frozenset[tuple[str, str]] | None = None


# Review 4433117784: requests and rebuilds share this owner policy context.
# Scoring, ranking and evidence classification live in their shared services.
# Keeping the context helpers local preserves that single policy boundary.
async def model_group_context(
    session: AsyncSession, owner: ModelGroupOwner, evidence: sa.CTE | None = None
) -> ModelGroupContext:
    """Load one authorized evidence source, *evidence* when given, and the independent
    saved definitions."""
    if owner.benchmark is not None:
        # With no principal, the caller's evidence is the ordinary readers' (ADR-0056).
        if evidence is None:
            assert owner.principal is not None
            evidence = benchmark_evidence(owner.benchmark, owner.principal)
        tasks = await visible_benchmark_group_tasks(
            session, owner.benchmark, owner.principal
        )
        members: frozenset[tuple[str, str]] | None = await benchmark_member_families(
            session, owner.benchmark
        )
    else:
        members = None
        if owner.kind == "public":
            scope = community_scope(owner.owner_id)
        else:
            assert owner.principal is not None
            scope = creator_scope(owner.owner_id, owner.principal.user_id)
        if evidence is None:
            evidence = group_evidence(scope)
        tasks = list(
            await session.scalars(
                sa.select(Task)
                .join(
                    CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id
                )
                .where(
                    CanonicalDatasetTask.dataset_id == owner.owner_id,
                    public_task_clause()
                    if owner.kind == "public"
                    else visible_to(owner.principal),
                )
                .order_by(CanonicalDatasetTask.ordinal)
            )
        )
    saved = (
        await session.execute(
            sa.select(LeaderboardModelSettings, LeaderboardModelGroup.definition)
            .outerjoin(
                LeaderboardModelGroup,
                LeaderboardModelGroup.settings_id == LeaderboardModelSettings.id,
            )
            .where(owner.holds())
            .order_by(LeaderboardModelGroup.position)
            .execution_options(populate_existing=True)
        )
    ).all()
    row = saved[0][0] if saved else None
    groups = [
        LeaderboardModelGroupDefinition.model_validate(value)
        for _, value in saved
        if value is not None
    ]
    return ModelGroupContext(owner, evidence, tasks, row, groups, members)


async def saved_setup_ids(
    session: AsyncSession, owners: Mapping[ModelGroupAudience, ModelGroupOwner]
) -> dict[ModelGroupAudience, UUID]:
    """Each audience's saved setup, held groups or not; one with none is left out."""
    ids: dict[ModelGroupAudience, UUID] = {}
    for audience, owner in owners.items():
        setup = await session.scalar(
            sa.select(LeaderboardModelSettings.id).where(owner.holds())
        )
        if setup is not None:
            ids[audience] = setup
    return ids


async def default_audience(
    session: AsyncSession, owners: Mapping[ModelGroupAudience, ModelGroupOwner]
) -> ModelGroupAudience | None:
    """The first audience, in order, whose setup holds a saved model group is the one
    a leaderboard opens on; with none, it opens on Standard."""
    for audience, owner in owners.items():
        if await session.scalar(
            sa.select(
                sa.exists().where(
                    owner.holds(),
                    LeaderboardModelGroup.settings_id == LeaderboardModelSettings.id,
                )
            )
        ):
            return audience
    return None


def _definition(context: ModelGroupContext) -> dict[str, Any]:
    """The saved fixed task identities and ordered model definitions."""
    return {
        **(
            context.row.definition
            if context.row
            else {"task_ids": [], "task_families": {}}
        ),
        "groups": [group.model_dump(mode="json") for group in context.groups],
    }


def _group_definition_rows(
    groups: Sequence[LeaderboardModelGroupDefinition],
) -> sa.TableValuedAlias:
    """Bind all model-group definitions once for single-pass evidence classification."""
    rows = [
        group.model_dump(mode="json") | {"config_key": str(group.group_id)}
        for group in groups
    ]
    return (
        sa.func.jsonb_to_recordset(sa.literal(rows, JSONB))
        .table_valued(
            sa.column("config_key", sa.Text),
            sa.column("model_provider", sa.Text),
            sa.column("model_name", sa.Text),
            sa.column("reasoning_effort", sa.Text),
            sa.column("task_version_from", sa.Integer),
            sa.column("task_version_to", sa.Integer),
            sa.column("harness_versions", JSONB),
        )
        .render_derived(name="model_group_definitions", with_types=True)
    )


def _offered(context: ModelGroupContext) -> set[tuple[str, str]]:
    """The task families this viewer can choose from."""
    return {(task.org, task.name) for task in context.tasks}


def _version(context: ModelGroupContext) -> str:
    """An independent concurrency token unaffected by legacy leaderboard settings; on a
    benchmark it moves with the tasks on offer, so a stale editor's save is refused."""
    definition = _definition(context)
    if context.members is not None:
        definition["offered"] = [list(family) for family in sorted(_offered(context))]
    return canonical_run_group_digest(definition)


def _families(
    context: ModelGroupContext, definition: dict[str, Any]
) -> dict[tuple[str, str], str]:
    """Resolve the saved families, refusing a saved task the viewer cannot see and
    dropping one that left; a following setup also takes members added since."""
    visible = {(task.org, task.name) for task in context.tasks}
    current = {str(task.task_id): (task.org, task.name) for task in context.tasks}
    use_public_alias = context.owner.benchmark is not None and is_live_public(
        context.owner.benchmark
    )
    visible_id = (
        {key: str(task.task_id) for key, task in _newest_tasks(context).items()}
        if use_public_alias
        else {}
    )
    families = {}
    for task_id in definition["task_ids"]:
        value = definition.get("task_families", {}).get(str(task_id)) or current.get(
            str(task_id)
        )
        members = context.members
        # Review finding (PR 1472, a save made while a member is out drops its id) is
        # the owner's rule: a removed task behaves as if it was never there, so a save
        # stores the task list the editor shows, and a re-added task is not selected.
        if value is not None and members is not None and tuple(value) not in members:
            continue
        if value is None or tuple(value) not in visible:
            raise BenchmarkRevisionNotFound(
                "saved model-group tasks are unavailable; choose visible tasks"
            )
        family = tuple(value)
        families[family] = (
            visible_id.get(family, str(task_id))
            if use_public_alias and str(task_id) not in current
            else str(task_id)
        )
    if definition.get("follows_members"):
        for key, task in _newest_tasks(context).items():
            families.setdefault(key, str(task.task_id))
    if definition["task_ids"] and not families:
        raise BenchmarkRevisionNotFound(
            "every saved model-group task left the benchmark; choose current tasks"
        )
    return families


def setup_families(context: ModelGroupContext) -> dict[tuple[str, str], str]:
    """The saved setup's task families as its leaderboard rows score them."""
    return _families(context, _definition(context))


def group_comparison(
    group: LeaderboardModelGroupDefinition, task_ids: Sequence[UUID]
) -> LeaderboardComparisonGroup:
    """The evidence rule one model group applies over the setup's shared tasks."""
    return LeaderboardComparisonGroup(
        group_id=group.group_id,
        name=group.name,
        task_ids=list(task_ids),
        task_version_from=group.task_version_from,
        task_version_to=group.task_version_to,
        harness_versions=group.harness_versions,
    )


def _model_identity_key(identity: ModelIdentity) -> tuple[str, str, str]:
    """Order provider, model and effort lexically, treating missing effort as empty."""
    return (
        identity.model_provider,
        identity.model_name,
        identity.reasoning_effort or "",
    )


def _newest_tasks(context: ModelGroupContext) -> dict[tuple[str, str], Task]:
    """Each visible task family's newest version the viewer may read."""
    return newest_family_tasks(context.tasks)


def read_model_summary(context: ModelGroupContext) -> LeaderboardModelSummary:
    """Read the saved setup and its task count; the evidence CTE is never run here."""
    families = _newest_tasks(context)
    unavailable = False
    try:
        selected = _families(context, _definition(context))
    except BenchmarkRevisionNotFound:
        selected = {}
        unavailable = True
    return LeaderboardModelSummary(
        settings_id=context.row.id if context.row else None,
        version=_version(context),
        task_ids=[families[key].task_id for key in selected],
        groups=context.groups,
        archived=context.owner.benchmark is not None
        and context.owner.benchmark.archived_at is not None,
        editable=context.owner.editable(),
        unavailable=unavailable,
        task_count=len(families),
        workflows=workflow_descriptor(families[key] for key in selected),
    )


async def read_model_settings(
    session: AsyncSession, context: ModelGroupContext
) -> LeaderboardModelSettingsRead:
    """Read the saved setup and choices from the same authorized evidence source."""
    families = _newest_tasks(context)
    versions: dict[tuple[str, str], set[int]] = defaultdict(set)
    if families:
        family_rows = selected_family_rows({key: "" for key in families})
        for org, name, version in await session.execute(
            sa.select(Task.org, Task.name, Task.version)
            .join(
                family_rows,
                sa.and_(Task.org == family_rows.c.org, Task.name == family_rows.c.name),
            )
            .where(
                public_task_clause()
                if context.owner.benchmark is None and context.owner.kind == "public"
                else visible_to(context.owner.principal),
            )
        ):
            versions[org, name].add(version)
    tasks = [
        LeaderboardGroupTaskChoice(
            task_id=task.task_id,
            task_name=task.name,
            org=task.org,
            versions=sorted(versions[key] | {task.version}),
        )
        for key, task in families.items()
    ]
    configurations = await observed_configurations(session, context.evidence)
    harnesses, _models = harness_choices(configurations)
    observed = await observed_efforts(
        session, [c.config_digest for c in configurations if c.config_digest]
    )
    ran: dict[tuple[str, str, str | None], set[str]] = defaultdict(set)
    for c in configurations:
        key = (c.model_provider, c.model_name, c.reasoning_effort)
        ran[key] |= logged_levels(
            c.harness, c.model_name, observed.get(c.config_digest, ())
        )
    identities = [
        ModelChoice(
            model_provider=p,
            model_name=m,
            reasoning_effort=r,
            effective_reasoning_effort=None
            if r is None
            else effective_effort(r, levels),
        )
        for (p, m, r), levels in ran.items()
        if p and m
    ]
    identities.sort(key=_model_identity_key)
    return LeaderboardModelSettingsRead(
        **dict(read_model_summary(context)),
        tasks=tasks,
        task_versions=sorted({v for task in tasks for v in task.versions}),
        harness_versions=harnesses,
        models=identities,
    )


def validate_model_settings(
    context: ModelGroupContext, body: LeaderboardModelSettingsWrite
) -> dict[str, Any]:
    """Validate one shared task-family list and each group's inclusive boundaries."""
    if body.groups and not body.task_ids:
        raise CustomBenchmarkInvalid("select at least one shared task family")
    if len(set(body.task_ids)) != len(body.task_ids):
        raise CustomBenchmarkInvalid("select each task family once")
    tasks = {task.task_id: task for task in context.tasks}
    if not set(body.task_ids) <= tasks.keys():
        raise CustomBenchmarkInvalid("select visible task families")
    selected = {(tasks[tid].org, tasks[tid].name) for tid in body.task_ids}
    if len(selected) != len(body.task_ids):
        raise CustomBenchmarkInvalid("select each task family once")
    if len({g.group_id for g in body.groups}) != len(body.groups) or len(
        {g.name.strip().casefold() for g in body.groups}
    ) != len(body.groups):
        raise CustomBenchmarkInvalid("use unique group names and identities")
    for group in body.groups:
        group.name = group.name.strip()
        if (
            not group.name
            or not group.model_provider.strip()
            or not group.model_name.strip()
        ):
            raise CustomBenchmarkInvalid(
                "group name, model provider and model name are required"
            )
        if group.task_version_from > group.task_version_to:
            raise CustomBenchmarkInvalid(
                "task version range must be inclusive and ordered"
            )
        if not group.harness_versions or any(
            not name.strip()
            or not versions
            or any(not version.strip() for version in versions)
            or len(set(versions)) != len(versions)
            for name, versions in group.harness_versions.items()
        ):
            raise CustomBenchmarkInvalid(
                "select allowed harness versions for each group"
            )
    definition: dict[str, Any] = {
        "task_ids": [str(tid) for tid in body.task_ids],
        "task_families": {
            str(tid): [tasks[tid].org, tasks[tid].name] for tid in body.task_ids
        },
    }
    # Every task on offer means the whole benchmark, so new members join it; a narrower
    # selection, or a Library dataset's, stays the fixed list the editor saved.
    if context.members is not None and selected and selected == _offered(context):
        definition["follows_members"] = True
    return definition


async def write_model_settings(
    session: AsyncSession,
    context: ModelGroupContext,
    body: LeaderboardModelSettingsWrite,
) -> ModelGroupContext:
    """Replace only this independent setup while retaining stable group UUIDs."""
    if not context.owner.editable():
        raise DatasetGroupForbidden("only an admin can change public model groups")
    if body.version != _version(context):
        raise CustomBenchmarkConflict(
            "model-group settings changed; reload settings and try again"
        )
    definition = validate_model_settings(context, body)
    row = context.row
    definition_changed = (
        row is None or row.definition != definition or context.groups != body.groups
    )
    if row is None:
        assert context.owner.principal is not None
        row = LeaderboardModelSettings(
            custom_benchmark_id=context.owner.owner_id
            if context.owner.benchmark
            else None,
            dataset_id=None if context.owner.benchmark else context.owner.owner_id,
            kind="benchmark" if context.owner.benchmark else context.owner.kind,
            created_by=context.owner.principal.user_id,
            definition=definition,
        )
        session.add(row)
        await session.flush()
        if row.dataset_id is not None and row.kind == "custom":
            from ge_api.services.leaderboard_totals import unstore_new_creator

            await unstore_new_creator(
                session, row.dataset_id, context.owner.principal.user_id
            )
    row.definition = definition
    row.updated_at = datetime.now(UTC)
    existing = {
        group.group_id: group
        for group in await session.scalars(
            sa.select(LeaderboardModelGroup).where(
                LeaderboardModelGroup.settings_id == row.id
            )
        )
    }
    for position, group in enumerate(body.groups):
        stored = existing.pop(group.group_id, None)
        if stored is None:
            stored = LeaderboardModelGroup(
                settings_id=row.id,
                group_id=group.group_id,
                position=position,
                definition=group.model_dump(mode="json"),
            )
            session.add(stored)
        else:
            stored.position = position
            stored.definition = group.model_dump(mode="json")
    for removed in existing.values():
        await session.delete(removed)
    await session.flush()
    from ge_api.services.analyze_parts import DEFINITION
    from ge_api.services.analyze_rebuild import request_rebuilds
    from ge_api.services.leaderboard_model_refresh import mark_setups
    from ge_api.services.live_changes import notify_comparison_definition

    if definition_changed:
        await notify_comparison_definition(
            session,
            context.owner.owner_id,
            public=context.owner.benchmark is None and context.owner.kind == "public",
            recipients=(row.created_by,)
            if context.owner.benchmark is None and row.created_by is not None
            else (),
            benchmark=context.owner.benchmark,
        )
    # A changed definition: the stored page is the old setup's until the rebuild.
    await mark_setups(session, setup_kind(row), [row.id], DEFINITION)
    request_rebuilds(
        session, [(setup_kind(row), context.owner.owner_id)], cause="definition"
    )
    return ModelGroupContext(
        context.owner,
        context.evidence,
        context.tasks,
        row,
        body.groups,
        context.members,
    )


async def _stored_model_page(
    session: AsyncSession,
    context: ModelGroupContext,
    task_keys: Sequence[str],
    *,
    limit: int,
    offset: int,
    sort: Sequence[SortKey],
    filters: FacetFilter | None = None,
) -> LeaderboardModelPage | None:
    """The setup's stored page sorted and cut for this read; None when the live
    computation must answer (no saved setup, or a reason `store_read` logs)."""
    if context.row is None:
        return None
    kind = setup_kind(context.row)
    owner = (kind, context.owner.owner_id)
    table = SETUP_KINDS[kind].table
    # The flags come first, so a rebuild that commits between the two reads shows as
    # updating beside a newer page, never as current beside an older one (as Standard).
    flags = await scores_state(session, [UUID(key) for key in task_keys])
    benchmark, principal = context.owner.benchmark, context.owner.principal
    if (
        benchmark is not None
        and principal is not None
        and principal.user_id != benchmark.owner_id
    ):
        covered = await reader_stored_page(
            session,
            principal,
            benchmark.benchmark_id,
            context.row.id,
            flags,
            sort=sort,
            offset=offset,
            limit=limit,
            filters=filters,
        )
        if covered is not None:
            store_read(owner, "readers")
            return covered
    stored = (
        await session.execute(
            sa.select(*stored_columns(table)).where(
                table.settings_id == context.row.id, table.page.is_not(None)
            )
        )
    ).first()
    if stored is None or principal is None:
        store_read(owner, "unstored" if stored is None else "viewer")
        return None
    return await answer_from_store(
        session,
        stored,
        await reads_stored_setup(session, principal, context.owner.benchmark, stored),
        LeaderboardModelPage,
        owner,
        flags,
        sort=sort,
        offset=offset,
        limit=limit,
        table=table,
        filters=filters,
    )


async def reads_stored_setup(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark | None,
    stored: Any,
) -> bool:
    """Use Standard's checks, including `public_history`, on benchmarks.
    A dataset requires access to every covered trial and task."""
    coverage = coverage_of(stored)
    if coverage is None:
        return False
    if benchmark is not None:
        return await viewer_may_read_stored_page(
            session, principal, benchmark, coverage, include_history=True
        )
    return await viewer_reads_dataset_page(session, principal, coverage)


def _model_rows(
    groups: Sequence[LeaderboardModelGroupDefinition],
    task_keys: Sequence[str],
    scored: dict[str, ScoredConfiguration],
    merged: dict[str, list[Any]],
    *,
    round_group: UUID | None,
) -> list[BenchmarkLeaderboardRow]:
    """Project scored and empty groups with their saved identities and provenance."""
    aggregated: list[BenchmarkLeaderboardRow] = []
    for group in groups:
        identity = projected_configuration_id(
            json.dumps([group.model_provider, group.model_name, group.reasoning_effort])
        )
        if str(group.group_id) in scored:
            row = leaderboard_row(
                identity,
                scored[str(group.group_id)],
                task_keys,
                include_pass_at_1=True,
                round_group=round_group,
            )
            merge_original_configurations(
                row, merged[str(group.group_id)], scored[str(group.group_id)].observed
            )
        else:
            harnesses = group.harness_versions
            versions = {v for allowed in harnesses.values() for v in allowed}
            placeholder_config: dict[str, Any] = {
                "model_provider": group.model_provider,
                "model_name": group.model_name,
                "reasoning_effort": group.reasoning_effort or "",
                "harness": mixed_label(harnesses)
                if len(harnesses) > 1
                else next(iter(harnesses)),
                "harness_version": mixed_label(versions)
                if len(versions) > 1
                else next(iter(versions)),
                "agent_options": {},
            }
            # Review (a no-attempt group is not `unfinished`): rule 5 lightens the
            # figures so far, and this row has none, only dashes; the principal's rule
            # names rows with at least one finished attempt (plan 2026-11-02, Q2).
            row = LeaderboardModelRow(
                configuration_id=identity,
                configuration=public_configuration(placeholder_config, [], levels=()),
                mean_score=None,
                completed_rounds=0,
                task_count=len(task_keys),
                covered_tasks=0,
                next_round_covered_tasks=0,
                pass_at_k={},
                evidence=[],
                model_group_id=group.group_id,
                model_group_name=group.name,
            )
        aggregated.append(
            LeaderboardModelRow(
                **row.model_dump(exclude={"model_group_id", "model_group_name"}),
                model_group_id=group.group_id,
                model_group_name=group.name,
            ).with_included_effort(row.included_effort_label)
        )
    return aggregated


async def _read_evidence(
    session: AsyncSession, owner: ModelGroupOwner
) -> sa.CTE | None:
    """*owner*'s folded totals for a read; None, logged, where the live read answers."""
    if owner.benchmark is not None:
        assert owner.principal is not None
        return await benchmark_read_evidence(session, owner.benchmark, owner.principal)
    creator = ""
    if owner.kind == "custom":
        assert owner.principal is not None
        creator = owner.principal.user_id
    return await dataset_read_evidence(
        session, owner.owner_id, creator, owner.principal
    )


async def model_group_page(
    session: AsyncSession,
    context: ModelGroupContext,
    *,
    body: LeaderboardModelSettingsWrite | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: Sequence[SortKey] = (),
    include_usage: bool = True,
    use_prepared: bool = True,
    filters: FacetFilter | None = None,
) -> LeaderboardModelPage:
    """Score all groups once, rank complete groups globally, then order the page."""
    definition = (
        _definition(context) if body is None else validate_model_settings(context, body)
    )
    groups = context.groups if body is None else body.groups
    families = _families(context, definition)
    task_keys = list(families.values())
    workflow_tasks = [t for t in context.tasks if (t.org, t.name) in families]
    board_computed_at = None
    if body is None and use_prepared:
        stored = await _stored_model_page(
            session,
            context,
            task_keys,
            limit=limit,
            offset=offset,
            sort=sort,
            filters=filters,
        )
        if stored is not None:
            # Older pages omit the descriptor until rebuilt. Summaries supply modes.
            if stored.workflows is not None:
                stored.workflows = workflow_descriptor(
                    workflow_tasks, base=stored.workflows
                )
            return stored
        if context.row is not None and context.groups:
            kind = setup_kind(context.row)
            table = SETUP_KINDS[kind].table
            # Review (PR 04, a never-built setup no read marks stays Building) does not
            # hold: only a save creates a setup, marking it in its commit, only a build
            # clears `dirty` and it sets `computed_at`, and the score worker's start-up
            # backfill marks one saved before setups were stored.
            built, board_computed_at = (
                await session.execute(
                    sa.select(table.page.is_not(None), table.computed_at).where(
                        table.settings_id == context.row.id
                    )
                )
            ).one_or_none() or (False, None)
            # Review finding (PR 1382, an owner made active again keeps reading live)
            # needs a hand edit: no app path sets `is_active` or lifts a tombstone, and
            # production has no inactive owner (2026-11-02). A later data or definition
            # change marks the setup and rebuilds it.
            if not built and (context.row.dirty or context.row.computed_at is None):
                return building_page(
                    LeaderboardModelPage,
                    (kind, context.owner.owner_id),
                    "missing",
                    benchmark_id=context.owner.owner_id,
                    ignore_task_versions=True,
                    limit=limit,
                    offset=offset,
                )
    scored = {}
    merged: dict[str, list[Any]] = defaultdict(list)
    if groups and task_keys:
        # A read or preview the store does not answer scores the owner's folded totals.
        folded = await _read_evidence(session, context.owner) if use_prepared else None
        evidence = context.evidence if folded is None else folded
        family_rows = sa.select(selected_family_rows(families)).cte(
            "model_group_families"
        )
        selected = (
            sa.select(
                evidence,
                family_rows.c.alias.label("task_key"),
                evidence.c.task_id.label("executed_task_id"),
                evidence.c.config_digest.label("original_config_digest"),
                sa.literal(0).label("match_order"),
            )
            .select_from(evidence)
            .join(
                family_rows,
                sa.and_(
                    family_rows.c.org == evidence.c.task_org,
                    family_rows.c.name == evidence.c.family_name,
                ),
            )
            .cte("model_group_evidence")
            .prefix_with("MATERIALIZED")
        )
        definitions = _group_definition_rows(groups)
        config = selected.c.config
        harness = config["harness"].astext
        version = config["harness_version"].astext
        allowed = definitions.c.harness_versions
        # Review 4432851321: current evidence admission requires string reasoning;
        # retain nullable matching so null identities remain empty placeholders.
        # Review (#2315, move these predicates into `leaderboard_groups._exclusion`)
        # does not hold: `_exclusion` builds per-group exclusion reason strings with
        # `selected_runs` and `harness_models`, whereas `model_group_page` joins one
        # `model_group_definitions` relation across N groups with neither field.
        samples = (
            sa.select(selected, definitions.c.config_key)
            .select_from(selected)
            .join(
                definitions,
                sa.and_(
                    selected.c.executed_version.between(
                        definitions.c.task_version_from,
                        definitions.c.task_version_to,
                    ),
                    allowed.has_key(harness),
                    sa.type_coerce(
                        allowed.op("->", return_type=JSONB)(harness), JSONB
                    ).has_key(version),
                    config["model_provider"].astext == definitions.c.model_provider,
                    config["model_name"].astext == definitions.c.model_name,
                    config["reasoning_effort"].astext.is_not_distinct_from(
                        definitions.c.reasoning_effort
                    ),
                ),
            )
            .cte("model_group_samples")
        )
        scored = await score_samples(session, samples, task_keys)
        # Review (#2315, `root_rank == 1` in `score_samples` drops a second digest on
        # one `root_trial_id`) does not hold: `eligible_round_trials` emits at most one
        # row per `root_trial_id` and `model_group_definitions` keys each group once, so
        # `row.samples` retains every matched `(original_config_digest, config)` pair.
        for key, row in scored.items():
            merged[key] = list(
                {
                    sample["original_config_digest"]: sample["config"]
                    for sample in row.samples
                }.items()
            )
    aggregated = _model_rows(
        groups,
        task_keys,
        scored,
        merged,
        round_group=None if context.owner.benchmark else context.owner.owner_id,
    )
    ranked = rank_rows(aggregated)
    incomplete = [row for row in aggregated if not row.completed_rounds]
    roots = sample_roots(scored)
    workflows = await scored_workflows(
        session, workflow_tasks, [*ranked, *incomplete], roots
    )
    # Review (unfinished rows interleave under a column sort): by design. Rule 6, which
    # the principal confirmed, keeps them after ranked rows in rank order while a column
    # sort places them by their value.
    # Review (off-page unfinished rows keep no usage, PR 1404): stands. Only a live call
    # with more groups than its limit leaves one off the page; the stored page holds
    # every group (limit=len(groups)), production's one page has 4, and the model view
    # never reads `incomplete`.
    ranked = filtered_rows(ranked, filters)
    incomplete = filtered_rows(incomplete, filters)
    page = await order_page(
        session,
        ranked + incomplete,
        roots,
        sort,
        offset=offset,
        limit=limit,
        include_usage=include_usage,
    )
    updating, stale = await scores_state(session, [UUID(key) for key in task_keys])
    return LeaderboardModelPage(
        items=cast(list[LeaderboardModelRow], page),
        total=len(ranked) + len(incomplete),
        limit=limit,
        offset=offset,
        benchmark_id=context.owner.owner_id,
        revision=canonical_run_group_digest(
            {**definition, "groups": [g.model_dump(mode="json") for g in groups]}
        ),
        revisions=[],
        incomplete=cast(list[LeaderboardModelRow], incomplete),
        unresolved_group_ids=[],
        ignore_task_versions=True,
        scores_updating=updating,
        scores_stale=stale,
        board_computed_at=board_computed_at,
        workflows=workflows,
    ).with_scored(aggregated, task_keys)


@dataclass(frozen=True)
class ReaderModelPage:
    """A benchmark setup's page as its ordinary readers see it (None when they have
    none) and the families it compares."""

    page: LeaderboardModelPage | None
    compared: list[UUID]


async def build_reader_model_page(
    session: AsyncSession, benchmark: CustomBenchmark
) -> ReaderModelPage | None:
    """Score a setup from its benchmark's ordinary readers' folded totals, with their
    task and run access; None while their answer is not fresh."""
    from ge_api.services.leaderboard_totals import reader_folded_evidence

    evidence = await reader_folded_evidence(session, benchmark.benchmark_id)
    if evidence is None:
        return None
    owner = ModelGroupOwner(benchmark.benchmark_id, None, benchmark)
    context = await model_group_context(session, owner, evidence)
    if context.row is None or not context.groups:
        return ReaderModelPage(None, [])
    try:
        # `_families` raises, as the owner's build does, for a task the readers lack.
        families = _families(context, _definition(context))
        page = await model_group_page(
            session, context, limit=max(1, len(context.groups)), use_prepared=False
        )
    except BenchmarkRevisionNotFound:
        return ReaderModelPage(None, [])
    return ReaderModelPage(page, [UUID(key) for key in families.values()])


async def store_model_group_settings(
    session: AsyncSession, settings_row: LeaderboardModelSettings
) -> bool:
    """Build and store a setup's page and board on one session, outside a rebuild."""
    return await (
        await build_model_group_settings(session, settings_row, ask_reader_rebuild=True)
    )(session)


async def build_model_group_settings(
    session: AsyncSession,
    settings_row: LeaderboardModelSettings,
    *,
    ask_reader_rebuild: bool = False,
) -> Callable[[AsyncSession], Awaitable[bool]]:
    """Build a setup's page and board as its viewer sees them; the result stores them,
    and a setup with no viewer or revision keeps no row."""
    from ge_api.services.analyze_stats import build_model_setup
    from ge_api.services.leaderboard_model_refresh import (
        read_setup_build_snapshot,
        setup_definition_digest,
    )
    from ge_api.services.leaderboard_totals import Owner, folded_evidence

    snapshot = await read_setup_build_snapshot(session, settings_row)
    principal: Principal | None = None
    benchmark = None
    available = True
    if settings_row.custom_benchmark_id is not None:
        benchmark = await session.get(CustomBenchmark, settings_row.custom_benchmark_id)
        assert benchmark is not None
        principal = await DatabasePrincipalRepository.read_principal(
            session, benchmark.owner_id
        )
        try:
            if principal is None:
                raise CustomBenchmarkNotFound("no active owner")
            benchmark = await load_owned(
                session, principal, settings_row.custom_benchmark_id, edit=False
            )
        except CustomBenchmarkNotFound:
            available = False
    elif settings_row.kind == "custom":
        principal = await DatabasePrincipalRepository.read_principal(
            session, settings_row.created_by or ""
        )
        available = principal is not None
    page = None
    compared: list[UUID] = []
    windows: dict[UUID, tuple[int, int]] = {}
    if available:
        owner_id = settings_row.custom_benchmark_id or settings_row.dataset_id
        assert owner_id is not None
        owner = ModelGroupOwner(owner_id, principal, benchmark, settings_row.kind)
        totals: Owner
        if benchmark is not None:
            totals = ("benchmark", owner_id, "")
        elif settings_row.kind == "custom":
            totals = ("dataset", owner_id, settings_row.created_by or "")
        else:
            totals = ("dataset", owner_id, "")
        context = await model_group_context(
            session, owner, await folded_evidence(session, totals)
        )
        if context.row is not None:
            snapshot = replace(
                snapshot,
                definition_digest=canonical_run_group_digest(_definition(context)),
            )
        # The board counts failures in the windows this read saw, as the page does.
        windows = {
            group.group_id: (group.task_version_from, group.task_version_to)
            for group in context.groups
        }
        if context.groups:
            try:
                # `_families` raises, as the page does, for an unavailable saved task.
                families = _families(context, _definition(context))
                compared = [UUID(key) for key in families.values()]
                with pass_lap("leaderboard"):
                    page = await model_group_page(
                        session,
                        context,
                        limit=max(1, len(context.groups)),
                        use_prepared=False,
                    )
            except BenchmarkRevisionNotFound:
                page = None
    if snapshot.definition_digest is None:
        snapshot = replace(
            snapshot,
            definition_digest=await setup_definition_digest(session, settings_row.id),
        )
    return await build_model_setup(
        session,
        settings_row,
        principal,
        page,
        compared,
        windows=windows,
        snapshot=snapshot,
        ask_reader_rebuild=ask_reader_rebuild,
    )
