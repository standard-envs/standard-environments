"""Community campaigns: start, join, end and read them. A join is an ordinary run group
with a server-set `campaign_id`, so every launch rule comes along unchanged."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, get_args
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from ge_api.db.base import in_arrays, uuid_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Dataset,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.schemas import (
    RUN_GROUP_SUBSET_LIMIT,
    CampaignJoinRead,
    CampaignJoinRequest,
    CampaignRead,
    CampaignStartRequest,
    CampaignTaskRead,
    JobEnvSelectorVariant,
    Page,
    RunGroupLaunchRequest,
    RunGroupRead,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
)
from ge_api.services.benchmark_access import private_group, unapproved_group
from ge_api.services.campaign_cells import (
    LIVE_STATUSES,
    PINNED_STATUSES,
    adopt_returned_locked,
    adopt_returned_tiles_locked,
    carried_grade_counts,
    contributor_ref,
    follow_new_versions,
    hold_campaigns,
    open_cell,
    readopt_open_returned,
    recount_campaigns,
    returned_finished_tiles,
)
from ge_api.services.campaign_comparison import comparison_campaign_targets
from ge_api.services.campaign_predicates import someone_else_in
from ge_api.services.campaign_source import (
    CampaignNotFound as CampaignNotFound,
)
from ge_api.services.campaign_source import (
    CampaignSource as CampaignSource,
)
from ge_api.services.credentials import read_credential
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    campaign_judge_refusal,
    is_round_model,
    launch_options,
    reasoning_effort_kwarg,
    same_judge,
    same_judge_selectors,
    same_options,
)
from ge_api.services.harness_releases import freeze_launch_versions
from ge_api.services.lock_order import (
    library_score_is_fenced,
    lock_campaigns,
    note_key_shares,
)
from ge_api.services.run_groups import (
    ExecutionSnapshot,
    RunGroupForbidden,
    RunGroupRefused,
    execution_snapshot,
    request_group_cancel,
)
from ge_api.services.task_access import public_benchmark
from ge_api.services.visibility import (
    campaign_readable,
    carried_tile,
    carried_trial_clause,
    public_task_clause,
    public_task_trial_clause,
)
from ge_cli_core.models.model_shapes import (
    is_self_hosted_alias,
    is_self_hosted_model,
)
from ge_core.harbor.compaction import compaction_values
from ge_core.harbor.harness_releases import UNPINNED_VERSION
from ge_core.harbor.launch_options import provider_row_for_harness
from ge_core.harbor.provider_support import compaction_setting_for
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role

if TYPE_CHECKING:
    from ge_api.services.round_completion import RoundGap

#: Carried tiles per insert: each binds 12 values, and asyncpg allows 32,767 in one.
_CARRY_BATCH = 2_000

#: Starts one run group for a campaign; the router binds the launch's dependencies.
Launch = Callable[[RunGroupSubmitRequest, UUID], Awaitable[RunGroupRead]]

#: What a setup locks that a trial is compared by: its options as the trial records
#: them, its judge selectors, its attempts per task and its compaction (`_compacts`).
_Locked = tuple[Mapping[str, Any], Mapping[str, str], int, int | str | None]

#: A start left on, before its launch reads a window: it compacts wherever one lands.
_WHERE_WINDOW = "window"

#: Every judge selector a launch can carry, read from the accepted selector shapes.
_JUDGE_SELECTORS = frozenset(
    name
    for variant in get_args(JobEnvSelectorVariant.__value__)
    for name in variant.model_fields
)


class CampaignRefused(RunGroupRefused):
    """A campaign rule refused the request; it answers as any launch refusal does."""


class _LateReturnedScoreRefused(CampaignRefused):
    """A returned tile's own campaign score landed before this join bound its group."""


class CampaignDuplicate(Exception):
    """A live campaign already holds this setup: it, and what the pick changes."""

    def __init__(self, campaign_id: UUID, differences: list[str]) -> None:
        """Keep the campaign to land on and the setup fields that differ from it."""
        super().__init__("a campaign already holds this model and version")
        self.campaign_id = campaign_id
        self.differences = differences


@dataclass(frozen=True, slots=True)
class _Join:
    """One range landing on one campaign, with the identity its launch must match."""

    campaign_id: UUID
    source: CampaignSource
    task_total: int
    key: str
    from_ordinal: int
    to_ordinal: int
    harness: str
    version: str
    provider: str
    model: str
    run: RunGroupLaunchRequest
    #: The count a join's form showed, or the tasks a start asks for at most.
    max_tasks: int | None = None
    #: The only tasks it may claim: a converted round's, or Use latest version's.
    only: frozenset[UUID] | None = None
    #: The ones the round misses, claimed before a task it covered on another setup.
    first: frozenset[UUID] = frozenset()


def _launch_target(run: RunGroupLaunchRequest) -> tuple[str, str]:
    """The one harness and model a campaign launch names, or a refusal."""
    if run.targets is not None and len(run.targets) == 1:
        return run.targets[0].harness, run.targets[0].provider_model_id
    if not run.targets and len(run.agents) == 1 and len(run.models or []) == 1:
        return run.agents[0], (run.models or [])[0]
    raise CampaignRefused("a campaign runs one harness on one model")


def neutral_model(harness: str, model: str) -> tuple[str, str]:
    """The provider and model a launch names, the same on an API key and a sign-in; a
    stored job's string differs by route, so the launch's own target is what is read."""
    row = provider_row_for_harness(harness)
    prefix, separator, name = model.partition("/")
    if row is not None and (
        not separator or prefix in (row.harbor_model_prefix, *row.earlier_prefixes)
    ):
        return row.harbor_model_prefix, name if separator else prefix
    if not separator:
        raise CampaignRefused(f"{model} does not name its provider")
    return prefix, name


def resolved_setup(
    snapshot: ExecutionSnapshot,
    *,
    provider: str,
    model: str,
) -> dict[str, Any]:
    """What a launched job resolved to, as a named list, since a snapshot also holds
    credential ids and sandbox fields; continuation is each task's own, so not here."""
    harness = snapshot.targets[0][0]
    options = dict(snapshot.agent_kwargs)
    # Review finding shown invalid: sampling and sandbox fields stay out of this lock.
    # Sampling reaches only a self-hosted route, which a campaign refuses, and the
    # sandbox only feeds the group fingerprint: a trial's environment records its type
    # and source build alone. An own-key build is always locked; an older lock lacks
    # it and reads as None, as a run that froze none does.
    build = dict(snapshot.model_build)
    return {
        "compaction": build.get("compaction"),
        "context_length": build.get("context_length"),
        "harness": harness,
        "harness_version": dict(snapshot.harness_versions).get(harness),
        "provider": provider,
        "model": model,
        "reasoning_effort": options.pop("reasoning_effort", None),
        "options": options,
        "n_attempts": snapshot.n_attempts,
        "judge": {k: v for k, v in snapshot.env if k in _JUDGE_SELECTORS},
        "lane": snapshot.environment,
    }


def locked_compaction(
    run: RunGroupLaunchRequest, harness: str, locked: Mapping[str, Any] | None
) -> RunGroupLaunchRequest:
    """A join takes the lock's compaction, off unless the start compacted, so no join
    records another configuration; a start (no lock yet) keeps its own pick."""
    if locked is None:
        return run
    off = {} if locked.get("compaction") else {harness: False}
    return run.model_copy(update={"compaction": off})


def _picked_setup(run: RunGroupLaunchRequest) -> dict[str, Any]:
    """The lockable fields of a start before it launches, to say how it differs."""
    options = {name: str(value) for name, value in run.agent_options.items()}
    effort = options.pop("reasoning_effort", None) or run.model_effort
    # Only an off is certain before launch: an on compacts only where a window lands.
    off = {"compaction": False} if False in run.compaction.values() else {}
    return {
        "reasoning_effort": effort,
        "options": options,
        "n_attempts": run.n_attempts,
        "judge": run.env.as_mapping(),
        "lane": run.sandbox.provider,
        **off,
    }


def _differences(locked: Mapping[str, Any], other: Mapping[str, Any]) -> list[str]:
    """The locked fields in `other` whose values differ from `locked`; a judge is
    compared as trials record it, its model and reasoning level included."""

    def same(name: str) -> bool:
        """Whether `other` keeps the locked value of this field."""
        if name == "judge":
            return same_judge_selectors(locked.get(name) or {}, other[name])
        if name == "compaction" and other[name] is False:
            return not locked.get(name)
        return bool(locked.get(name) == other[name])

    return sorted(name for name in other if not same(name))


async def _refuse_unsupported(
    session: AsyncSession, principal: Principal, run: RunGroupLaunchRequest, model: str
) -> None:
    """Refuse what a campaign cannot lock or publish, before anything is written."""
    if run.skill_overlay_id is not None or run.use_active_skill:
        raise CampaignRefused("a private skill overlay cannot join a campaign")
    if run.task_drafts:
        raise CampaignRefused("a task draft cannot join a campaign")
    if is_self_hosted_model(model) or is_self_hosted_alias(model):
        raise CampaignRefused("a campaign cannot run on a self-hosted model")
    if judge_refused := campaign_judge_refusal(run.env.as_mapping()):
        raise CampaignRefused(judge_refused)
    if run.credential_id is None:
        raise CampaignRefused("a campaign runs on your own API key or sign-in")
    # Review finding shown invalid: this reads ownership, not a credential's health. The
    # launch still refuses a dead one and its claims go back, which handles a mistake
    # and is no rate limit: a healthy key churns the same rows by joining and giving
    # back, and no incident asks for more.
    credential = await read_credential(
        session, credential_id=run.credential_id, user_id=principal.user_id
    )
    if credential.provider is CredentialProvider.SELF_HOSTED or credential.kind not in (
        CredentialKind.API_KEY,
        CredentialKind.API_PROXY,
        CredentialKind.OAUTH_SUBSCRIPTION,
    ):
        raise CampaignRefused("a campaign runs on an API key or a sign-in")
    if run.judge_credential_id is not None:
        await read_credential(
            session, credential_id=run.judge_credential_id, user_id=principal.user_id
        )


async def _task_total(session: AsyncSession, source: CampaignSource) -> int:
    """The benchmark's task count: a dataset with a member that is not public, or a
    custom benchmark that is not published and live, refuses a campaign."""
    if source.custom_benchmark_id is not None:
        return await _published_task_total(session, source.custom_benchmark_id)
    dataset_id = source.dataset_id
    total, public = (
        await session.execute(
            sa.select(sa.func.count(), sa.func.count().filter(public_task_clause()))
            .select_from(CanonicalDatasetTask)
            .join(
                Task,
                sa.and_(
                    Task.task_id == CanonicalDatasetTask.task_id,
                    Task.digest == CanonicalDatasetTask.task_digest,
                ),
            )
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
        )
    ).one()
    if total == 0:
        raise CampaignNotFound(f"no benchmark {dataset_id}")
    if public != total:
        raise CampaignRefused("only a public benchmark can have a campaign")
    return total


async def _published_task_total(session: AsyncSession, benchmark_id: UUID) -> int:
    """A published custom benchmark's member count; one that is private, archived or
    deleting answers as missing, so the refusal says nothing about it."""
    published = await session.scalar(
        sa.select(CustomBenchmark.benchmark_id).where(
            CustomBenchmark.benchmark_id == benchmark_id, public_benchmark()
        )
    )
    if published is None:
        raise CampaignNotFound(f"no Community benchmark {benchmark_id}")
    total = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
    )
    if not total:
        raise CampaignRefused("this benchmark has no tasks")
    return total


async def _pin(session: AsyncSession, campaign_id: UUID, benchmark_id: UUID) -> int:
    """Copy a custom benchmark's members, in order from 0, as the campaign's open tiles,
    in one statement; returns how many, which is the campaign's task total."""
    # Review finding shown invalid: pins carry no per-user cap or retention. A start
    # needs a runnable credential and submits a run group, the pin is the campaign's
    # task list, and no cap ships without a measured reason (production's only
    # Community benchmark pins 275 tasks).
    ordinal = sa.func.row_number().over(order_by=CustomBenchmarkTask.ordinal) - 1
    pinned = await session.execute(
        insert(CampaignTask).from_select(
            ["campaign_id", "task_id", "ordinal", "task_name", "state"],
            sa.select(
                sa.literal(campaign_id, sa.Uuid),
                CustomBenchmarkTask.task_id,
                ordinal,
                Task.name,
                sa.literal("open"),
            )
            .join(
                Task,
                sa.and_(
                    Task.task_id == CustomBenchmarkTask.task_id,
                    Task.digest == CustomBenchmarkTask.task_digest,
                ),
            )
            .where(CustomBenchmarkTask.benchmark_id == benchmark_id),
        )
    )
    return int(pinned.rowcount)  # type: ignore[attr-defined]


def _this_join(join: _Join, user_id: str) -> tuple[sa.ColumnElement[bool], ...]:
    """The claims one person's join key holds on one campaign."""
    return _join_claims(join.campaign_id, join.key, user_id)


def _join_claims(
    campaign_id: UUID, key: str, user_id: str
) -> tuple[sa.ColumnElement[bool], ...]:
    """The claims *user_id*'s join under *key* holds on *campaign_id*."""
    return (
        CampaignTask.campaign_id == campaign_id,
        CampaignTask.join_key == key,
        CampaignTask.contributor_user_id == user_id,
    )


def campaign_launch_key(campaign_id: UUID, key: str) -> str:
    """The run group key a join under *key* is stored with."""
    return f"campaign:{campaign_id}:{key}"


def _launch_key(join: _Join) -> str:
    """The run group's key, so a repeat of a join replays the group it made."""
    return campaign_launch_key(join.campaign_id, join.key)


async def _replay(
    session: AsyncSession, join: _Join, principal: Principal
) -> CampaignJoinRead | None:
    """What this join already launched, when its group exists."""
    group_id = await session.scalar(
        sa.select(RunGroup.group_id).where(
            RunGroup.campaign_id == join.campaign_id,
            RunGroup.submitted_by == principal.user_id,
            RunGroup.idempotency_key == _launch_key(join),
        )
    )
    if group_id is None:
        return None
    members = join.source.members(join.campaign_id)
    claimed, last = (
        await session.execute(
            sa.select(
                sa.func.count(RunGroupJob.task_id), sa.func.max(members.c.ordinal)
            )
            .join(members, members.c.task_id == RunGroupJob.task_id)
            .where(RunGroupJob.group_id == group_id)
        )
    ).one()
    return CampaignJoinRead(
        campaign_id=join.campaign_id,
        group_id=group_id,
        claimed=claimed,
        last_ordinal=last,
    )


async def held_claims(
    session: AsyncSession, campaign_id: UUID, key: str, user_id: str
) -> list[tuple[UUID, int]]:
    """Each task, with its ordinal, that *user_id*'s join under *key* claimed on
    *campaign_id*, in ordinal order; a repeat of that join replays these."""
    rows = await session.execute(
        sa.select(CampaignTask.task_id, CampaignTask.ordinal)
        .where(*_join_claims(campaign_id, key, user_id))
        .order_by(CampaignTask.ordinal)
    )
    return [(task_id, ordinal) for task_id, ordinal in rows]


async def _held_claim_generations(
    session: AsyncSession, join: _Join, principal: Principal
) -> tuple[list[tuple[UUID, int]], dict[UUID, tuple[datetime, int]], bool]:
    """Unbound tasks this join claimed earlier, with `(claimed_at, return_count)`, and
    whether it holds any claim a run group already bound."""
    held = (
        await session.execute(
            sa.select(
                CampaignTask.task_id,
                CampaignTask.ordinal,
                CampaignTask.claimed_at,
                CampaignTask.return_count,
                CampaignTask.state,
                CampaignTask.group_id,
            )
            .where(*_this_join(join, principal.user_id))
            .order_by(CampaignTask.ordinal)
        )
    ).all()
    rows = [row for row in held if row.state == "claimed" and row.group_id is None]
    tasks = [(row.task_id, row.ordinal) for row in rows]
    generations = {
        row.task_id: (row.claimed_at, row.return_count)
        for row in rows
        if row.claimed_at is not None
    }
    return tasks, generations, len(rows) < len(held)


async def _hold_open(session: AsyncSession, join: _Join) -> str:
    """Refuse a closed campaign and hold it open until this commit: a key share blocks
    an end's row lock and lets a recount through, so a big join never holds one up."""
    status = await session.scalar(
        sa.select(Campaign.status)
        .where(Campaign.campaign_id == join.campaign_id)
        .with_for_update(read=True, key_share=True)
    )
    note_key_shares(session, [join.campaign_id])
    if status is None or status not in PINNED_STATUSES:
        raise CampaignRefused(f"this campaign is {status}")
    return status


async def _preclaim_returned(
    session: AsyncSession, join: _Join, principal: Principal
) -> set[UUID]:
    """Lock returned candidates in the range or `only` set, or this join's unbound
    claims, and restore any whose campaign score landed; caller holds `_hold_open`."""
    in_scope = (
        CampaignTask.task_id == sa.any_(uuid_array(join.only))
        if join.only is not None
        else CampaignTask.ordinal.between(join.from_ordinal, join.to_ordinal)
    )
    # Review finding shown invalid: locking every returned tile in range is deliberate.
    # The caller commits these restores before it claims, so the locks last one short
    # transaction, and restoring each scored tile is how a join learns no open task
    # is left unpaid.
    candidates = (
        await session.execute(
            sa.select(CampaignTask.campaign_id, CampaignTask.task_id)
            .where(
                CampaignTask.campaign_id == join.campaign_id,
                CampaignTask.return_count > 0,
                sa.or_(
                    sa.and_(CampaignTask.state == "open", in_scope),
                    sa.and_(
                        *_this_join(join, principal.user_id),
                        CampaignTask.state == "claimed",
                        CampaignTask.group_id.is_(None),
                    ),
                ),
            )
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask)
        )
    ).all()
    pairs = [(cid, tid) for cid, tid in candidates]
    restored = await adopt_returned_locked(session, pairs, datetime.now(UTC))
    if restored:
        # The claim writes only campaign_tasks and campaigns, which queue no score, so
        # the recount's projection, run after the key share, locks no families.
        await recount_campaigns(session, restored)
    return restored


def _matching_claim_stamps(
    stamps: Mapping[UUID, datetime],
) -> sa.ColumnElement[bool]:
    """Match exact `(task_id, claimed_at)` pairs from one claim generation."""
    pairs = list(stamps.items())
    return in_arrays(
        (CampaignTask.task_id, CampaignTask.claimed_at),
        uuid_array(task_id for task_id, _ in pairs),
        sa.literal(
            [claimed_at for _, claimed_at in pairs],
            sa.ARRAY(sa.DateTime(timezone=True)),
        ),
    )


async def _lock_generation_claims(
    session: AsyncSession,
    join: _Join,
    user_id: str,
    generations: Mapping[UUID, tuple[datetime, int]],
    *,
    returned_only: bool = False,
) -> list[tuple[UUID, int]]:
    """Lock still-unbound claims matching this exact launch generation in `ordinal`
    order, returning `(task_id, return_count)` for each still-held row."""
    stamps = {
        task_id: claimed_at
        for task_id, (claimed_at, return_count) in generations.items()
        if not returned_only or return_count > 0
    }
    if not stamps:
        return []
    rows = (
        await session.execute(
            sa.select(CampaignTask.task_id, CampaignTask.return_count)
            .where(
                *_this_join(join, user_id),
                CampaignTask.state == "claimed",
                CampaignTask.group_id.is_(None),
                *((CampaignTask.return_count > 0,) if returned_only else ()),
                _matching_claim_stamps(stamps),
            )
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask)
        )
    ).all()
    return [(task_id, return_count) for task_id, return_count in rows]


def _claimable(join: _Join, members: sa.Subquery) -> sa.ColumnElement[bool]:
    """Select open tasks within the range or the explicit set a join may claim."""
    taken = sa.exists().where(
        CampaignTask.campaign_id == join.campaign_id,
        CampaignTask.task_id == members.c.task_id,
        CampaignTask.state != "open",
    )
    # A saved comparison's round can have fewer tasks than the benchmark, so a
    # converted start claims the round's tasks by id.
    wanted_here = (
        members.c.task_id == sa.any_(uuid_array(join.only))
        if join.only is not None
        else members.c.ordinal.between(join.from_ordinal, join.to_ordinal)
    )
    return sa.and_(wanted_here, ~taken)


async def _claim(
    session: AsyncSession,
    join: _Join,
    principal: Principal,
    *,
    check_returned: bool = False,
) -> tuple[list[tuple[UUID, int]], dict[UUID, tuple[datetime, int]], set[UUID]]:
    """Claim the range's open tasks in order, up to one launch or the join's count;
    caller already holds `_hold_open`."""
    display_name = await session.scalar(
        sa.select(User.display_name).where(User.user_id == principal.user_id)
    )
    now = await database_now(session)
    members = join.source.members(join.campaign_id)
    fields = {
        "campaign_id": sa.literal(join.campaign_id, sa.Uuid),
        "task_id": members.c.task_id,
        "ordinal": members.c.ordinal,
        "task_name": members.c.task_name,
        "state": sa.literal("claimed"),
        "contributor_user_id": sa.literal(principal.user_id),
        "contributor_ref": sa.literal(
            contributor_ref(join.campaign_id, principal.user_id)
        ),
        "contributor_label": sa.literal(
            contributor_label(display_name, attributed=True)
        ),
        "join_key": sa.literal(join.key),
        "claimed_at": sa.literal(now, sa.DateTime(timezone=True)),
    }
    gap_first = sa.case(
        (members.c.task_id == sa.any_(uuid_array(join.first)), 0), else_=1
    )
    open_tasks = (
        sa.select(*fields.values())
        .select_from(members)
        .where(_claimable(join, members))
        .order_by(gap_first, members.c.ordinal)
    )
    wanted = min(RUN_GROUP_SUBSET_LIMIT, join.max_tasks or RUN_GROUP_SUBSET_LIMIT)
    tasks: list[tuple[UUID, int]] = []
    generations: dict[UUID, tuple[datetime, int]] = {}
    restored: set[UUID] = set()
    # An overlapping join waits on the key, then finds the row no longer open. The next
    # statement sees its commit, so this ends with a full launch or nothing open.
    while len(tasks) < wanted and await session.scalar(sa.select(open_tasks.exists())):
        statement = insert(CampaignTask).from_select(
            list(fields), open_tasks.limit(wanted - len(tasks))
        )
        rows = (
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[CampaignTask.campaign_id, CampaignTask.task_id],
                    set_={
                        **{
                            name: statement.excluded[name]
                            for name in (
                                "state",
                                "contributor_user_id",
                                "contributor_ref",
                                "contributor_label",
                                "join_key",
                                "claimed_at",
                            )
                        },
                        "updated_at": now,
                    },
                    where=CampaignTask.state == "open",
                ).returning(
                    CampaignTask.task_id,
                    CampaignTask.ordinal,
                    CampaignTask.claimed_at,
                    CampaignTask.return_count,
                )
            )
        ).all()
        if check_returned:
            returned = [
                (join.campaign_id, task_id)
                for task_id, _, _, return_count in rows
                if return_count > 0
            ]
            if returned:
                adopted = await adopt_returned_tiles_locked(session, returned, now)
                if adopted:
                    restored.add(join.campaign_id)
                    adopted_ids = {task_id for _, task_id in adopted}
                    rows = [row for row in rows if row[0] not in adopted_ids]
        tasks.extend((task_id, ordinal) for task_id, ordinal, _, _ in rows)
        generations.update(
            {
                task_id: (claimed_at, return_count)
                for task_id, _, claimed_at, return_count in rows
                if claimed_at is not None
            }
        )
    if restored:
        await recount_campaigns(session, restored)
    return sorted(tasks, key=lambda r: r[1]), generations, restored


async def _open_count(session: AsyncSession, join: _Join) -> int:
    """How many of the benchmark's tasks nobody holds, for a refused range."""
    held = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CampaignTask)
        .where(
            CampaignTask.campaign_id == join.campaign_id, CampaignTask.state != "open"
        )
    )
    return join.task_total - (held or 0)


async def _empty_range(session: AsyncSession, join: _Join) -> CampaignRefused:
    """Build the range refusal with the campaign-wide count."""
    return CampaignRefused(
        f"no open task in this range; {await _open_count(session, join)} still open"
    )


async def _release(
    session: AsyncSession,
    join: _Join,
    principal: Principal,
    generations: Mapping[UUID, tuple[datetime, int]],
    now: datetime,
) -> None:
    """Give back only this launch's still-unbound claim generations."""
    stamps = {task_id: stamp for task_id, (stamp, _) in generations.items()}
    if not stamps:
        return
    freed = await session.scalars(
        sa.update(CampaignTask)
        .where(
            *_this_join(join, principal.user_id),
            CampaignTask.state == "claimed",
            CampaignTask.group_id.is_(None),
            _matching_claim_stamps(stamps),
        )
        .values(**open_cell(now))
        .returning(CampaignTask.task_id)
    )
    await follow_new_versions(session, [(join.campaign_id, task) for task in freed])


async def _release_after_late_score(
    session: AsyncSession,
    join: _Join,
    principal: Principal,
    generations: Mapping[UUID, tuple[datetime, int]],
) -> None:
    """Roll back a late-scored join's launch, restore its matching returned claims while
    the campaign is live, release only its remaining unbound claims, and commit."""
    await session.rollback()
    live = await session.scalar(
        sa.select(Campaign.campaign_id)
        .where(
            Campaign.campaign_id == join.campaign_id,
            Campaign.status.in_(LIVE_STATUSES),
        )
        .with_for_update(read=True, key_share=True)
    )
    if live is not None:
        note_key_shares(session, [live])
    locked_claims = await _lock_generation_claims(
        session, join, principal.user_id, generations
    )
    now = datetime.now(UTC)
    restored: set[UUID] = set()
    if live is not None:
        returned_tiles = [
            (join.campaign_id, task_id)
            for task_id, return_count in locked_claims
            if return_count > 0
        ]
        restored = await adopt_returned_locked(session, returned_tiles, now)
    await _release(session, join, principal, generations, now)
    if restored:
        await recount_campaigns(session, restored)
    await session.commit()


async def _launched_snapshot(
    session: AsyncSession, group: RunGroupRead
) -> ExecutionSnapshot:
    """What the group's jobs resolved to; `finalize_run_group` proved they all agree."""
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == group.children[0].job_id)
        .options(
            selectinload(JobSubmission.env),
            selectinload(JobSubmission.credentials),
            selectinload(JobSubmission.gateway_route),
        )
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise CampaignRefused("the launch left no job to read its setup from")
    return execution_snapshot(job)


async def _bind(
    session: AsyncSession,
    join: _Join,
    principal: Principal,
    group_id: UUID,
    generations: Mapping[UUID, tuple[datetime, int]],
) -> int:
    """Point this join's exact claim generation at its run group, unbound or already
    bound there by a repeat of its key."""
    stamps = {task_id: stamp for task_id, (stamp, _) in generations.items()}
    if not stamps:
        return 0
    bound = await session.execute(
        sa.update(CampaignTask)
        .where(
            *_this_join(join, principal.user_id),
            CampaignTask.state == "claimed",
            # A repeat of the same key re-binds the rows its first call bound here.
            sa.or_(CampaignTask.group_id.is_(None), CampaignTask.group_id == group_id),
            _matching_claim_stamps(stamps),
            CampaignTask.task_id == RunGroupJob.task_id,
            RunGroupJob.group_id == group_id,
        )
        .values(
            group_id=group_id,
            job_id=RunGroupJob.job_id,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    return int(bound.rowcount)  # type: ignore[attr-defined]


async def _claim_launch_bind(
    session: AsyncSession,
    join: _Join,
    principal: Principal,
    launch: Launch,
    locked: Mapping[str, Any] | None,
) -> tuple[CampaignJoinRead, dict[str, Any]]:
    """Claim and commit first, so overlapping joiners never wait on a long launch, then
    launch and bind in one commit. A refusal gives the claims back and re-raises."""
    # Imported here because the projection reaches this module through the boards.
    from ge_api.services.score_projection import project_before_locks

    live = await _hold_open(session, join) in LIVE_STATUSES
    if live:
        # The preclaim commits before the claim, so a claim waiting on a tile holds no
        # returned tile the preclaim locked.
        await _preclaim_returned(session, join, principal)
        await session.commit()
        await project_before_locks(session)
        live = await _hold_open(session, join) in LIVE_STATUSES
    restored: set[UUID] = set()
    tasks, generations, bound = await _held_claim_generations(session, join, principal)
    # An earlier request under this key commits its group with its bound claims, so a
    # join holding only bound claims asks for that run again instead of claiming more.
    if (
        not tasks
        and bound
        and locked is not None
        and (replayed := await _replay(session, join, principal)) is not None
    ):
        return replayed, dict(locked)
    if not tasks:
        tasks, generations, restored = await _claim(
            session, join, principal, check_returned=live
        )
    if not tasks:
        refusal = await _empty_range(session, join)
        if restored:
            await session.commit()
        raise refusal
    await session.commit()
    try:
        # The claim is visible now; update the starter's answer with it so a slow
        # launch does not leave a stale End control, and release the claims on error.
        await store_starter_may_end(session, join.campaign_id)
        await session.commit()
        group = await launch(
            RunGroupSubmitRequest(
                **join.source.launch_fields(),
                selection=RunGroupSubsetSelection(
                    mode="subset", task_ids=[task_id for task_id, _ in tasks]
                ),
                idempotency_key=_launch_key(join),
                # An unpinned campaign keeps the joiner's own pick; any release counts.
                run=locked_compaction(
                    join.run
                    if join.version == UNPINNED_VERSION
                    else join.run.model_copy(
                        update={"harness_versions": {join.harness: join.version}}
                    ),
                    join.harness,
                    locked,
                ),
            ),
            join.campaign_id,
        )
        # Review finding shown invalid: a refusal below leaves no run behind.
        # `submit_group` commits nothing and jobs dispatch on commit, so `_release`'s
        # rollback removes the group and its jobs, as the refused-join tests assert.
        setup = resolved_setup(
            await _launched_snapshot(session, group),
            provider=join.provider,
            model=join.model,
        )
        if join.version == UNPINNED_VERSION:
            # Whatever release the launch froze, an unpinned campaign counts it.
            setup = {**setup, "harness_version": (locked or {}).get("harness_version")}
        if locked is not None and (differ := _differences(locked, setup)):
            raise CampaignRefused(
                f"this campaign's setup is locked; {', '.join(differ)} differ"
            )
        # Review finding shown invalid: no repoint holds a family while it waits on this
        # campaign, since the launch's run group key-share locks the benchmark row to
        # commit and the repoint's first FOR UPDATE waits on it. An end takes no
        # benchmark lock, so this join projects its families before the key share.
        await project_before_locks(session)
        bind_status = await _hold_open(session, join)
        if bind_status in LIVE_STATUSES:
            held_returned = await _lock_generation_claims(
                session,
                join,
                principal.user_id,
                generations,
                returned_only=True,
            )
            if await returned_finished_tiles(
                session,
                [(join.campaign_id, task_id) for task_id, _ in held_returned],
            ):
                raise _LateReturnedScoreRefused(
                    "this join lost its claims; try the range again"
                )
        if await _bind(session, join, principal, group.group_id, generations) != len(
            tasks
        ):
            raise CampaignRefused("this join lost its claims; try the range again")
        await recount_campaigns(session, {join.campaign_id})
    except _LateReturnedScoreRefused:
        await _release_after_late_score(session, join, principal, generations)
        await store_starter_may_end(session, join.campaign_id)
        await session.commit()
        raise
    except Exception:
        await session.rollback()
        await _release(session, join, principal, generations, datetime.now(UTC))
        await session.commit()
        await store_starter_may_end(session, join.campaign_id)
        await session.commit()
        raise
    result = CampaignJoinRead(
        campaign_id=join.campaign_id,
        group_id=group.group_id,
        claimed=len(tasks),
        last_ordinal=tasks[-1][1],
    )
    return result, setup


async def _reserve(
    session: AsyncSession,
    principal: Principal,
    body: CampaignStartRequest,
    source: CampaignSource,
    *,
    provider: str,
    model: str,
    harness: str,
    version: str,
    effort: str | None,
    task_total: int,
    prime: Callable[[], Awaitable[None]] | None = None,
) -> UUID:
    """Write the campaign as `starting` so the unique index decides who holds the setup;
    a loser lands on a live holder, with what its pick changes, or else retries."""
    retry = "this setup's campaign is starting or just closed; try again"

    async def existing_conflict() -> CampaignDuplicate | CampaignRefused | None:
        """Read the holder for this setup and build its existing refusal."""
        holder = (
            await session.execute(
                sa.select(Campaign.campaign_id, Campaign.status, Campaign.setup).where(
                    source.matches(),
                    Campaign.harness == harness,
                    Campaign.harness_version == version,
                    Campaign.provider == provider,
                    Campaign.model == model,
                    Campaign.status.in_(PINNED_STATUSES),
                )
            )
        ).one_or_none()
        if holder is None:
            return None
        if holder.status == "starting":
            return CampaignRefused(retry)
        return CampaignDuplicate(
            holder.campaign_id, _differences(holder.setup, _picked_setup(body.run))
        )

    if prime is not None:
        if (conflict := await existing_conflict()) is not None:
            raise conflict
        # The price primer may commit its reads. The unique insert follows it.
        await prime()

    campaign = Campaign(
        dataset_id=source.dataset_id,
        custom_benchmark_id=source.custom_benchmark_id,
        started_by=principal.user_id,
        status="starting",
        setup={},
        harness=harness,
        harness_version=version,
        provider=provider,
        model=model,
        reasoning_effort=effort,
        task_total=task_total,
    )
    session.add(campaign)
    try:
        await session.flush()
        campaign_id = campaign.campaign_id
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise (await existing_conflict() or CampaignRefused(retry)) from exc
    return campaign_id


async def _pinned(session: AsyncSession, join: _Join, benchmark_id: UUID) -> _Join:
    """Pin the members as they are now and make the pin's size the task total, since an
    edit between the count and the pin may have changed it."""
    # Review finding shown invalid: copying before the launch's FOR SHARE lock is safe.
    # The launch reads only the pin, so a start racing an admin edit ends as if it ran
    # just before the edit, and the edit reaches the next campaign.
    # Review finding shown invalid: no campaign is reserved mid-push. Its insert's
    # foreign key share-locks the benchmark row a push holds FOR UPDATE, so it waits
    # for the push or commits before the push scans campaigns, and then this hold
    # orders the copy against the push's campaign lock.
    await _hold_open(session, join)
    total = await _pin(session, join.campaign_id, benchmark_id)
    if total == 0:
        raise CampaignRefused("this benchmark has no tasks")
    if total != join.task_total:
        await session.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == join.campaign_id)
            .values(task_total=total)
        )
    return replace(join, task_total=total)


async def _carry_rows(
    session: AsyncSession,
    campaign_id: UUID,
    source: CampaignSource,
    covered: Sequence[tuple[UUID, UUID]],
    harness: str,
    version: str,
    options: Mapping[str, Any],
    judge: Mapping[str, str],
    compaction: int | str | None,
) -> dict[UUID, dict[str, Any]]:
    """Prepare the finished tile values for scores matching the campaign's setup."""
    trial_tasks = {trial_id: task_id for task_id, trial_id in covered}
    if not trial_tasks:
        return {}
    # Review finding shown invalid: a regrade landing between a caller's read and this
    # write leaves a tile the next sweep reopens or follows (`_refollow_carried`), and
    # a published campaign reads live trials, so no stale score outlasts a pass.
    members = source.members(campaign_id)
    listed = {
        task_id: (ordinal, name)
        for task_id, ordinal, name in await session.execute(
            sa.select(members.c.task_id, members.c.ordinal, members.c.task_name).where(
                members.c.task_id == sa.any_(uuid_array(set(trial_tasks.values())))
            )
        )
    }
    config = Trial.evaluation_config
    outcomes = await session.execute(
        sa.select(
            TrialOutcome.trial_id,
            TrialOutcome.job_id,
            TrialOutcome.score_reward,
            TrialOutcome.finished_at,
            TrialOutcome.contributor_user_id,
            User.display_name,
            config["agent_options"],
            config["judge"],
            config["model_parameters"]["compact_at"].as_integer(),
        )
        # Review finding shown invalid: a finished tile needs a contributor (the tile
        # CHECK), production has no eligible trial without one (2026-11-06), and a task
        # this join drops stays claimable, so its campaign still completes.
        .join(User, User.user_id == TrialOutcome.contributor_user_id)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .where(
            TrialOutcome.trial_id == sa.any_(uuid_array(trial_tasks)),
            TrialOutcome.score_reward.is_not(None),
            # `campaign_job` opens a tile's run only while every signed-in user may
            # read it, so a score on a replaced version shows with its run closed.
            carried_trial_clause(source.custom_benchmark_id),
            # A pooled row admits several releases and options; a campaign runs one
            # release, except an unpinned campaign, which counts any it records.
            config["harness"].astext == harness,
            sa.or_(
                sa.literal(version == UNPINNED_VERSION),
                config["harness_version"].astext == version,
            ),
        )
        .order_by(TrialOutcome.finished_at, TrialOutcome.trial_id)
    )
    tiles: dict[UUID, dict[str, Any]] = {}
    for (
        trial_id,
        job_id,
        reward,
        finished_at,
        user_id,
        credit,
        recorded,
        graded_by,
        compact_at,
    ) in outcomes:
        task_id = trial_tasks[trial_id]
        fits = (
            _fits(harness, options, recorded)
            and same_judge(judge, graded_by)
            and _same_compaction(harness, compaction, compact_at)
        )
        if task_id not in listed or task_id in tiles or not fits:
            continue
        ordinal, name = listed[task_id]
        tiles[task_id] = {
            "campaign_id": campaign_id,
            "task_id": task_id,
            "ordinal": ordinal,
            "task_name": name,
            "state": "finished",
            "contributor_user_id": user_id,
            "contributor_ref": contributor_ref(campaign_id, user_id),
            "contributor_label": contributor_label(credit, attributed=True),
            "trial_id": trial_id,
            "job_id": job_id,
            "reward": reward,
            "finished_at": finished_at,
        }
    return tiles


async def _carry(
    session: AsyncSession,
    campaign_id: UUID,
    source: CampaignSource,
    covered: Sequence[tuple[UUID, UUID]],
    harness: str,
    version: str,
    options: Mapping[str, Any],
    judge: Mapping[str, str],
    compaction: int | str | None,
    *,
    skip_locked: bool = False,
) -> int:
    """Write matching scores onto open tiles, credited to each trial's submitter."""
    tiles = await _carry_rows(
        session,
        campaign_id,
        source,
        covered,
        harness,
        version,
        options,
        judge,
        compaction,
    )
    # A restore gives a tile its own group finished back to it; no carry fills one.
    own = await returned_finished_tiles(session, [(campaign_id, t) for t in tiles])
    # Upserted by ordinal, the order every tile lock takes, not in score order.
    rows = sorted(
        (tile for task_id, tile in tiles.items() if (campaign_id, task_id) not in own),
        key=lambda tile: tile["ordinal"],
    )
    if skip_locked:
        return await _carry_unheld(session, rows)
    filled = 0
    for start in range(0, len(rows), _CARRY_BATCH):
        written = await session.execute(
            _fill_open(insert(CampaignTask).values(rows[start : start + _CARRY_BATCH]))
        )
        filled += int(written.rowcount)  # type: ignore[attr-defined]
    return filled


def _fill_open(statement: Insert) -> Insert:
    """The upsert that writes a carried score onto a tile only while it is open."""
    return statement.on_conflict_do_update(
        index_elements=[CampaignTask.campaign_id, CampaignTask.task_id],
        set_={
            **{
                column: statement.excluded[column]
                for column in (
                    "state",
                    "contributor_user_id",
                    "contributor_ref",
                    "contributor_label",
                    "trial_id",
                    "job_id",
                    "reward",
                    "finished_at",
                )
            },
            # A task given back keeps why while open; a finished tile keeps
            # this field for the not-counted mark only.
            "last_failure": None,
        },
        where=CampaignTask.state == "open",
    )


async def _carry_unheld(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> int:
    """The sweep's carry, tile by tile in ordinal order: it never holds a later tile
    while it waits; a tile another transaction holds or wrote is carried next pass."""
    filled = 0
    for row in rows:
        tile = (
            CampaignTask.campaign_id == row["campaign_id"],
            CampaignTask.task_id == row["task_id"],
        )
        locked = await session.scalar(
            sa.select(CampaignTask.task_id)
            .where(*tile)
            .with_for_update(skip_locked=True)
        )
        if locked is not None:
            statement = _fill_open(insert(CampaignTask).values(row))
        elif await session.scalar(sa.select(CampaignTask.task_id).where(*tile)):
            continue
        else:
            # Waits only on another transaction's insert of this tile, then leaves it.
            statement = (
                insert(CampaignTask)
                .values(row)
                .on_conflict_do_nothing(
                    index_elements=[CampaignTask.campaign_id, CampaignTask.task_id]
                )
            )
        written = await session.execute(statement)
        filled += int(written.rowcount)  # type: ignore[attr-defined]
    return filled


def _fits(
    harness: str, options: Mapping[str, Any], recorded: Mapping[str, Any] | None
) -> bool:
    """Whether a trial's `recorded` options are this setup's `options`, as text; a
    trial's continuation is its task's own setting, so either record fits."""
    # A campaign runs no overlay, so a trial recording one is another setup.
    return same_options(harness, _as_text(options), "", _as_text(recorded or {}))


def _as_text(options: Mapping[str, Any]) -> dict[str, str]:
    """Option values as text, the form a stored setup keeps them in."""
    # Review finding shown invalid: a launch option is a str, int, bool or enum
    # (`LaunchOptionKind`), and a setup stores `str(value)`, so both sides agree.
    return {name: str(value) for name, value in options.items()}


def _locked_options(setup: Mapping[str, Any]) -> dict[str, Any]:
    """A stored setup's options as a trial records them, reasoning level included."""
    options = dict(setup["options"])
    if setup["reasoning_effort"] is not None:
        options[reasoning_effort_kwarg(setup["harness"])] = setup["reasoning_effort"]
    return options


def _followable_open(tile: Any) -> sa.ColumnElement[bool]:
    """An open tile or unbound claim whose release may have its row locked."""
    return sa.or_(
        tile.state == "open",
        sa.and_(tile.state == "claimed", tile.group_id.is_(None)),
    )


def _event_score_tiles(jobs: Any, families: Collection[tuple[str, str]]) -> sa.Subquery:
    """Find open tiles through the jobs and families that made scores newly visible."""
    scored = sa.select(
        TrialOutcome.task_id,
        TrialOutcome.task_digest,
        TrialOutcome.task_org,
        TrialOutcome.task_name,
        TrialOutcome.task_version,
        sa.func.coalesce(TrialOutcome.root_agent_job_id, TrialOutcome.job_id).label(
            "agent_job_id"
        ),
    ).where(
        TrialOutcome.authoritative,
        TrialOutcome.eligible,
        TrialOutcome.score_reward.is_not(None),
    )
    probes = [scored.where(TrialOutcome.job_id == sa.any_(jobs))]
    if families:
        orgs, names = zip(*sorted(families), strict=True)
        texts = sa.ARRAY(sa.Text)
        family_orgs = sa.literal(list(orgs), texts)
        family_names = sa.literal(list(names), texts)
        probes.append(
            scored.where(
                in_arrays(
                    (TrialOutcome.task_org, TrialOutcome.task_name),
                    family_orgs,
                    family_names,
                )
            )
        )
    outcomes = sa.union_all(*probes).cte("event_outcomes").prefix_with("MATERIALIZED")
    run_family = sa.select(
        outcomes.c.task_org.label("org"),
        outcomes.c.task_name.label("name"),
        outcomes.c.task_version.label("version"),
    )
    returned = sa.select(
        TaskRunReturn.parent_org,
        TaskRunReturn.parent_name,
        TaskRunReturn.parent_version,
    ).join(
        outcomes,
        sa.and_(
            outcomes.c.task_id == TaskRunReturn.fork_task_id,
            outcomes.c.task_digest == TaskRunReturn.fork_digest,
        ),
    )
    library_families = [run_family, returned]
    if families:
        library_families.append(
            sa.select(
                TaskRunReturn.parent_org,
                TaskRunReturn.parent_name,
                TaskRunReturn.parent_version,
            ).where(
                in_arrays(
                    (TaskRunReturn.parent_org, TaskRunReturn.parent_name),
                    family_orgs,
                    family_names,
                )
            )
        )
    library = sa.union(*library_families).subquery("event_library_families")
    member = aliased(Task)
    materialized = aliased(CampaignTask)
    library_tiles = (
        sa.select(Campaign.campaign_id, CanonicalDatasetTask.task_id)
        .select_from(library)
        .join(
            member,
            sa.and_(
                member.org == library.c.org,
                member.name == library.c.name,
                member.version >= library.c.version,
            ),
        )
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == member.task_id)
        .join(Campaign, Campaign.dataset_id == CanonicalDatasetTask.dataset_id)
        .outerjoin(
            materialized,
            sa.and_(
                materialized.campaign_id == Campaign.campaign_id,
                materialized.task_id == CanonicalDatasetTask.task_id,
            ),
        )
        .where(
            Campaign.status.in_(LIVE_STATUSES),
            sa.or_(materialized.task_id.is_(None), _followable_open(materialized)),
        )
    )
    community_tiles = (
        sa.select(Campaign.campaign_id, CampaignTask.task_id)
        .select_from(outcomes)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == outcomes.c.agent_job_id,
        )
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptExecution.group_id)
        .join(Campaign, Campaign.custom_benchmark_id == RunGroup.custom_benchmark_id)
        .join(CampaignTask, CampaignTask.campaign_id == Campaign.campaign_id)
        .join(
            member,
            sa.and_(
                member.task_id == CampaignTask.task_id,
                member.org == outcomes.c.task_org,
                member.name == outcomes.c.task_name,
                member.version >= outcomes.c.task_version,
            ),
        )
        .where(
            Campaign.status.in_(LIVE_STATUSES),
            _followable_open(CampaignTask),
            ~private_group(),
            ~unapproved_group(),
        )
    )
    return sa.union(library_tiles, community_tiles).subquery("event_open_tiles")


def _outside_score_reads(
    open_tasks: sa.Subquery,
) -> tuple[sa.Select[Any], sa.Select[Any]]:
    """Read the eligible direct and returned-fork scores for these exact tiles."""
    config = Trial.evaluation_config
    # Aliased, since the public-pool rule below reads `Task` as the trial's own task.
    tile, ran = aliased(Task, name="tile_task"), aliased(Task, name="ran_task")
    # "Ran in the benchmark": a run group every reader of a custom benchmark sees, as a
    # convert carries, or the dataset's public pool.
    shared = sa.exists().where(
        RunGroupAttemptExecution.job_id
        == sa.func.coalesce(TrialOutcome.root_agent_job_id, TrialOutcome.job_id),
        RunGroup.group_id == RunGroupAttemptExecution.group_id,
        RunGroup.custom_benchmark_id == Campaign.custom_benchmark_id,
        ~private_group(),
        ~unapproved_group(),
    )
    counts = (
        TrialOutcome.authoritative,
        TrialOutcome.eligible,
        TrialOutcome.score_reward.is_not(None),
        # A finished tile names who ran it (the tile CHECK).
        TrialOutcome.contributor_user_id.is_not(None),
    )

    def scored(version: Any) -> sa.Select[Any]:
        """Each open task with a column for the score read beside it, counted at
        `version` of its family, with the score's own family for its lock."""
        return (
            sa.select(
                Campaign,
                open_tasks.c.task_id.label("tile_id"),
                TrialOutcome.trial_id,
                version.label("scored_version"),
                TrialOutcome.finished_at.label("scored_at"),
                config["model_name"].astext.label("scored_model"),
                config["agent_options"].label("scored_options"),
                config["judge"].label("scored_judge"),
                TrialOutcome.task_org.label("source_org"),
                TrialOutcome.task_name.label("source_name"),
                config["model_parameters"]["compact_at"]
                .as_integer()
                .label("scored_compact_at"),
            )
            .join(open_tasks, open_tasks.c.campaign_id == Campaign.campaign_id)
            .join(tile, tile.task_id == open_tasks.c.task_id)
        )

    # Whatever version it ran, up to the tile's: the leaderboard counts those.
    # `carried_lineage` in `campaign_cells.py` keeps a carry on these same two arms.
    own = (
        scored(TrialOutcome.task_version)
        .join(
            TrialOutcome,
            sa.and_(
                TrialOutcome.task_org == tile.org,
                TrialOutcome.task_name == tile.name,
                TrialOutcome.task_version <= tile.version,
                *counts,
            ),
        )
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        # As both leaderboards require: the run's bytes are a version a task row names.
        .join(
            ran,
            sa.and_(ran.task_id == Trial.task_id, ran.digest == Trial.task_digest),
        )
    )
    # The Library leaderboard also counts a returned fork's run on its parent, at the
    # parent's version (`run_family`); a Community score runs in the benchmark's group.
    returned = (
        scored(TaskRunReturn.parent_version)
        .join(
            TaskRunReturn,
            sa.and_(
                TaskRunReturn.parent_org == tile.org,
                TaskRunReturn.parent_name == tile.name,
                TaskRunReturn.parent_version <= tile.version,
            ),
        )
        .join(
            Trial,
            sa.and_(
                Trial.task_id == TaskRunReturn.fork_task_id,
                Trial.task_digest == TaskRunReturn.fork_digest,
            ),
        )
        .join(TrialOutcome, sa.and_(TrialOutcome.trial_id == Trial.trial_id, *counts))
        .where(Campaign.custom_benchmark_id.is_(None))
    )
    # Review findings shown invalid (2026-11-12, production): model, options and
    # judge stay in Python, as this read returned about 360 rows in under 700 ms
    # for six live campaigns; and no lane is matched, as every adopted trial
    # carried the digest its campaign already held for that image kind.
    kept = (
        # The rule `_carry` writes by, so the first score kept can be written.
        carried_trial_clause(Campaign.custom_benchmark_id),
        config["harness"].astext == Campaign.harness,
        sa.or_(
            Campaign.harness_version == UNPINNED_VERSION,
            config["harness_version"].astext == Campaign.harness_version,
        ),
        config["model_provider"].astext == Campaign.provider,
        config["reasoning_effort"].astext
        == sa.func.coalesce(Campaign.reasoning_effort, PROVIDER_DEFAULT),
        sa.case(
            (Campaign.custom_benchmark_id.is_not(None), shared),
            else_=public_task_trial_clause(),
        ),
    )
    return own.where(*kept), returned.where(*kept)


def _pick_outside_scores(
    rows: list[Any],
    starting: _Locked | None = None,
    *,
    follow_session: AsyncSession | None = None,
    refused_grades: Mapping[tuple[UUID, UUID, UUID], Any] | None = None,
) -> dict[UUID, tuple[Campaign, dict[UUID, UUID]]]:
    """Keep the newest version's first score that fits each exact campaign setup."""
    # A fix's own score comes before an earlier version's, then the earliest.
    unfinished = datetime.max.replace(tzinfo=UTC)
    rows.sort(
        key=lambda row: (
            row[0].campaign_id,
            row[1],
            -row[3],
            row[4] or unfinished,
            row[2],
        )
    )
    found: dict[UUID, tuple[Campaign, dict[UUID, UUID]]] = {}
    for (
        campaign,
        task_id,
        trial_id,
        _,
        _,
        model_name,
        recorded,
        graded_by,
        source_org,
        source_name,
        compact_at,
    ) in rows:
        options, judge, attempts, compaction = starting or _locked(
            campaign.setup, campaign.harness
        )
        _, picked = found.setdefault(campaign.campaign_id, (campaign, {}))
        if (
            # A tile of several attempts is their mean, which one outside run is not.
            attempts == 1
            and task_id not in picked
            and is_round_model(f"{campaign.provider}/{campaign.model}", model_name)
            and same_judge(judge, graded_by)
            and _fits(campaign.harness, options, recorded)
            and _same_compaction(campaign.harness, compaction, compact_at)
        ):
            if refused_grades:
                refused = refused_grades.get((campaign.campaign_id, task_id, trial_id))
                if refused is not None and not carried_grade_counts(refused):
                    continue
            if (
                follow_session is not None
                and campaign.dataset_id is not None
                and not library_score_is_fenced(
                    follow_session, (source_org, source_name), campaign.dataset_id
                )
            ):
                # A close without queued scores leaves the source locks to replay.
                # In the reviewed Community case, the still-published source group
                # grants trial access even after the task leaves its member list.
                raise RuntimeError("Library score needs a fenced follow")
            picked[task_id] = trial_id
    return found


@dataclass(frozen=True, slots=True)
class FollowScoreCandidates:
    """Tile follow keys and comparison targets found in their shared snapshot."""

    ordinary: set[tuple[UUID, UUID]]
    outside: dict[tuple[UUID, UUID], int | None]
    setup_campaigns: set[UUID]
    comparison_campaigns: set[UUID]


async def follow_score_candidates(
    session: AsyncSession,
    touched: sa.Subquery,
    setup_carries: sa.Select[Any],
    jobs: Any,
    families: Collection[tuple[str, str]],
    *,
    unfenced_return: sa.ColumnElement[bool] | None = None,
) -> FollowScoreCandidates:
    """Read follow keys and affected comparison ids in one statement."""
    score_rows = sa.union_all(
        *_outside_score_reads(_event_score_tiles(jobs, families))
    ).subquery()
    detail = (
        score_rows.c.trial_id,
        score_rows.c.scored_version,
        score_rows.c.scored_at,
        score_rows.c.scored_model,
        score_rows.c.scored_options,
        score_rows.c.scored_judge,
        score_rows.c.source_org,
        score_rows.c.source_name,
        score_rows.c.scored_compact_at,
    )
    no_score = tuple(sa.cast(sa.null(), column.type) for column in detail)
    arms = [
        sa.select(
            score_rows.c.campaign_id,
            score_rows.c.tile_id,
            *detail,
            sa.literal("outside").label("kind"),
        ),
        sa.select(
            touched.c.campaign_id,
            touched.c.task_id,
            *no_score,
            sa.literal("ordinary"),
        ),
        setup_carries.add_columns(*no_score, sa.literal("setup")),
        comparison_campaign_targets(
            JobSubmission.job_id == sa.any_(jobs), families
        ).add_columns(sa.cast(sa.null(), sa.Uuid), *no_score, sa.literal("comparison")),
    ]
    merged = sa.union_all(*arms).subquery()
    fields: tuple[sa.ColumnElement[Any] | type[Campaign], ...] = (
        Campaign,
        merged.c.tile_id,
        *(merged.c[column.key] for column in detail),
        merged.c.kind,
        CampaignTask.ordinal.label("tile_ordinal"),
    )
    candidates = merged.join(
        Campaign, merged.c.campaign_id == Campaign.campaign_id
    ).outerjoin(
        CampaignTask,
        sa.and_(
            merged.c.kind == "outside",
            Campaign.custom_benchmark_id.is_not(None),
            CampaignTask.campaign_id == merged.c.campaign_id,
            CampaignTask.task_id == merged.c.tile_id,
        ),
    )
    if unfenced_return is None:
        query = sa.select(*fields).select_from(candidates)
    else:
        # The check shares the candidates' snapshot and survives an empty candidate set.
        checked = sa.select(unfenced_return.label("unfenced_return")).subquery()
        query = sa.select(*fields, checked.c.unfenced_return).select_from(
            checked.outerjoin(candidates, sa.true())
        )
    rows = (await session.execute(query)).all()
    if unfenced_return is not None and rows[0].unfenced_return:
        raise RuntimeError(
            "a fork returned while the campaign follow planned its locks"
        )
    ordinary = {
        (row[0].campaign_id, row.tile_id) for row in rows if row.kind == "ordinary"
    }
    setup_campaigns = {row[0].campaign_id for row in rows if row.kind == "setup"}
    comparison_campaigns = {
        row[0].campaign_id for row in rows if row.kind == "comparison"
    }
    scores = [row for row in rows if row.kind == "outside"]
    ordinals = {(row[0].campaign_id, row.tile_id): row.tile_ordinal for row in scores}
    winners = _pick_outside_scores([row[: 2 + len(detail)] for row in scores])
    outside = {
        (campaign_id, tile_id): ordinals[(campaign_id, tile_id)]
        for campaign_id, (_, picked) in winners.items()
        for tile_id in picked
    }
    return FollowScoreCandidates(
        ordinary, outside, setup_campaigns, comparison_campaigns
    )


def _follow_open_tiles(pairs: Collection[tuple[UUID, UUID]]) -> sa.Subquery:
    """Exact follow keys that an outside score can still finish."""
    # Withdrawal can reopen a historical tile. Only live campaigns adopt fresh
    # outside scores, as on main: see complete-campaign-reopened-tile.
    keys = (
        sa.func.unnest(
            uuid_array(campaign for campaign, _ in pairs),
            uuid_array(task for _, task in pairs),
        )
        .table_valued("campaign_id", "task_id")
        .render_derived()
    )
    return (
        sa.select(keys.c.campaign_id, keys.c.task_id)
        .join(Campaign, Campaign.campaign_id == keys.c.campaign_id)
        .outerjoin(
            CampaignTask,
            sa.and_(
                CampaignTask.campaign_id == keys.c.campaign_id,
                CampaignTask.task_id == keys.c.task_id,
            ),
        )
        .where(
            Campaign.status.in_(LIVE_STATUSES),
            sa.or_(
                CampaignTask.state == "open",
                sa.and_(
                    CampaignTask.task_id.is_(None), Campaign.dataset_id.is_not(None)
                ),
            ),
        )
        .subquery("follow_open_tiles")
    )


async def prepare_library_follow_tiles(
    session: AsyncSession, pairs: Collection[tuple[UUID, UUID]]
) -> dict[tuple[UUID, UUID], dict[str, Any]]:
    """Prepare Library scores together before the ordered insert and row locks."""
    scored = sa.union_all(
        *(
            statement.where(Campaign.dataset_id.is_not(None))
            for statement in _outside_score_reads(_follow_open_tiles(pairs))
        )
    ).subquery()
    rows = await session.execute(
        sa.select(
            aliased(Campaign, scored),
            scored.c.tile_id,
            scored.c.trial_id,
            scored.c.scored_version,
            scored.c.scored_at,
            scored.c.scored_model,
            scored.c.scored_options,
            scored.c.scored_judge,
            scored.c.source_org,
            scored.c.source_name,
            scored.c.scored_compact_at,
        ).execution_options(populate_existing=True)
    )
    prepared: dict[tuple[UUID, UUID], dict[str, Any]] = {}
    # Review: the reads follow main's per-campaign carry. The production figure
    # of 184 in the campaigns note is scored tasks in one campaign.
    for campaign_id, (campaign, picked) in _pick_outside_scores(
        list(rows), follow_session=session
    ).items():
        if not picked:
            continue
        options, judge, _, compaction = _locked(campaign.setup, campaign.harness)
        tiles = await _carry_rows(
            session,
            campaign_id,
            CampaignSource.of(campaign),
            list(picked.items()),
            campaign.harness,
            campaign.harness_version,
            options,
            judge,
            compaction,
        )
        prepared.update(
            ((campaign_id, task_id), tile) for task_id, tile in tiles.items()
        )
    return prepared


async def insert_follow_tiles(
    session: AsyncSession, rows: Sequence[dict[str, Any]]
) -> set[tuple[UUID, UUID]]:
    """Insert prepared Library tiles by campaign and ordinal and lock conflicts."""
    inserted: set[tuple[UUID, UUID]] = set()
    for start in range(0, len(rows), _CARRY_BATCH):
        batch = rows[start : start + _CARRY_BATCH]
        names = tuple(batch[0])
        tiles = sa.values(
            *(sa.column(name, CampaignTask.__table__.c[name].type) for name in names),
            name="scored_tiles",
        ).data([tuple(row[name] for name in names) for row in batch])
        result = await session.execute(
            insert(CampaignTask)
            .from_select(
                names,
                sa.select(*tiles.c).order_by(tiles.c.campaign_id, tiles.c.ordinal),
            )
            .on_conflict_do_update(
                index_elements=[CampaignTask.campaign_id, CampaignTask.task_id],
                # Postgres locks conflicts even when the UPDATE's WHERE refuses them.
                set_={"state": CampaignTask.state},
                where=sa.false(),
            )
            .returning(CampaignTask.campaign_id, CampaignTask.task_id)
        )
        inserted.update(result.tuples())
    return inserted


async def adopt_follow_tiles(
    session: AsyncSession,
    pairs: Collection[tuple[UUID, UUID]],
    *,
    refused_grades: Mapping[tuple[UUID, UUID, UUID], Any] | None = None,
) -> set[UUID]:
    """Re-read fitting scores for exact pairs under the follow's campaign holds."""
    return await _adopt_open_tasks(
        session, _follow_open_tiles(pairs), follow=True, refused_grades=refused_grades
    )


async def adopt_scored(
    session: AsyncSession,
    campaign_ids: Collection[UUID] | None = None,
    *,
    starting: _Locked | None = None,
    skip_locked: bool = False,
    ordinals: Collection[int] | None = None,
) -> set[UUID]:
    """Carry counted scores matching the campaign setup and benchmark onto open tasks.
    With *ordinals*, consider only those existing open tiles."""
    # A task fix moves open tiles under the campaign's row lock, so each campaign is
    # held before the tiles `_carry` writes are read.
    scope = await hold_campaigns(session, campaign_ids)
    open_tiles = (
        sa.select(Campaign.campaign_id, CampaignTask.task_id)
        .join(CampaignTask, CampaignTask.campaign_id == Campaign.campaign_id)
        .where(scope, CampaignTask.state == "open")
    )
    if ordinals is None:
        # Library stores only held tasks, while Community has a row for each task.
        held = aliased(CampaignTask, name="held_tile")
        unmaterialized = (
            sa.select(Campaign.campaign_id, CanonicalDatasetTask.task_id)
            .join(
                CanonicalDatasetTask,
                CanonicalDatasetTask.dataset_id == Campaign.dataset_id,
            )
            .where(
                scope,
                ~sa.exists().where(
                    held.campaign_id == Campaign.campaign_id,
                    held.task_id == CanonicalDatasetTask.task_id,
                ),
            )
        )
        open_tasks = sa.union_all(open_tiles, unmaterialized).subquery("open_tasks")
    else:
        open_tasks = open_tiles.where(CampaignTask.ordinal.in_(ordinals)).subquery(
            "open_tasks"
        )
    return await _adopt_open_tasks(
        session, open_tasks, starting=starting, skip_locked=skip_locked
    )


async def _adopt_open_tasks(
    session: AsyncSession,
    open_tasks: sa.Subquery,
    *,
    starting: _Locked | None = None,
    skip_locked: bool = False,
    follow: bool = False,
    refused_grades: Mapping[tuple[UUID, UUID, UUID], Any] | None = None,
) -> set[UUID]:
    """Pick and write the same scores for the sweep, admission and score events."""
    rows = [
        row
        for statement in _outside_score_reads(open_tasks)
        for row in await session.execute(statement)
    ]
    found = _pick_outside_scores(
        rows,
        starting,
        follow_session=session if follow else None,
        refused_grades=refused_grades,
    )
    filled: set[UUID] = set()
    for _, (campaign, picked) in sorted(found.items()):
        options, judge, _, compaction = starting or _locked(
            campaign.setup, campaign.harness
        )
        if picked and await _carry(
            session,
            campaign.campaign_id,
            CampaignSource.of(campaign),
            list(picked.items()),
            campaign.harness,
            campaign.harness_version,
            options,
            judge,
            compaction,
            skip_locked=skip_locked,
        ):
            filled.add(campaign.campaign_id)
    return filled


def _locked(setup: Mapping[str, Any], harness: str) -> _Locked:
    """The options, judge, attempts per task and compaction a stored setup locks."""
    return (
        _locked_options(setup),
        setup["judge"],
        setup["n_attempts"],
        _compacts(setup, harness),
    )


def _compacts(setup: Mapping[str, Any], harness: str) -> int | str | None:
    """The `compact_at` a stored setup's agent ran at: None when it did not compact,
    as for a setup locked before compaction was, whose joins run off."""
    if harness not in (setup.get("compaction") or "").split(","):
        return None
    return int(compaction_values(setup["context_length"])["compact_at"])


def _starting_compaction(run: RunGroupLaunchRequest, harness: str) -> str | None:
    """A start's compaction before it launches: None off the own-key gateway, the only
    route that compacts, or when switched off; else `_WHERE_WINDOW` until launch."""
    if run.gateway != "litellm" or run.compaction.get(harness) is False:
        return None
    return _WHERE_WINDOW


def _same_compaction(harness: str, locked: int | str | None, scored: Any) -> bool:
    """Whether a score ran at the compaction a setup locks; a start left on takes a
    score that compacted, or any for an agent that takes no setting."""
    if locked == _WHERE_WINDOW:
        return scored is not None or compaction_setting_for(harness) is None
    return bool(scored == locked)


async def _reopen_other_compaction(
    session: AsyncSession,
    campaign_id: UUID,
    setup: Mapping[str, Any],
    harness: str,
    now: datetime,
) -> None:
    """Reopen the carried tiles a start left on took at another `compact_at` than the
    window its launch froze, so the campaign keeps one compaction point."""
    compact_at = Trial.evaluation_config["model_parameters"]["compact_at"].as_integer()
    other = sa.exists().where(
        Trial.trial_id == CampaignTask.trial_id,
        compact_at.is_distinct_from(_compacts(setup, harness)),
    )
    reopened = await session.execute(
        sa.update(CampaignTask)
        .where(CampaignTask.campaign_id == campaign_id, carried_tile(), other)
        .values(**open_cell(now))
        .returning(CampaignTask.campaign_id, CampaignTask.task_id)
    )
    await follow_new_versions(session, [(row[0], row[1]) for row in reopened])


async def start_campaign(
    session: AsyncSession,
    principal: Principal,
    body: CampaignStartRequest,
    *,
    harness_versions_enabled: bool,
    launch: Launch,
    prime: Callable[[], Awaitable[RoundGap | None]],
    converting: RoundGap | None = None,
) -> CampaignJoinRead:
    """Create the campaign and pledge the starter's range as one action, its setup
    locked from what resolved; a round it is `converting` must be this setup's."""
    harness, target = _launch_target(body.run)
    await _refuse_unsupported(session, principal, body.run, target)
    source = CampaignSource.of(body)
    task_total = await _task_total(session, source)
    provider, model = neutral_model(harness, target)
    frozen = await freeze_launch_versions(
        session,
        targets=[harness],
        agents=[],
        requested=body.run.harness_versions,
        enabled=harness_versions_enabled,
        refusal=CampaignRefused,
    )
    # A harness with no frozen release runs unpinned; any version it records counts.
    version = frozen.get(harness) or UNPINNED_VERSION
    effort = _picked_setup(body.run)["reasoning_effort"]
    launched = body.run.model_dump(mode="json", exclude_none=True)

    def validate_conversion(gap: RoundGap) -> None:
        """Require the chosen run to fill the round whose scores it carries."""
        shown = gap.progress.configuration
        if not gap.fills(
            shown,
            harness=harness,
            version=version,
            provider=provider,
            model=model,
            effort=effort,
        ):
            raise CampaignRefused(
                f"this round ran {shown.model_name} on {shown.harness}"
                f" {shown.harness_version} at {shown.effective_reasoning_effort};"
                " its campaign runs the same setup"
            )
        if not gap.launches(launched):
            options = ", ".join(
                f"{k}={v}" for k, v in sorted(shown.agent_options.items())
            )
            raise CampaignRefused(
                f"this round ran with options {options or 'default'}; its campaign"
                " runs the same options, skill overlay included"
            )

    if converting is not None:
        validate_conversion(converting)

    async def prepare() -> None:
        """Prepare prices and use the round read after any provider wait."""
        nonlocal converting
        if (refreshed := await prime()) is not None:
            validate_conversion(refreshed)
            converting = refreshed

    campaign_id = await _reserve(
        session,
        principal,
        body,
        source,
        provider=provider,
        model=model,
        harness=harness,
        version=version,
        effort=effort,
        task_total=task_total,
        prime=prepare,
    )
    join = _Join(
        campaign_id=campaign_id,
        source=source,
        task_total=task_total,
        key=body.idempotency_key,
        from_ordinal=body.from_ordinal,
        to_ordinal=body.to_ordinal,
        harness=harness,
        version=version,
        provider=provider,
        model=model,
        run=body.run,
        max_tasks=body.max_tasks,
        # Review finding shown invalid: a convert is one start of at most one launch
        # (the panel caps its pledge at 500), so no later join piece claims for it.
        only=converting.tasks() if converting is not None else None,
        first=frozenset(converting.missing) if converting is not None else frozenset(),
    )
    try:
        # The launch locks the published benchmark FOR SHARE, so an unpublish either
        # waits and then ends this campaign, or commits first and the launch fails.
        if source.custom_benchmark_id is not None:
            join = await _pinned(session, join, source.custom_benchmark_id)
        picked_options = launch_options(launched)
        if effort is not None:
            picked_options.setdefault(reasoning_effort_kwarg(harness), effort)
        picked_judge = body.run.env.as_mapping()
        picked_compaction = _starting_compaction(body.run, harness)
        if converting is not None:
            await _carry(
                session,
                campaign_id,
                source,
                [(task_id, trial_id) for task_id, trial_id, _ in converting.covered],
                harness,
                version,
                picked_options,
                picked_judge,
                picked_compaction,
            )
        # Whatever this setup already scored in the benchmark starts finished, so the
        # claim below takes only tasks nobody has run.
        if join.only is None and await adopt_scored(
            session,
            {campaign_id},
            starting=(
                picked_options,
                picked_judge,
                body.run.n_attempts,
                picked_compaction,
            ),
        ):
            # The start still pledges as many tasks as it asked for: the next open ones.
            # Review finding shown invalid: a start of more than one launch (500) whose
            # range ends before the benchmark does stops at that launch, as the browser
            # reads `last_ordinal`; it reports the count and a join pledges the rest.
            asked = join.to_ordinal - join.from_ordinal + 1
            join = replace(
                join,
                to_ordinal=task_total - 1,
                max_tasks=min(join.max_tasks or asked, asked),
            )
        result, setup = await _claim_launch_bind(session, join, principal, launch, None)
        now = datetime.now(UTC)
        await session.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == campaign_id)
            .values(
                status="open" if body.run_immediately else "filling",
                fired_at=now if body.run_immediately else None,
                setup=setup,
                reasoning_effort=setup["reasoning_effort"],
                updated_at=now,
            )
        )
        if picked_compaction == _WHERE_WINDOW:
            await _reopen_other_compaction(session, campaign_id, setup, harness, now)
        await recount_campaigns(session, {campaign_id})
        from ge_api.services.campaign_comparison import mark_campaign_comparisons

        await mark_campaign_comparisons(session, campaigns={campaign_id})
        await store_starter_may_end(session, campaign_id)
        await session.commit()
    except Exception:
        await session.rollback()
        await session.execute(
            sa.delete(Campaign).where(Campaign.campaign_id == campaign_id)
        )
        await session.commit()
        raise
    return result


def _kept_default(
    campaign: Campaign, run: RunGroupLaunchRequest
) -> RunGroupLaunchRequest:
    """A join naming no level on a campaign locked at the CLI's default keeps that
    default, as the round it fills ran; any other join is sent as it came."""
    if (
        campaign.reasoning_effort is not None
        or run.model_effort is not None
        or reasoning_effort_kwarg(campaign.harness) in run.agent_options
    ):
        return run
    return run.model_copy(update={"keeps_default_effort": True})


async def join_campaign(
    session: AsyncSession,
    principal: Principal,
    campaign_id: UUID,
    body: CampaignJoinRequest,
    *,
    launch: Launch,
    only: frozenset[UUID] | None = None,
    prime: Callable[
        [RunGroupLaunchRequest | None, bool, Callable[[], Awaitable[bool]] | None],
        Awaitable[None],
    ]
    | None = None,
) -> CampaignJoinRead:
    """Claim what is open in a range, or among *only*'s tasks, and launch it on the
    caller's credential; anything that would not fill the same round is refused."""
    campaign = await session.scalar(
        sa.select(Campaign).where(
            Campaign.campaign_id == campaign_id, campaign_readable()
        )
    )
    if campaign is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    join = _Join(
        campaign_id=campaign_id,
        source=CampaignSource.of(campaign),
        task_total=campaign.task_total,
        key=body.idempotency_key,
        from_ordinal=body.from_ordinal,
        to_ordinal=body.to_ordinal,
        harness=campaign.harness,
        version=campaign.harness_version,
        provider=campaign.provider,
        model=campaign.model,
        run=_kept_default(campaign, body.run),
        max_tasks=body.max_tasks,
        only=only,
    )
    if (replayed := await _replay(session, join, principal)) is not None:
        if prime is not None:
            await prime(None, False, None)
        return replayed
    if campaign.status not in LIVE_STATUSES:
        raise CampaignRefused(f"this campaign is {campaign.status}")
    harness, target = _launch_target(body.run)
    await _refuse_unsupported(session, principal, body.run, target)
    named = (harness, *neutral_model(harness, target))
    if named != (join.harness, join.provider, join.model):
        raise CampaignRefused(
            f"this campaign runs {join.harness} on {join.provider}/{join.model}"
        )
    picked = body.run.harness_versions.get(harness, join.version)
    if picked != join.version and join.version != UNPINNED_VERSION:
        raise CampaignRefused(f"this campaign is locked to {harness} {join.version}")

    async def can_price() -> bool:
        """Refuse an empty range before I/O without reserving or locking its tasks."""
        members = join.source.members(join.campaign_id)
        claimable = sa.select(members.c.task_id).where(_claimable(join, members))
        already_claimed = sa.exists().where(
            *_join_claims(join.campaign_id, join.key, principal.user_id)
        )
        if not await session.scalar(
            sa.select(sa.or_(claimable.exists(), already_claimed))
        ):
            raise await _empty_range(session, join)
        return True

    if prime is not None:
        await prime(join.run, campaign.status == "filling", can_price)
    # Imported here because the projection reaches this module through the boards.
    from ge_api.services.score_projection import project_before_locks

    # Families project before each hold; own-group restores commit before an outside
    # score is carried, so the carry holds no restored tile lock.
    await project_before_locks(session)
    await hold_campaigns(session, {campaign_id})
    if await readopt_open_returned(session, datetime.now(UTC), {campaign_id}):
        await recount_campaigns(session, {campaign_id})
    # The restore also locks a partly scored tile it leaves open, so it always commits.
    await session.commit()
    await project_before_locks(session)
    if adopted := await adopt_scored(session, {campaign_id}):
        await recount_campaigns(session, adopted, comparison_changed=adopted)
        await session.commit()
    result, _ = await _claim_launch_bind(
        session, join, principal, launch, campaign.setup
    )
    await store_starter_may_end(session, campaign_id)
    await session.commit()
    return result


async def end_campaign(
    session: AsyncSession, principal: Principal, campaign_id: UUID
) -> None:
    """End a live campaign for an admin, or the starter while filling or alone in it;
    waiting tasks stop by group cancel; running ones finish as public trials."""
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    await _require_may_end(session, campaign, principal)
    if campaign.status not in LIVE_STATUSES:
        raise CampaignRefused(f"this campaign is {campaign.status}")
    if not await _end(session, [campaign], principal):
        raise CampaignRefused(f"this campaign is {campaign.status}")


async def _require_may_end(
    session: AsyncSession, campaign: Campaign, principal: Principal
) -> None:
    """Refuse unless *principal* may end *campaign* as it stands now."""
    if not await _may_end(session, campaign, principal):
        raise RunGroupForbidden(
            "only an admin, or the starter while it fills or while they are its only "
            "contributor, can end a campaign"
        )


async def _end(
    session: AsyncSession,
    campaigns: Sequence[Campaign],
    principal: Principal | None = None,
    *,
    closed: UUID | None = None,
    mark_boards: bool = False,
) -> list[Campaign]:
    """Cancel these campaigns' groups, then lock their rows last, FOR UPDATE, and mark
    the live ones ended; a *principal* is rechecked under it, *closed* follows first."""
    ids = [c.campaign_id for c in campaigns]
    groups = list(
        await session.scalars(
            sa.select(RunGroup)
            .where(RunGroup.campaign_id.in_(ids))
            .order_by(RunGroup.group_id)
            .with_for_update()
        )
    )
    for group in groups:
        await request_group_cancel(session, group)
    # Imported here because the projection reaches this module through the boards.
    from ge_api.services.score_projection import project_before_locks

    # Every earlier lock stage is taken before the first campaign row.
    if closed is not None:
        # Local: custom_benchmarks imports this module. The follow locks these rows with
        # the touched ones in one id-sorted FOR UPDATE; the lock below finds them held.
        from ge_api.services.custom_benchmarks import follow_closed

        await follow_closed(session, closed, ids, mark_boards=mark_boards)
    else:
        await project_before_locks(session)
    await lock_campaigns(session, ids, ending=True)
    live = []
    for campaign in campaigns:
        await session.refresh(campaign)
        if principal is not None:
            await _require_may_end(session, campaign, principal)
        if campaign.status in LIVE_STATUSES:
            live.append(campaign)
    # A join that committed while this waited for its key share left a group the read
    # above missed; its cancel would project after the campaign lock, so end again.
    if await session.scalar(
        sa.select(
            sa.exists().where(
                RunGroup.campaign_id.in_(ids),
                RunGroup.group_id.not_in([g.group_id for g in groups]),
            )
        )
    ):
        # Review (a fence that closes joins before the scan so none can overtake) does
        # not hold: the overtaking join must commit inside this one end's window, the
        # next end reads its group, and a fence is campaign state every join must check.
        raise CampaignRefused("a join landed while this ended; end it again")
    now = datetime.now(UTC)
    for campaign in live:
        campaign.status = "ended"
        campaign.ended_at = now
        campaign.updated_at = now
        campaign.starter_may_end = False
    return live


async def end_benchmark_campaigns(
    session: AsyncSession, benchmark_id: UUID, *, mark_boards: bool = False
) -> None:
    """End every live campaign on a custom benchmark that an unpublish, archive or
    delete closes, and follow the carries its members held; the caller commits."""
    # Local: custom_benchmarks imports this module.
    from ge_api.services.custom_benchmarks import follow_closed

    campaigns = await session.scalars(
        sa.select(Campaign)
        .where(
            Campaign.custom_benchmark_id == benchmark_id,
            Campaign.status.in_(LIVE_STATUSES),
        )
        .order_by(Campaign.campaign_id)
    )
    if live := list(campaigns):
        await _end(session, live, closed=benchmark_id, mark_boards=mark_boards)
    else:
        await follow_closed(session, benchmark_id, mark_boards=mark_boards)


async def _may_end(
    session: AsyncSession, campaign: Campaign, principal: Principal
) -> bool:
    """An admin always; the starter while nothing has run, or while nobody joined."""
    if principal.is_admin:
        return True
    if campaign.status == "filling":
        return campaign.started_by == principal.user_id
    return await _alone_in(session, campaign, principal)


async def _alone_in(
    session: AsyncSession, campaign: Campaign, principal: Principal
) -> bool:
    """Whether the caller started this campaign and nobody else ever joined it; a group
    outlives its cells, and a converted round's carried tiles are nobody's join."""
    if campaign.started_by != principal.user_id:
        return False
    return not await session.scalar(
        sa.select(someone_else_in(campaign.campaign_id, principal.user_id))
    )


def _read(
    campaign: Campaign,
    benchmark: str,
    org: str | None,
    *,
    viewer: Principal | None = None,
) -> CampaignRead:
    """The stored campaign as a reader sees it, with no user id on it."""
    return CampaignRead.model_validate(
        {
            **{
                name: getattr(campaign, name)
                for name in CampaignRead.model_fields
                if hasattr(campaign, name)
            },
            "benchmark": benchmark,
            "benchmark_org": org,
            "viewer_ref": (
                contributor_ref(campaign.campaign_id, viewer.user_id)
                if viewer is not None
                else None
            ),
        }
    )


async def store_starter_may_end(session: AsyncSession, campaign_id: UUID) -> None:
    """Write `_may_end`'s answer for the starter as the campaign stands now."""
    await lock_campaigns(session, {campaign_id})
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        return
    # A recount can fire the campaign in this session without touching the instance.
    await session.refresh(campaign, ["status"])
    # The column is the starter's structural rule; an admin's authority comes from the
    # verified role, so an admin starter is evaluated as a non-admin here.
    starter = Principal(user_id=campaign.started_by, role=Role.CONTRIBUTOR)
    may_end = campaign.status in LIVE_STATUSES and await _may_end(
        session, campaign, starter
    )
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == campaign_id)
        .values(starter_may_end=may_end)
    )


#: A campaign's benchmark name and org; a custom benchmark has a name and no org.
_BENCHMARK_NAME = (sa.func.coalesce(Dataset.name, CustomBenchmark.name), Dataset.org)


def _with_benchmark(statement: sa.Select[Any]) -> sa.Select[Any]:
    """*statement* joined to whichever benchmark each campaign runs on."""
    return statement.outerjoin(
        Dataset, Dataset.dataset_id == Campaign.dataset_id
    ).outerjoin(
        CustomBenchmark, CustomBenchmark.benchmark_id == Campaign.custom_benchmark_id
    )


async def list_campaigns(
    session: AsyncSession, *, limit: int, offset: int
) -> Page[CampaignRead]:
    """Filling campaigns, then running ones, then history, each newest added first."""
    listed = campaign_readable()
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Campaign).where(listed)
    )
    rows = await session.execute(
        _with_benchmark(sa.select(Campaign, *_BENCHMARK_NAME))
        .where(listed)
        .order_by(
            sa.case(
                (Campaign.status == "filling", 0),
                (Campaign.status == "open", 1),
                else_=2,
            ),
            Campaign.created_at.desc(),
            Campaign.campaign_id,
        )
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[_read(campaign, name, org) for campaign, name, org in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


async def read_campaign(
    session: AsyncSession, principal: Principal, campaign_id: UUID
) -> CampaignRead:
    """One campaign for any signed-in viewer, with what only that viewer can act on: its
    own groups to give tasks back through, and whether it may end the campaign."""
    row = (
        await session.execute(
            _with_benchmark(sa.select(Campaign, *_BENCHMARK_NAME)).where(
                Campaign.campaign_id == campaign_id, campaign_readable()
            )
        )
    ).one_or_none()
    if row is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    campaign, benchmark, org = row
    groups = await session.scalars(
        sa.select(RunGroup.group_id).where(
            RunGroup.campaign_id == campaign_id,
            RunGroup.submitted_by == principal.user_id,
        )
    )
    live = campaign.status in LIVE_STATUSES
    return _read(campaign, benchmark, org, viewer=principal).model_copy(
        update={
            "viewer_group_ids": list(groups),
            "viewer_can_end": live and await _may_end(session, campaign, principal),
        }
    )


async def list_campaign_tasks(
    session: AsyncSession, campaign_id: UUID, *, limit: int, offset: int
) -> Page[CampaignTaskRead]:
    """The claimed tasks of one campaign in benchmark order, as Zero publishes them."""
    found = await session.scalar(
        sa.select(Campaign.campaign_id).where(
            Campaign.campaign_id == campaign_id, campaign_readable()
        )
    )
    if found is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    total = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CampaignTask)
        .where(CampaignTask.campaign_id == campaign_id)
    )
    rows = await session.scalars(
        sa.select(CampaignTask)
        .where(CampaignTask.campaign_id == campaign_id)
        .order_by(CampaignTask.ordinal)
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[
            CampaignTaskRead.model_validate(row, from_attributes=True) for row in rows
        ],
        total=total or 0,
        limit=limit,
        offset=offset,
    )
