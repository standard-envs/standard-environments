"""Durable retry requests and replacement lineage for run-group slots."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any, Literal, NamedTuple
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, selectinload

from ge_api.db.base import uuid_array
from ge_api.db.session import ask_at_commit
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevisionRun,
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
    JobSandboxGpu,
    JobSandboxImage,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupOperatorRetryReason,
    RunGroupOperatorRetryRequest,
    RunGroupTask,
    RunGroupTeamTargetSeat,
    RunnerHandle,
    Task,
    Trial,
    TrialReward,
    User,
    UserCredential,
)
from ge_api.retry_spend import canonical_derived_retry_spend
from ge_api.schemas import RunGroupLaunchRequest, TrialOutcomeCountsRead, VoidTrialRead
from ge_api.services.benchmark_access import (
    launch_access,
    slot_version_readable,
)
from ge_api.services.campaign_cells import LIVE_STATUSES
from ge_api.services.compute_accounting import payer_decision_for
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialUnusable,
    is_raw_judge_credential,
    raw_judge_credential_refusal,
    reresolve_for_retry,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    load_launchable,
    member_rows_query,
    newest_by_name,
)
from ge_api.services.endpoints import self_hosted_route_refusal
from ge_api.services.group_trial_outcomes import read_job_trial_outcomes
from ge_api.services.jobs import (
    GRADING_LINEAGE_CYCLIC,
    GRADING_OUTPUTS_UNAVAILABLE,
    RETAINED_AGENT_RESULT_MISSING,
    AdmitTaskVersion,
    ImagePublishPlan,
    JobSubmissionRefused,
    ModelAdmission,
    _billed_gateway_judge,
    grading_evidence_refusal,
    grading_replacement_is_active,
    judge_key_secret_ref,
    no_task_refusal,
    own_key_retry_prices,
    publish_admitted_images,
    regrade_root_trial,
    replacement_gradings,
    replacement_hold,
    replacement_images,
    retry_grading_job,
    start_sh_retry_refusal,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.launch_organization import OrganizationCache, retry_organization
from ge_api.services.owner_key_spend import (
    OWNER_KEYS_SPEND_REFUSAL,
    group_spends_owner_keys,
)
from ge_api.services.owner_trust import raw_judge_credential_admitted_for_job
from ge_api.services.regrade import (
    NO_STORED_BUNDLE,
    PackageCopySpec,
    PackageDigests,
    RegradeEligibilityUnavailable,
    RegradeRoot,
    has_provenance_decision,
    proven_source_identity,
    provenance_failure,
    recorded_source_failures,
    recorded_version_refusal,
    regrade_refusals,
    resolve_regrade_roots,
    retained_agent_provenance,
    source_agent_provenance,
    source_agent_requests,
    source_agent_trial_payloads,
    source_agent_trial_refusal,
    source_job_trial_counts,
    source_package_copy,
    stored_task_toml,
    task_regrade_refusal_reason,
    task_toml_regrade_reasons,
)
from ge_api.services.retained_job_metrics import PARTIAL_TRIAL_COST_KEY
from ge_api.services.run_group_settlement import (
    _RETAINED_SYSTEM_FAILURES,
    _ran_for_one_slot,
    _regrade_holds_slot,
    _retained_retryable_clause,
    _slot_trial,
    awaiting_automatic_retry,
)
from ge_api.services.run_group_visibility import open_groups
from ge_api.services.run_groups import (
    RunGroupForbidden,
    RunGroupNotFound,
    RunGroupRefused,
    can_read_run_group,
    can_see_run_group,
    canonical_run_group_digest,
    selection_runnable,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.runs import (
    config_agent_entries,
    runs_team,
    slot_agent_index,
)
from ge_api.services.score_projection import project_before_locks
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_api.services.team_submission import (
    clone_team,
    freeze_launcher_seats,
    hold_retry_seat_keys,
    require_seat_bindings,
    require_seat_keys,
    require_team_judge,
)
from ge_api.services.trial_policy import (
    GRADING_REPLACEMENT_ACTIVE,
    authoritative_trial,
    grade_status_unscored,
    regrade_evidence,
    rerunnable_trial,
)
from ge_api.services.visibility import campaign_readable, runnable_to, visible_to
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import get_settings, retired_lane_refusal
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.attempt_outcome import GATEWAY_USAGE_KEY, AttemptFailure
from ge_core.harbor.batch_evidence import attested_handle_key
from ge_core.harbor.lane_reservation import strip_lane_reservation
from ge_core.harbor.regrade_policy import (
    SOURCE_AGENT_OUTCOME_UNAVAILABLE,
    agent_outputs_recorded,
    recorded_step_names,
    source_agent_failure_refusal,
    source_agent_refusal,
)
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.models.credential import CredentialRole, provider_display_name
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import (
    CostMeter,
    SpendRefused,
    enforce_ceiling,
    total_estimated_usd,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.retry_policy import (
    RetryClassification,
    RetryDisposition,
    RetryScheduleReason,
    SystemError,
    SystemErrorKind,
    classify_retry_outcome,
    decide_retry_schedule,
    retry_policy_row,
)
from ge_core.task_judge import JUDGE_SELECTOR

logger = logging.getLogger(__name__)

#: The scale the retry-state estimate is reported at.
_USD_SCALE = Decimal("0.00000001")

_RETRY_BASE_DELAY = timedelta(seconds=10)
_RETRY_MAX_DELAY = timedelta(minutes=5)
_REPLACEMENT_REFUSED = "replacement_refused"
_CREDENTIAL_REFUSAL_PREFIX = "credential_unavailable: "
_REGRADE_ALREADY_ACTIVE = "a regrade of this run's trial is already queued or running"
_UNREPLACEABLE_EXECUTION = "only an unpurged terminal failed execution can be replaced"


def _replaceable_execution(
    purged_at: datetime | None,
    status: RunStatus,
    terminal_status: RunStatus | None,
    *,
    rerun: bool = False,
) -> bool:
    """Whether a slot's execution may be replaced: unpurged, and failed unless a void
    or cancelled rerun reaches it. The press and the Regrade preview both read it."""
    return purged_at is None and (
        rerun or RunStatus.FAILED in (status, terminal_status)
    )


#: A named decision waits this long per lock, then fails for its caller to retry
#: (2026-10-27, main-vm.md "Lock pile-ups": timed-out `job_finish` attempts piled up).
_DECISION_LOCK_TIMEOUT_SECONDS = 2


def _refusal_code(exc: RunGroupRefused) -> str:
    """A schedule refusal carries its registry reason. Any other is one fixed code:
    its text can name an image or an endpoint, and free text has no bound."""
    return exc.reason.value if isinstance(exc, RunGroupRetryExhausted) else "refused"


class RunGroupCredentialRefused(RunGroupRefused):
    """An original credential blocks admission, without authorizing substitution."""

    def __init__(self, detail: str) -> None:
        super().__init__(_CREDENTIAL_REFUSAL_PREFIX + detail)


def _operator_retry_eligible_clause() -> sa.ColumnElement[bool]:
    """445: the operator may act once the automatic scheduler has decided, whatever
    it decided; an undecided registry failure is still the scheduler's."""
    # Settlement waits on undecided automatic failures; an uncancelled operator
    # retry excludes them, so its refusal cannot become their first decision.
    return RunGroupAttemptExecution.automatic_retry_decision.is_not(None)


def _platform_failure_clause() -> sa.ColumnElement[bool]:
    """445: a failed run the registry does not retry, a model's own failure
    included (models are not deterministic); the operator may always rerun it."""
    return sa.not_(sa.func.coalesce(_retained_retryable_clause(), sa.false()))


def _recoverable_result_clause() -> sa.ColumnElement[bool]:
    """445: the VM succeeded and only result processing failed, so the finished
    result is still in the bucket and costs nothing to read again."""
    return sa.and_(
        JobSubmission.status == RunStatus.FAILED,
        JobSubmission.terminal_status == RunStatus.SUCCEEDED,
        JobSubmission.purged_at.is_(None),
        JobSubmission.cancel_requested_at.is_(None),
        sa.not_(
            sa.exists().where(
                Job.job_id == JobSubmission.job_id, Job.has_ingested_result
            )
        ),
    )


def _operator_selectable_clause() -> sa.ColumnElement[bool]:
    return sa.or_(
        sa.and_(_retained_retryable_clause(), _operator_retry_eligible_clause()),
        _platform_failure_clause(),
    )


#: What retrying a cancelled group reruns: each current slot left failed or cancelled.
_CANCEL_RETRYABLE = (RunStatus.FAILED, RunStatus.CANCELLED)


def _cancel_stopped_clause(group: RunGroup) -> sa.ColumnElement[bool]:
    """Runs this group's cancel stopped: every failed or cancelled one while it is
    cancelled; once reopened, those stamped before the reopen or cancelled before it."""
    stopped = JobSubmission.status.in_(_CANCEL_RETRYABLE)
    if group.cancel_requested_at is not None:
        return stopped
    if group.reopened_at is None:
        return sa.false()
    # An unstamped failure stays with Retry failed and the scheduler, as on any group.
    return sa.and_(
        stopped,
        sa.or_(
            JobSubmission.cancel_requested_at <= group.reopened_at,
            sa.and_(
                JobSubmission.status == RunStatus.CANCELLED,
                JobSubmission.finished_at <= group.reopened_at,
            ),
        ),
    )


def _operator_retry_candidates(group: RunGroup) -> sa.ColumnElement[bool]:
    """The current slots an operator retry replaces and no regrade holds (one outlives a
    group cancel): failed ones, and any a cancel stopped. Retry-state counts these."""
    if group.cancel_requested_at is not None:
        # Retrying a cancelled group reopens it: every slot the cancel left failed or
        # cancelled reruns, whatever stamp the cancel or the scheduler left on it.
        # Review finding shown invalid: a rerun never takes back a campaign task the
        # cancel returned, since `campaign_cells.follow_jobs` follows only a group that
        # still holds the cell; it spends the owner's own credential, as Retry failed
        # and Run again already do.
        return sa.and_(_cancel_stopped_clause(group), ~_regrade_holds_slot())
    return sa.and_(
        sa.or_(
            sa.and_(
                JobSubmission.status == RunStatus.FAILED,
                JobSubmission.cancel_requested_at.is_(None),
                _operator_selectable_clause(),
            ),
            _cancel_stopped_clause(group),
        ),
        ~_regrade_holds_slot(),
    )


def _agent_indices(agent: object, entries: Sequence[Mapping[str, Any]]) -> list[int]:
    """The job agent entries a trial ran: same name, kwargs and model, or, when ingest
    rewrote the model, the name-matched entries only if they share one model."""
    if len(entries) == 1:
        return [0]
    if not isinstance(agent, dict):
        return []
    named = [
        index
        for index, entry in enumerate(entries)
        if entry.get("name") == agent.get("name")
        and (entry.get("kwargs") or {}) == (agent.get("kwargs") or {})
    ]
    modelled = [
        i for i in named if entries[i].get("model_name") == agent.get("model_name")
    ]
    if modelled or len({entries[i].get("model_name") for i in named}) <= 1:
        return modelled or named
    return []


async def _void_rerun_pairs(
    session: AsyncSession, group: RunGroup, job_ids: frozenset[UUID] | None = None
) -> dict[UUID, UUID]:
    """Each current slot a void rerun fills, mapped to the trial it replaces: a void or
    failed trial of a succeeded job, on a free slot of that job for its target."""
    if group.cancel_requested_at is not None:
        return {}
    slots_read = await session.execute(
        sa.select(
            RunGroupAttemptCurrentExecution.slot_id,
            RunGroupAttemptCurrentExecution.attempt_number,
            RunGroupAttemptSlot.target_ordinal,
            JobSubmission.job_id,
        )
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            RunGroupAttemptSlot.group_id == group.group_id,
            JobSubmission.status == RunStatus.SUCCEEDED,
            JobSubmission.purged_at.is_(None),
            JobSubmission.cancel_requested_at.is_(None),
            JobSubmission.job_id == sa.any_(uuid_array(job_ids))
            if job_ids is not None
            else sa.true(),
        )
        .order_by(
            RunGroupAttemptSlot.sample_ordinal.desc(),
            RunGroupAttemptSlot.target_ordinal.desc(),
        )
    )
    current = [tuple(row) for row in slots_read]
    if not current:
        return {}
    # Each job's config once, not once per slot it runs.
    agents = {
        job_id: config_agent_entries(config)
        for job_id, config in await session.execute(
            sa.select(JobSubmission.job_id, JobSubmission.harbor_job_config).where(
                JobSubmission.job_id
                == sa.any_(uuid_array({job_id for *_, job_id in current}))
            )
        )
    }
    free: dict[tuple[UUID, int], list[UUID]] = {}
    for slot_id, attempt_number, target_ordinal, job_id in current:
        index = slot_agent_index(agents[job_id], target_ordinal, attempt_number)
        free.setdefault((job_id, index), []).append(slot_id)
    replaced = sa.exists().where(
        RunGroupAttemptExecution.replaces_trial_id == Trial.trial_id
    )
    owed = await session.execute(
        sa.select(Trial.trial_id, Trial.job_id, Trial.harbor_payload["config"]["agent"])
        .where(
            Trial.job_id == sa.any_(uuid_array(agents)),
            rerunnable_trial(Trial),
            authoritative_trial(Trial),
            ~replaced,
        )
        .order_by(Trial.job_id, Trial.finished_at.asc().nulls_last(), Trial.trial_id)
    )
    pairs: dict[UUID, UUID] = {}
    for trial_id, job_id, agent in owed:
        for index in _agent_indices(agent, agents[job_id]):
            if slots := free.get((job_id, index)):
                pairs[slots.pop(0)] = trial_id
                break
    return pairs


#: Fields a launch no longer has that older stored launches still carry: a spend
#: limit, and a forced continuation (each task decides its own).
_RETIRED_LAUNCH_FIELDS = frozenset({"max_spend_per_run_usd", "continue_until_budget"})


def _current_launch(run: object) -> object:
    """A stored launch's run without the fields the launch form no longer has."""
    if not isinstance(run, dict):
        return run
    return {
        key: value for key, value in run.items() if key not in _RETIRED_LAUNCH_FIELDS
    }


_SUBMITTERS_KEYS = (
    "this run used its submitter's stored credentials, so only they can run it again"
)


async def require_own_seat_keys(
    session: AsyncSession, siblings: Sequence[RunGroup], principal: Principal
) -> None:
    """Refuse another person's Run again of a team whose seats ran on saved keys,
    picked for it or named: the launch shows only the named ones."""
    teams = [
        sibling.group_id
        for sibling in siblings
        if sibling.submitted_by != principal.user_id
        and ((sibling.launch_request or {}).get("run") or {}).get("team_lineup")
    ]
    if teams and await session.scalar(
        sa.select(
            sa.exists().where(
                RunGroupTeamTargetSeat.group_id.in_(teams),
                RunGroupTeamTargetSeat.credential_id.is_not(None),
            )
        )
    ):
        raise RunGroupForbidden(_SUBMITTERS_KEYS)


def stored_launch_runs(
    group: RunGroup, siblings: Sequence[RunGroup], principal: Principal
) -> list[RunGroupLaunchRequest]:
    """The siblings' stored launches as Run again replays them for *principal*; refused
    when one is missing or no longer fits, or binds what only its submitter may use."""
    stored = [sibling.launch_request for sibling in siblings]
    if any(launch is None for launch in stored):
        raise RunGroupRefused(
            "this run was launched before runs kept their launch; launch it from its "
            "benchmark instead"
        )
    try:
        runs = [
            RunGroupLaunchRequest.model_validate(_current_launch(launch["run"]))  # type: ignore[index]
            for launch in stored
        ]
    except (ValidationError, KeyError, TypeError) as exc:
        raise RunGroupRefused(
            "this run's stored launch no longer fits the launch form; launch it from "
            "its benchmark instead"
        ) from exc
    if group.submitted_by != principal.user_id:
        if any(run.start_sh is not None for run in runs):
            raise RunGroupForbidden(
                "only the package run's original submitter may run it again"
            )
        # A launch that named no credential still binds the ones it was given.
        if any(
            run.credential_id or run.judge_credential_id or run.seat_credential_ids
            for run in runs
        ) or any(
            sibling.agent_credential_id or sibling.judge_credential_id
            for sibling in siblings
        ):
            raise RunGroupForbidden(_SUBMITTERS_KEYS)
        # A draft runs for its owner alone, so the launch would only be refused later.
        if any(run.task_drafts for run in runs):
            raise RunGroupForbidden(
                "this run ran its submitter's task drafts, so only they can run it "
                "again"
            )
    return runs


def require_newer_version_launch(run: RunGroupLaunchRequest) -> None:
    """Keep the stored package invocation bound to the versions it names."""
    if run.start_sh is not None:
        raise RunGroupRefused("select the newer package version from its benchmark")


async def settled_failed_or_void_tasks(
    session: AsyncSession,
    group: RunGroup,
    void_pairs: dict[UUID, UUID] | None = None,
    *,
    for_summary: bool,
) -> list[tuple[str, str, int]]:
    """Return settled failed or void tasks for Use latest version.
    The shared campaign summary omits failures from purged jobs."""
    pending = (
        awaiting_automatic_retry() if group.cancel_requested_at is None else sa.false()
    )
    failed = sa.and_(
        JobSubmission.status == RunStatus.FAILED,
        JobSubmission.cancel_requested_at.is_(None),
        sa.not_(sa.func.coalesce(pending, sa.false())),
        # A run the group's cancel stopped, stamped or left to finish, is no failure; a
        # stamp after a reopen, or on another group, is left to the check above.
        sa.not_(sa.func.coalesce(_cancel_stopped_clause(group), sa.false())),
        ~_regrade_holds_slot(),
    )
    if void_pairs is None:
        void_pairs = await _void_rerun_pairs(session, group)
    # Review finding shown invalid: a void or failed trial of a succeeded job has no
    # score, so it counts as failed here as it does for Retry failed's trial rerun,
    # and the guide's "Failed" rule names it.
    void = list(void_pairs)
    rows = (
        await session.execute(
            sa.select(
                RunGroupAttemptCurrentExecution.slot_id,
                # Only a failed slot Regrade may take needs the evidence read below.
                sa.and_(failed, _operator_regrade_candidates(group)),
                Task.org,
                Task.name,
                Task.version,
            )
            .select_from(RunGroupAttemptCurrentExecution)
            .join(
                RunGroupAttemptExecution,
                sa.and_(
                    RunGroupAttemptExecution.slot_id
                    == RunGroupAttemptCurrentExecution.slot_id,
                    RunGroupAttemptExecution.attempt_number
                    == RunGroupAttemptCurrentExecution.attempt_number,
                    RunGroupAttemptExecution.job_id
                    == RunGroupAttemptCurrentExecution.job_id,
                ),
            )
            .join(
                JobSubmission,
                JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
            )
            .join(Task, Task.task_id == RunGroupAttemptExecution.task_id)
            .where(
                RunGroupAttemptExecution.group_id == group.group_id,
                JobSubmission.purged_at.is_(None) if for_summary else sa.true(),
                sa.or_(
                    failed,
                    RunGroupAttemptCurrentExecution.slot_id
                    == sa.any_(uuid_array(void)),
                ),
            )
        )
    ).all()
    # Regrade grades a slot it takes on the version Use latest version would run, so no
    # agent reruns it. Review (a campaign's moved tile goes unclaimed) stands: the
    # regrade's score fills the open tile (its test was deleted in STA-107).
    taken = (
        set(await _slots_regrade_takes(session, group))
        if any(takeable for _, takeable, *_ in rows)
        else set()
    )
    return [
        (org, name, version)
        for slot_id, takeable, org, name, version in rows
        if not (takeable and slot_id in taken)
    ]


async def _runnable_newest_members(
    session: AsyncSession, group: RunGroup, principal: Principal
) -> tuple[list[Task], dict[tuple[str, str], Task]]:
    """The group's benchmark members in order, and each task name's newest member when
    *principal* may run it, as a launch reads them (`_select_custom_tasks`)."""
    assert group.custom_benchmark_id is not None
    # Review finding shown invalid: this runs only with a failed or void slot and reads
    # the whole membership as every launch does (`_select_custom_tasks`); the largest
    # benchmark (330 members) took 24 ms (19 ms for four columns, 2026-11-13), and no
    # incident asks for a narrower read, so the shared member query stays.
    rows = (
        await session.execute(
            member_rows_query(group.custom_benchmark_id, principal).add_columns(
                selection_runnable(principal, pinned=group.campaign_id is not None)
            )
        )
    ).all()
    members = [task for _, task, _ in rows]
    # A launch holding a task the caller may read but not run refuses the whole set.
    runnable = {task.task_id for _, task, may_run in rows if may_run}
    newest = {
        name: task
        for name, task in newest_by_name(members).items()
        if task.task_id in runnable
    }
    return members, newest


async def _regrade_versions(
    session: AsyncSession,
    group: RunGroup,
    principal: Principal,
    task_ids: Collection[UUID],
) -> dict[UUID, Task]:
    """The version a Regrade grades for each of *task_ids*: the newer benchmark member
    *principal* may run, else that version itself where they can see it."""
    chosen = {
        task.task_id: task
        for task in await session.scalars(
            sa.select(Task).where(
                Task.task_id == sa.any_(uuid_array(task_ids)), visible_to(principal)
            )
        )
    }
    # A Library dataset's and a compared run's task lists never move, as in
    # `newer_version_task_ids`.
    if group.custom_benchmark_id is None or group.comparison_id is not None:
        return chosen
    keys = [(t.task_id, t.org, t.name, t.version) for t in chosen.values()]
    # A replaced private version leaves its runner's view: its name and number only
    # find the newer member they may run, and nothing else of it is read.
    if hidden := set(task_ids) - chosen.keys():
        unseen = await session.execute(
            sa.select(Task.task_id, Task.org, Task.name, Task.version).where(
                Task.task_id == sa.any_(uuid_array(hidden))
            )
        )
        keys.extend(unseen.tuples())
    _, newest = await _runnable_newest_members(session, group, principal)
    for task_id, org, name, version in keys:
        member = newest.get((org, name))
        if member is not None and member.version > version:
            chosen[task_id] = member
    return chosen


# This stays here for retry state, the rerun and the trial detail projection; it
# shares their `_void_rerun_pairs` and failed-slot rule, and a split would cycle.
async def newer_version_task_ids(
    session: AsyncSession,
    group: RunGroup,
    principal: Principal,
    void_pairs: dict[UUID, UUID] | None = None,
    ran: list[tuple[str, str, int]] | None = None,
) -> list[UUID]:
    """Each newer version, once and in member order, of a task in *ran* (read here when
    the caller passes none), unless a rerun holds that version or its tile is closed."""
    if group.custom_benchmark_id is None:
        return []  # a Library dataset's task list never moves
    if group.comparison_id is not None:
        return []  # a compared run moves with its siblings, which only Run again does
    try:
        # The rerun refuses as Run again does, so it is offered only where it starts.
        [run] = stored_launch_runs(group, [group], principal)
        require_newer_version_launch(run)
        await require_own_seat_keys(session, [group], principal)
    except (RunGroupRefused, RunGroupForbidden):
        return []
    if ran is None:
        ran = await settled_failed_or_void_tasks(
            session, group, void_pairs, for_summary=False
        )
    if not ran:
        return []
    try:
        # A launch the caller could not start names none of the benchmark's members.
        await load_launchable(
            session,
            principal,
            group.custom_benchmark_id,
            campaign=group.campaign_id is not None,
        )
    except (CustomBenchmarkNotFound, CustomBenchmarkConflict):
        return []
    members, newest = await _runnable_newest_members(session, group, principal)
    wanted = {
        newest[org, name].task_id
        for org, name, version in ran
        if (org, name) in newest and newest[org, name].version > version
    }
    if not wanted:
        return []
    # Review finding shown invalid: a rerun that was cancelled or failed still holds
    # the version, and is retried from that rerun; offering it here again would
    # start a new run for every failure of the same version.
    wanted -= set(
        # Two reruns never both pass this read: every `rerun_request` holds the source's
        # advisory lock from before it until its launch commits.
        await session.scalars(
            sa.select(RunGroupTask.task_id)
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.launch_request["rerun_of"].astext == str(group.group_id),
                RunGroupTask.task_id == sa.any_(uuid_array(wanted)),
            )
        )
    )
    if group.campaign_id is not None and wanted:
        wanted = set(
            await session.scalars(
                sa.select(CampaignTask.task_id)
                .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
                .where(
                    CampaignTask.campaign_id == group.campaign_id,
                    CampaignTask.task_id == sa.any_(uuid_array(wanted)),
                    CampaignTask.state == "open",
                    Campaign.status.in_(LIVE_STATUSES),
                )
            )
        )
    order = {task.task_id: ordinal for ordinal, task in enumerate(members)}
    return sorted(wanted, key=order.__getitem__)


def _operator_regrade_candidates(group: RunGroup) -> sa.ColumnElement[bool]:
    """The failed current slots an operator's Regrade grades again: a grading failure,
    or any failed grading-only job, that ran for one slot and names output to grade."""
    if group.cancel_requested_at is not None:
        return sa.false()  # only Retry cancelled group reopens a cancelled group
    agent_source = aliased(JobSubmission)
    # A grading-only job cannot yet clone a gateway route, so it is not offered one.
    output_ref_alone = sa.and_(
        JobSubmission.retained_output_ref.is_not(None),
        ~sa.exists().where(JobGatewayRoute.job_id == JobSubmission.job_id),
    )
    return sa.and_(
        _operator_retry_candidates(group),
        # A grading-only job ran no agent, whatever stage an older worker stamped.
        sa.or_(
            JobSubmission.failure_stage == "grader",
            JobSubmission.retry_of_trial_id.is_not(None),
            JobSubmission.source_agent_job_id.is_not(None),
        ),
        sa.or_(
            JobSubmission.source_agent_job_id.is_(None),
            sa.exists().where(
                agent_source.job_id == JobSubmission.source_agent_job_id,
                agent_source.purged_at.is_(None),
            ),
        ),
        # Graded in place: only its kept trial regrades, by Harbor's rule per trial;
        # its output ref is the in-place agent tree, which no grader job follows.
        sa.or_(
            ~JobSubmission.sandbox_graded_in_place,
            sa.exists().where(Trial.job_id == JobSubmission.job_id),
        ),
        _ran_for_one_slot(),
        sa.or_(
            output_ref_alone,
            JobSubmission.retry_of_trial_id.is_not(None),
            sa.exists().where(Trial.job_id == JobSubmission.job_id),
        ),
    )


@dataclass(frozen=True, slots=True)
class _RegradeCandidate:
    """A current job's retained trial and its source lineage."""

    trial: Trial | None
    task: Task | None
    graded_in_place: bool
    root_id: UUID | None
    source_id: UUID | None
    provenance: dict[str, Any] | None
    purged_at: datetime | None  # the current job's own
    status: RunStatus
    terminal_status: RunStatus | None
    owner: str  # the user a press regrades as, and whose task access it applies
    slot_id: UUID


@dataclass(frozen=True, slots=True)
class _RegradeEvidence:
    """The batched reads that decide each Regrade candidate's withheld reason."""

    resolved: Mapping[UUID, RegradeRoot]
    root_trials: Mapping[UUID, Trial]
    sources: Mapping[UUID, JobSubmission]
    trial_payloads: Mapping[UUID, list[Mapping[str, Any]]]
    #: The calculator's validated one-trial counts; a payload list alone proves nothing.
    trial_counts: Mapping[UUID, int]
    proven_failures: Mapping[tuple[UUID, UUID], AttemptFailure]
    refusals: Mapping[UUID, list[Trial]]
    active: frozenset[UUID]  # lineage roots with a regrade queued or running
    chosen: Mapping[tuple[str, UUID], Task]  # (owner, root's task): version it may run

    @classmethod
    async def read(
        cls,
        session: AsyncSession,
        group: RunGroup,
        found: Sequence[_RegradeCandidate],
    ) -> _RegradeEvidence:
        """Read the evidence of every candidate in *found*, slots of *group*, in batched
        reads, before any task.toml."""
        # Review (PR 2618): one read per distinct job owner, and a group's jobs share
        # its submitter, so a group makes one role read and one version read here.
        principals = {
            user_id: await owner_principal(session, user_id)
            for user_id in {candidate.owner for candidate in found}
        }
        # A source-only regrade's own trials and its source agent's, as the press reads.
        payload_job_ids: set[UUID] = set()
        for candidate in found:
            if candidate.root_id is None and candidate.source_id is not None:
                payload_job_ids.add(candidate.source_id)
                if candidate.trial is not None and candidate.trial.job_id is not None:
                    payload_job_ids.add(candidate.trial.job_id)
        trial_payloads = await source_agent_trial_payloads(session, payload_job_ids)
        proven_source_ids = {
            identity
            for candidate in found
            if candidate.root_id is None
            and (
                identity := proven_source_identity(
                    candidate.source_id, candidate.provenance
                )
            )
            is not None
        }
        proven_source_failures = await recorded_source_failures(
            session, proven_source_ids
        )
        # The press regrades the lineage root's record, the trial a regrade job graded.
        root_ids = {
            candidate.root_id for candidate in found if candidate.root_id is not None
        }
        root_trials = (
            {
                trial.trial_id: trial
                for trial in await session.scalars(
                    sa.select(Trial).where(
                        Trial.trial_id == sa.any_(uuid_array(root_ids))
                    )
                )
            }
            if root_ids
            else {}
        )
        candidates = dict(root_trials)
        # Review note: plain runs join the walk for their trial counts. Its source reads
        # skip ids with no `source_agent_job_id`, so they cost one batched job read.
        candidates.update(
            {
                candidate.trial.trial_id: candidate.trial
                for candidate in found
                if candidate.root_id is None and candidate.trial is not None
            }
        )
        resolved_roots = await resolve_regrade_roots(session, list(candidates.values()))
        root_trials = {
            trial_id: resolved_roots[trial_id].trial for trial_id in root_trials
        }
        # A press grades the version `_regrade_versions` picks for its root's task, read
        # once per owner.
        lineages: defaultdict[str, set[UUID]] = defaultdict(set)
        for candidate in found:
            root = root_trials.get(candidate.root_id) if candidate.root_id else None
            graded = root or candidate.trial
            if candidate.trial is not None and graded and graded.task_id:
                lineages[candidate.owner].add(graded.task_id)
        chosen: dict[tuple[str, UUID], Task] = {}
        for user_id, task_ids in lineages.items():
            versions = await _regrade_versions(
                session, group, principals[user_id], task_ids
            )
            chosen.update(
                ((user_id, task_id), task) for task_id, task in versions.items()
            )
        source_ids = {
            candidate.source_id or root_trials[candidate.root_id].job_id
            for candidate in found
            if candidate.root_id is not None and candidate.root_id in root_trials
        } | {
            candidate.source_id or candidate.trial.job_id
            for candidate in found
            if candidate.root_id is None and candidate.trial is not None
        }
        source_ids.discard(None)
        sources = (
            {
                source.job_id: source
                for source in await session.scalars(
                    sa.select(JobSubmission)
                    .where(
                        JobSubmission.job_id
                        == sa.any_(uuid_array(filter(None, source_ids)))
                    )
                    .options(selectinload(JobSubmission.provider_phases))
                )
            }
            if source_ids
            else {}
        )
        roots = {
            root_trials[candidate.root_id].trial_id
            if candidate.root_id in root_trials
            else candidate.trial.trial_id
            for candidate in found
            if candidate.trial is not None
        }
        # `_trial_regrade_job` refuses a root whose regrade is queued or running.
        in_flight = (
            replacement_gradings(*roots)
            .with_only_columns(JobSubmission.retry_of_trial_id)
            .where(JobSubmission.status.in_(GRADING_REPLACEMENT_ACTIVE))
            .order_by(None)  # a set of roots needs no ranking
        )
        active = frozenset(
            root for root in (await session.scalars(in_flight) if roots else ()) if root
        )
        # The walk counted each root's job and source job (`RegradeRoot`); one more read
        # counts any job it did not.
        walk_counts = {
            job_id: count
            for root in resolved_roots.values()
            if not root.cyclic
            for job_id, count in (
                (root.trial.job_id, root.trial_count),
                (root.source_agent_job_id, root.source_trial_count),
            )
            if job_id is not None
        }
        trial_counts = dict(
            await source_job_trial_counts(
                session,
                {job_id for job_id in payload_job_ids | source_ids if job_id}
                - walk_counts.keys(),
            )
        )
        trial_counts.update(
            (job_id, count)
            for job_id, count in walk_counts.items()
            if count is not None
        )
        return cls(
            resolved=resolved_roots,
            root_trials=root_trials,
            sources=sources,
            trial_payloads=trial_payloads,
            trial_counts=trial_counts,
            proven_failures=proven_source_failures,
            refusals=await regrade_refusals(session, roots),
            active=active,
            chosen=chosen,
        )

    def graded(self, candidate: _RegradeCandidate) -> Trial | None:
        """The lineage root whose record a press would grade for *candidate*."""
        root = self.root_trials.get(candidate.root_id) if candidate.root_id else None
        return root or candidate.trial

    def version(self, candidate: _RegradeCandidate) -> Task | None:
        """The task version a press grades for *candidate*: the one `_regrade_versions`
        picks for its root's task, as `_trial_regrade_job` names it."""
        trial, graded = candidate.trial, self.graded(candidate)
        if trial is None:
            return candidate.task
        if graded is None or graded.task_id is None:
            return None  # `regrade_task_choices` lists no version of a taskless root
        return self.chosen.get((candidate.owner, graded.task_id))

    def source(self, candidate: _RegradeCandidate) -> JobSubmission | None:
        """The job holding the agent run whose record a press grades for *candidate*."""
        root, trial = candidate.root_id, candidate.trial
        record = self.root_trials.get(root) if root is not None else trial
        key = candidate.source_id or (record.job_id if record is not None else None)
        return self.sources.get(key) if key is not None else None

    def reads_toml(self, candidate: _RegradeCandidate) -> bool:
        """Whether the press's task.toml rule can refuse *candidate*: its record's run
        graded in place, or it grades another version than the one that run ran."""
        task, graded, source = (
            self.version(candidate),
            self.graded(candidate),
            self.source(candidate),
        )
        if candidate.trial is None or task is None or graded is None:
            return False
        in_place = candidate.graded_in_place or (
            source is not None and source.sandbox_graded_in_place
        )
        return in_place or task.task_id != graded.task_id

    def regrades_of(self, candidate: _RegradeCandidate) -> list[Trial]:
        """The refused regrades of the record a press would grade for *candidate*."""
        graded = self.graded(candidate)
        return self.refusals.get(graded.trial_id, []) if graded is not None else []

    def withheld(self, candidate: _RegradeCandidate) -> str | None:
        """The refusal a press would skip *candidate* for, read before any task.toml,
        or None when a press would grade it."""
        trial, root, source_id = candidate.trial, candidate.root_id, candidate.source_id
        provenance = candidate.provenance
        if not _replaceable_execution(
            candidate.purged_at, candidate.status, candidate.terminal_status
        ):
            return _UNREPLACEABLE_EXECUTION  # the press checks it before regrading
        if root is None and source_id is not None:
            # The press checks a source-only regrade's trials before its record.
            identity = proven_source_identity(source_id, provenance)
            own_job = trial.job_id if trial is not None else None
            own_payloads = self.trial_payloads.get(own_job, []) if own_job else []
            retained_payloads = self.trial_payloads.get(source_id, [])
            if refusal := _source_only_refusal(
                provenance,
                self.proven_failures.get(identity) if identity else None,
                _SourceEvidence.read(
                    own_payloads,
                    self.trial_counts.get(own_job) if own_job is not None else None,
                ),
                _SourceEvidence.read(
                    retained_payloads, self.trial_counts.get(source_id)
                ),
            ):
                return refusal
        resolution_id = root or (
            trial.trial_id if trial is not None and source_id is not None else None
        )
        resolution = self.resolved.get(resolution_id) if resolution_id else None
        if resolution is not None and resolution.cyclic:
            return GRADING_LINEAGE_CYCLIC
        if resolution is not None and resolution.source_failure is not None:
            return source_agent_failure_refusal(resolution.source_failure)
        graded = self.graded(candidate)
        if trial is not None and graded is not None and graded.trial_id in self.active:
            return _REGRADE_ALREADY_ACTIVE  # `_trial_regrade_job` checks it next
        if root is not None or trial is not None:
            source_trial = self.root_trials.get(root) if root is not None else trial
            source = self.source(candidate)
            if source_trial is None or source is None or source.purged_at is not None:
                return GRADING_OUTPUTS_UNAVAILABLE
            if not agent_outputs_recorded(source_trial.harbor_payload):
                return RETAINED_AGENT_RESULT_MISSING
            proven = (
                has_provenance_decision(provenance)
                and provenance_failure(provenance) is None
            )
            if not proven:
                count = (
                    self.trial_counts.get(source_trial.job_id)
                    if source_trial.job_id is not None
                    else None
                )
                refusal = source_agent_refusal(
                    source_trial.harbor_payload,
                    source_agent_requests(source_trial.harbor_payload, count),
                )
                if refusal:
                    return refusal
            # `retry_grading_job` finds no version of the root's task the owner may run.
            if trial is not None and graded and self.version(candidate) is None:
                # Review: `no task None` is the press's `no_task_refusal` text (#2436).
                return no_task_refusal(graded.task_id)
            if refusal := grading_evidence_refusal(source, source_trial):
                return refusal
        task = self.version(candidate)
        if trial is None or task is None or graded is None:
            return None  # A retained CAS tree can be regraded without a trial row.
        if task.archive_digest is None:  # `regrade_task_choices` refuses it unread
            return task_regrade_refusal_reason([NO_STORED_BUNDLE])
        if self.reads_toml(candidate):
            return None  # `_withheld_regrades` applies the press's task.toml rule
        # Its record's run ran this version's steps, so only Harbor's recorded verdict
        # on that record can refuse it (no read).
        refusal = recorded_version_refusal(
            task.task_id, graded, self.regrades_of(candidate)
        )
        # The press names it among the task's reasons (`regrade_task_choices`).
        return task_regrade_refusal_reason([refusal]) if refusal else None


# Review (PR 2618, 2911): splitting out the Regrade preview and its version choice is a
# separate refactor (Git rule 3); they share this module's candidate clause, refusals
# and `_runnable_newest_members`, which a split would move or import back. A declined
# finding's reason stays at its code (Code rule 2, Git rule 8).
async def _regrade_candidates(
    session: AsyncSession,
    group: RunGroup,
    pressed_by: str,
    *only: sa.ColumnElement[bool],
) -> list[_RegradeCandidate]:
    """The current slots the Regrade count holds, each with the trial a press grades;
    *only* narrows them."""
    kept = aliased(Trial)  # the candidate clause has its own EXISTS over Trial
    own = kept.job_id == JobSubmission.job_id
    rows = await session.execute(
        # One trial per job, the one the press grades (`_regrade_trial_id`).
        sa.select(
            kept,
            Task,
            JobSubmission.sandbox_graded_in_place,
            JobSubmission.retry_of_trial_id,
            JobSubmission.source_agent_job_id,
            JobSubmission.source_agent_provenance,
            JobSubmission.purged_at,
            JobSubmission.status,
            JobSubmission.terminal_status,
            # A press regrades as the job's owner, else as whoever pressed it.
            sa.func.coalesce(JobSubmission.submitted_by, pressed_by),
            RunGroupAttemptCurrentExecution.slot_id,
        )
        .distinct(JobSubmission.job_id)
        .select_from(RunGroupAttemptCurrentExecution)
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
                RunGroupAttemptExecution.job_id
                == RunGroupAttemptCurrentExecution.job_id,
            ),
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .outerjoin(kept, sa.or_(own, kept.trial_id == JobSubmission.retry_of_trial_id))
        # A press grades a slot with no trial on the slot's own task.
        .outerjoin(
            Task,
            Task.task_id
            == sa.func.coalesce(kept.task_id, RunGroupAttemptExecution.task_id),
        )
        .where(
            RunGroupAttemptExecution.group_id == group.group_id,
            _operator_regrade_candidates(group),
            *only,
        )
        .order_by(JobSubmission.job_id, ~own, kept.trial_id)
    )
    return [_RegradeCandidate(*row) for row in rows.tuples()]


# Review (retry-state reads Regrade evidence twice) stands: the second read took 22 to
# 26 ms of server time, 14 to 17% of a request (production, 2026-11-27), and only 6 to
# 7 ms (21 to 22 statements) repeats the first whoever asks, in-region round trips
# unmeasured: too little to couple a viewer's read to the submitter's.
async def _slots_regrade_takes(session: AsyncSession, group: RunGroup) -> list[UUID]:
    """The failed slots whose kept trial a Regrade press grades on the newest version,
    read without task.toml; Use latest version leaves these to it."""
    # The press's own candidates, by kept evidence and not by grader code (review): a
    # press grades any one-slot grader failure, so its agent needs no new run.
    # Review (an unscored newer-version regrade never reaches Use latest version)
    # stands: Regrade still offers the slot, and Retry failed still reruns it.
    found = await _regrade_candidates(
        session, group, group.submitted_by, _slot_trial(regrade_evidence)
    )
    if not found:
        return []  # a quiet group's summary pass sends no evidence reads
    evidence = await _RegradeEvidence.read(session, group, found)
    taken: list[UUID] = []
    for candidate in found:
        graded, task = evidence.graded(candidate), evidence.version(candidate)
        if evidence.withheld(candidate) is not None or graded is None or task is None:
            continue
        if evidence.reads_toml(candidate) and (
            # Harbor's same-steps rule reads the version's task.toml; with no steps on
            # either side it cannot refuse, else Use latest version keeps the task.
            task.runtime_has_explicit_steps is not False
            or recorded_step_names(graded.harbor_payload)
            or recorded_version_refusal(
                task.task_id, graded, evidence.regrades_of(candidate)
            )
        ):
            continue
        taken.append(candidate.slot_id)
    return taken


async def _withheld_regrades(
    session: AsyncSession,
    group: RunGroup,
    storage: ObjectStorage,
    principal: Principal,
) -> tuple[Counter[str], list[Task | None]]:
    """The counted slots a press would skip, by the refusal it would name (#2436),
    and the version a press grades for each slot the panel offers."""
    # Review (the count holds runs the newest version's lane admission refuses) stands:
    # admission resolves images and may start a publish, which a read must not; the
    # press names that refusal in `skipped_details`, and a launch of that version on
    # that lane is refused alike, so Use latest version could not run it either.
    found = await _regrade_candidates(session, group, principal.user_id)
    evidence = await _RegradeEvidence.read(session, group, found)
    withheld: Counter[str] = Counter()
    offered: list[Task | None] = []
    to_read: list[tuple[Trial, Task, list[Trial]]] = []
    for candidate in found:
        graded, task = evidence.graded(candidate), evidence.version(candidate)
        if (reason := evidence.withheld(candidate)) is not None:
            withheld[reason] += 1
        elif evidence.reads_toml(candidate) and graded is not None and task is not None:
            to_read.append((graded, task, evidence.regrades_of(candidate)))
        else:
            offered.append(task)
    # One concurrent read per distinct bundle, never one serial read per slot.
    tasks = {task.archive_digest: task for _, task, _ in to_read}
    texts = dict(
        zip(
            tasks,
            await asyncio.gather(
                *(stored_task_toml(task, storage=storage) for task in tasks.values()),
                return_exceptions=True,
            ),
            strict=True,
        )
    )
    for graded, task, regrades in to_read:
        text = texts[task.archive_digest]
        if isinstance(text, (RegradeEligibilityUnavailable, TaskStorageUnreachable)):
            offered.append(task)  # unreadable now: the press names the reason
            continue
        if isinstance(text, BaseException):
            raise text
        reasons = await task_toml_regrade_reasons(task, text, graded, regrades)
        refusal = task_regrade_refusal_reason(reasons)
        if refusal is not None:
            withheld[refusal] += 1
        else:
            offered.append(task)
    return withheld, offered


async def _grades_newest_members(
    session: AsyncSession, group: RunGroup, versions: Sequence[Task | None]
) -> bool:
    """Whether each of *versions* is the same as the newest member of its `org/name`
    in the group's benchmark, whoever may run it; false if the name left it."""
    if group.custom_benchmark_id is None or not versions:
        return False  # a Library dataset has no benchmark to be newest in
    # Review note: no reader filter. A newer member the reader cannot see, a revoked
    # share included, only makes this false and names nothing; a filtered read would
    # claim "newest" untruly. Production, 2026-11-28 19:43Z: of 370 custom groups none
    # had a submitter without benchmark read or an unseen member; no task share rows.
    rows = await session.execute(
        sa.select(Task.org, Task.name, sa.func.max(Task.version))
        .join(
            CustomBenchmarkTask,
            sa.and_(
                CustomBenchmarkTask.task_id == Task.task_id,
                CustomBenchmarkTask.task_digest == Task.digest,
            ),
        )
        .where(CustomBenchmarkTask.benchmark_id == group.custom_benchmark_id)
        .group_by(Task.org, Task.name)
    )
    newest = {(org, name): version for org, name, version in rows.tuples()}
    return all(
        task is not None
        and (name := (task.org, task.name)) in newest
        and task.version == newest[name]
        for task in versions
    )


@dataclass(frozen=True, slots=True)
class GradingRegrade:
    """What an operator's Regrade passes to the task page's regrade: the meter, task
    storage, estimate inputs, principal's limits and another version's admission."""

    meter: CostMeter
    storage: ObjectStorage
    estimated_tokens_per_trial: int
    blended_usd_per_million_tokens: float
    may_spend_owner_keys: bool
    lane_refusal: Callable[[str], str | None]
    admit_version: AdmitTaskVersion | None = None
    pending_publishes: dict[UUID, ImagePublishPlan] | None = None


LineageCursor = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class AttemptExecutionRead:
    attempt_number: int
    job_id: UUID
    predecessor_job_id: UUID | None
    reason_code: SystemErrorKind | None
    next_attempt_at: datetime | None
    automatic_retry_decision: str | None
    automatic_retry_error: str | None
    automatic_retry_evaluated_at: datetime | None
    is_current: bool


@dataclass(frozen=True, slots=True)
class GroupAttemptExecutionRead:
    """One attempt of a run-group slot, as the lineage read returns it."""

    slot_id: UUID
    task_id: UUID
    task_ordinal: int
    target_ordinal: int
    sample_ordinal: int
    attempt_number: int
    job_id: UUID
    job_task_id: UUID | None
    predecessor_job_id: UUID | None
    status: RunStatus
    reason_code: SystemErrorKind | None
    failure_reason: str | None
    operator_retry_reason: SystemErrorKind | None
    next_attempt_at: datetime | None
    automatic_retry_decision: str | None
    automatic_retry_error: str | None
    automatic_retry_evaluated_at: datetime | None
    automatic_retry_state: Literal["pending", "evaluated", "not_applicable"]
    is_current: bool
    job_outcomes: TrialOutcomeCountsRead = field(default_factory=TrialOutcomeCountsRead)
    void_trials: list[VoidTrialRead] = field(default_factory=list)
    job_slot_count: int = 1


@dataclass(frozen=True, slots=True)
class GroupOperatorRetryStateRead:
    """Retry counts and current-source launch authority for the group operator."""

    active_count: int
    pending_count: int
    retryable_count: int
    unavailable_count: int
    can_run_again: bool = False
    recoverable_count: int = 0
    #: 458: what replacing every retryable slot is estimated to cost.
    retryable_estimated_usd: Decimal = Decimal(0)
    #: The retryable slots a Regrade would grade again without running the agent.
    regradable_count: int = 0
    #: The slots Regrade withholds from that count, by the refusal a press would name.
    regrade_skipped_details: dict[str, int] = field(default_factory=dict)
    #: Whether no such slot grades an older version than its benchmark has.
    regrade_on_newest: bool = False
    #: The slots a void rerun replaces: void or failed trials of succeeded jobs.
    void_rerun_count: int = 0
    #: The newer task ids Use latest version would run, once each, in member order.
    newer_version_task_ids: list[UUID] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ResultRecoveryResult:
    group_id: UUID
    recovered_job_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class AttemptReplacementResult:
    execution: AttemptExecutionRead
    replayed: bool


@dataclass(frozen=True, slots=True)
class AttemptRetryPolicy:
    """Stable group-wide retry ceilings; timing is derived by the service."""

    max_retries: int
    #: The automatic scheduler's frozen ceiling; an operator retry carries none.
    spend_ceiling_usd: Decimal | None


class RunGroupRetryPending(RunGroupRefused):
    """A terminal failure exists but its durable classification has not landed."""


class RunGroupRetryExhausted(RunGroupRefused):
    """A typed retry was eligible but its frozen automatic budget refused it."""

    def __init__(self, reason: RetryScheduleReason) -> None:
        self.reason = reason
        message = {
            RetryScheduleReason.RETRY_COUNT_EXHAUSTED: (
                "retry count ceiling is exhausted"
            ),
            RetryScheduleReason.SPEND_CEILING_EXCEEDED: (
                "retry spend ceiling is exhausted"
            ),
            RetryScheduleReason.SCHEDULE_WINDOW_EXCEEDED: (
                "retry schedule window is exhausted"
            ),
        }[reason]
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class AutomaticRetryBatchResult:
    """Counts from one automatic retry batch, with the source jobs it decided."""

    evaluated: int
    created: int
    exhausted: int
    refused: int
    #: Source jobs whose decision this batch wrote; reported, never compared.
    sources: tuple[UUID, ...] = field(default=(), compare=False)
    #: Eligible sources a batch skipped for a lock and left undecided; a call that
    #: names its sources waits for their locks instead, so its `held` is empty.
    held: tuple[UUID, ...] = field(default=(), compare=False)
    #: Candidates no longer due when this call reached them, because another call
    #: decided or replaced them first; the startup drain counts them as progress.
    decided_elsewhere: tuple[UUID, ...] = field(default=(), compare=False)
    #: Sources whose retained evidence was temporarily unreachable and remain due.
    deferred: tuple[UUID, ...] = field(default=(), compare=False)


@dataclass(frozen=True, slots=True)
class OperatorRetryResult:
    group_id: UUID
    affected_count: int
    created_count: int
    skipped_count: int
    replayed: bool
    replacement_job_ids: tuple[UUID, ...]
    #: 458: why each skipped slot got no replacement; empty on a replay.
    skipped_reasons: Mapping[str, int] = field(default_factory=dict)
    #: Each refusal's own text to its slot count; never stored, so empty on a replay.
    skipped_details: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AutomaticRetryCandidate:
    slot: RunGroupAttemptSlot
    current: RunGroupAttemptCurrentExecution
    execution: RunGroupAttemptExecution
    source: JobSubmission
    group: RunGroup


def _automatic_retry_jitter(
    slot_id: UUID, attempt_number: int, job_id: UUID
) -> timedelta:
    seed = f"{slot_id}:{attempt_number}:{job_id}".encode()
    milliseconds = int.from_bytes(hashlib.sha256(seed).digest()[:2]) % 5_001
    return timedelta(milliseconds=milliseconds)


async def read_run_group_attempt_execution_history(
    session: AsyncSession,
    slot_id: UUID,
    principal: Principal,
) -> tuple[AttemptExecutionRead, ...]:
    """Read slot ancestry for an authorized owner, operator or benchmark recipient."""
    slot = await session.get(RunGroupAttemptSlot, slot_id)
    if slot is None:
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    group = await session.get(RunGroup, slot.group_id)
    if group is None or not await can_see_run_group(session, group, principal):
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    current = await session.get(RunGroupAttemptCurrentExecution, slot_id)
    if current is None:
        raise RunGroupRefused("logical attempt slot has no current execution")
    executions = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.slot_id == slot_id)
            .order_by(RunGroupAttemptExecution.attempt_number)
        )
    )
    return tuple(
        AttemptExecutionRead(
            attempt_number=row.attempt_number,
            job_id=row.job_id,
            predecessor_job_id=row.predecessor_job_id,
            reason_code=row.reason_code,
            next_attempt_at=row.next_attempt_at,
            automatic_retry_decision=row.automatic_retry_decision,
            automatic_retry_error=row.automatic_retry_error,
            automatic_retry_evaluated_at=row.automatic_retry_evaluated_at,
            is_current=row.attempt_number == current.attempt_number
            and row.job_id == current.job_id,
        )
        for row in executions
    )


async def list_run_group_attempt_execution_history(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    *,
    limit: int,
    cursor: LineageCursor | None,
) -> tuple[tuple[GroupAttemptExecutionRead, ...], int, LineageCursor | None]:
    """Page group ancestry for an authorized owner, operator or benchmark recipient."""
    group = await session.get(RunGroup, group_id)
    if group is None or not await can_see_run_group(session, group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    if group.submitted_by != principal.user_id and not await open_groups(
        session, [group_id], principal
    ):
        return (), 0, None

    audit = can_read_run_group(group, principal)
    conditions = [RunGroupAttemptExecution.group_id == group_id]
    if not audit:
        conditions.append(JobSubmission.purged_at.is_(None))
    total = int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptExecution)
            .join(
                JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id
            )
            .where(*conditions)
        )
        or 0
    )
    predecessor = aliased(JobSubmission)
    previous: Any = RunGroupAttemptExecution.predecessor_job_id
    if not audit:
        previous = sa.case(
            (
                sa.exists().where(
                    predecessor.job_id == previous, predecessor.purged_at.is_(None)
                ),
                previous,
            )
        )
    coordinates = sa.tuple_(
        RunGroupTask.ordinal,
        RunGroupAttemptSlot.target_ordinal,
        RunGroupAttemptSlot.sample_ordinal,
        RunGroupAttemptExecution.attempt_number,
    )
    query = (
        sa.select(
            RunGroupAttemptExecution,
            RunGroupAttemptSlot.target_ordinal,
            RunGroupAttemptSlot.sample_ordinal,
            RunGroupTask.ordinal,
            JobSubmission,
            RunGroupAttemptCurrentExecution.attempt_number,
            RunGroupAttemptCurrentExecution.job_id,
            # The retry's own rules, so lineage names a reason only for slots it reruns.
            _cancel_stopped_clause(group).label("cancel_stopped"),
            _regrade_holds_slot().label("held"),
            slot_version_readable(
                principal, JobSubmission.task_id, RunGroupAttemptExecution.task_id
            ).label("version_readable"),
            previous,
        )
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptExecution.slot_id,
        )
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == RunGroupAttemptExecution.group_id,
                RunGroupTask.task_id == RunGroupAttemptExecution.task_id,
            ),
        )
        .join(JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id)
        .outerjoin(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptExecution.slot_id,
        )
        .where(*conditions)
        .order_by(*coordinates.clauses)
        .limit(limit + 1)
    )
    if cursor is not None:
        query = query.where(coordinates > cursor)
    rows = (await session.execute(query)).all()
    page_rows = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page_rows[-1]
        next_cursor = (last[3], last[1], last[2], last[0].attempt_number)
    outcomes = await read_job_trial_outcomes(
        session, group_id, [row[0].job_id for row in page_rows]
    )
    # A shared job's trial list rides on its first row of the page, not once per slot.
    listed: set[UUID] = set()
    first_rows: list[bool] = []
    for row in page_rows:
        first_rows.append(row[0].job_id not in listed)
        listed.add(row[0].job_id)
    return (
        tuple(
            GroupAttemptExecutionRead(
                job_outcomes=outcomes[execution.job_id].counts,
                void_trials=outcomes[execution.job_id].void_trials if first else [],
                job_slot_count=outcomes[execution.job_id].slot_count,
                slot_id=execution.slot_id,
                task_id=execution.task_id,
                task_ordinal=task_ordinal,
                target_ordinal=target_ordinal,
                sample_ordinal=sample_ordinal,
                attempt_number=execution.attempt_number,
                job_id=execution.job_id,
                job_task_id=source.task_id if version_readable else None,
                predecessor_job_id=predecessor_job_id,
                status=source.status,
                reason_code=execution.reason_code,
                failure_reason=source.failure_reason,
                operator_retry_reason=_operator_retry_reason(
                    execution,
                    source,
                    group=group,
                    cancel_stopped=bool(cancel_stopped),
                    held=bool(held),
                    is_current=(
                        execution.attempt_number == current_attempt_number
                        and execution.job_id == current_job_id
                    ),
                ),
                next_attempt_at=execution.next_attempt_at,
                automatic_retry_decision=execution.automatic_retry_decision,
                automatic_retry_error=execution.automatic_retry_error,
                automatic_retry_evaluated_at=execution.automatic_retry_evaluated_at,
                automatic_retry_state=_automatic_retry_state(
                    execution,
                    source,
                    group_cancelled=group.cancel_requested_at is not None,
                    held=bool(held),
                    is_current=(
                        execution.attempt_number == current_attempt_number
                        and execution.job_id == current_job_id
                    ),
                ),
                is_current=(
                    execution.attempt_number == current_attempt_number
                    and execution.job_id == current_job_id
                ),
            )
            for first, (
                execution,
                target_ordinal,
                sample_ordinal,
                task_ordinal,
                source,
                current_attempt_number,
                current_job_id,
                cancel_stopped,
                held,
                version_readable,
                predecessor_job_id,
            ) in zip(first_rows, page_rows, strict=True)
        ),
        total,
        next_cursor,
    )


def _automatic_retry_state(
    execution: RunGroupAttemptExecution,
    source: JobSubmission,
    *,
    group_cancelled: bool,
    held: bool,
    is_current: bool,
) -> Literal["pending", "evaluated", "not_applicable"]:
    """The automatic scheduler's state for this execution, as `awaiting_automatic_retry`
    reads it, so a slot a regrade holds is not pending."""
    if execution.automatic_retry_decision is not None:
        return "evaluated"
    if (
        is_current
        and not held
        and not group_cancelled
        and source.status == RunStatus.FAILED
        and source.cancel_requested_at is None
        and source.failure_retryable is True
        and (source.failure_reason or "", source.failure_stage or "")
        in _RETAINED_SYSTEM_FAILURES
    ):
        return "pending"
    return "not_applicable"


def _operator_retry_reason(
    execution: RunGroupAttemptExecution,
    source: JobSubmission,
    *,
    group: RunGroup,
    cancel_stopped: bool,
    held: bool,
    is_current: bool,
) -> SystemErrorKind | None:
    """The reason an operator retry would rerun this execution under, if it would;
    *cancel_stopped* and *held* are its candidate clauses read for this row."""
    if is_current and cancel_stopped and not held:
        # The slots `_operator_retry_candidates` reruns after a group cancel.
        cancelled_reason = _operator_retry_classification(source).reason
        return (
            cancelled_reason if isinstance(cancelled_reason, SystemErrorKind) else None
        )
    if (
        not is_current
        or held
        or group.cancel_requested_at is not None
        or source.status != RunStatus.FAILED
        or source.cancel_requested_at is not None
    ):
        return None
    try:
        reason = _operator_retry_classification(source).reason
    except RunGroupRefused:
        return None
    if (
        reason is not SystemErrorKind.PLATFORM_FAILURE
        and execution.automatic_retry_decision is None
    ):
        return None  # the automatic scheduler still owns a registry reason
    return reason if isinstance(reason, SystemErrorKind) else None


async def _locked_run_group(session: AsyncSession, group_id: UUID) -> RunGroup | None:
    """The group row under FOR UPDATE, read fresh so a cancel committed after an
    earlier load in this session is seen."""
    return await session.scalar(
        sa.select(RunGroup)
        .where(RunGroup.group_id == group_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _runnable_retry_task(
    principal: Principal, task_id: Any, campaign_id: UUID | None = None
) -> sa.ColumnElement[bool]:
    """Authorize the execution's task independently of its historical source job; a
    live campaign's pinned task also retries for its joiners, as it first launched."""
    runnable = (
        sa.select(1)
        .where(Task.task_id == task_id, runnable_to(principal))
        .correlate_except(Task)
        .exists()
    )
    if campaign_id is None:
        return runnable
    pinned = sa.exists().where(
        CampaignTask.campaign_id == campaign_id,
        CampaignTask.task_id == task_id,
        Campaign.campaign_id == campaign_id,
        Campaign.status.in_(("filling", "open")),
        campaign_readable(),
    )
    return sa.or_(runnable, pinned)


async def _can_run_again(
    session: AsyncSession, group: RunGroup, principal: Principal
) -> bool:
    """Project current source execution authority for the Run again action."""
    if group.custom_benchmark_id is None:
        return bool(
            await session.scalar(
                sa.select(
                    sa.exists().where(
                        CanonicalDatasetTask.dataset_id == group.dataset_id,
                        Task.task_id == CanonicalDatasetTask.task_id,
                        Task.digest == CanonicalDatasetTask.task_digest,
                        runnable_to(principal),
                    )
                )
            )
        )
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    CustomBenchmark.benchmark_id == group.custom_benchmark_id,
                    launch_access(principal),
                    CustomBenchmark.archived_at.is_(None),
                    CustomBenchmark.deletion_started_at.is_(None),
                    CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id,
                    _runnable_retry_task(principal, CustomBenchmarkTask.task_id),
                )
            )
        )
    )


async def read_run_group_operator_retry_state(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    storage: ObjectStorage,
) -> GroupOperatorRetryStateRead:
    """Count operator actions, filtering new execution by current task authority."""
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == group_id)
    )
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")

    current_join = sa.and_(
        RunGroupAttemptExecution.slot_id == RunGroupAttemptCurrentExecution.slot_id,
        RunGroupAttemptExecution.attempt_number
        == RunGroupAttemptCurrentExecution.attempt_number,
        RunGroupAttemptExecution.job_id == RunGroupAttemptCurrentExecution.job_id,
    )
    active = JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING))
    # A slot a regrade holds is no failure, as `_operator_retry_candidates` reads it.
    held = _regrade_holds_slot()
    failed = sa.and_(JobSubmission.status == RunStatus.FAILED, ~held)
    # A cancel-stopped slot is explained as unavailable when it cannot be offered.
    ended = sa.or_(failed, _cancel_stopped_clause(group))
    # A cancelled group retries nothing, including trials it let finish.
    pending = (
        awaiting_automatic_retry() if group.cancel_requested_at is None else sa.false()
    )
    runnable = _runnable_retry_task(
        principal, RunGroupAttemptExecution.task_id, group.campaign_id
    )
    failed_retryable = sa.and_(_operator_retry_candidates(group), runnable)
    void_pairs = await _void_rerun_pairs(session, group)
    void_rerun = sa.and_(
        RunGroupAttemptCurrentExecution.slot_id == sa.any_(uuid_array(void_pairs)),
        runnable,
    )
    retryable = sa.or_(failed_retryable, void_rerun)
    row = (
        await session.execute(
            sa.select(
                sa.func.count().filter(active),
                sa.func.count().filter(pending),
                sa.func.count().filter(retryable),
                sa.func.count().filter(ended),
                sa.func.count().filter(sa.and_(failed_retryable, ended)),
                sa.func.count().filter(_recoverable_result_clause()),
                sa.func.count().filter(_operator_regrade_candidates(group)),
                sa.func.count().filter(void_rerun),
            )
            .select_from(RunGroupAttemptCurrentExecution)
            .join(RunGroupAttemptExecution, current_join)
            .join(
                JobSubmission,
                JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
            )
            .where(RunGroupAttemptExecution.group_id == group_id)
        )
    ).one()
    (
        active_count,
        pending_count,
        retryable_count,
        failed_count,
        failed_retryable_count,
        recoverable_count,
        regradable_count,
        void_rerun_count,
    ) = (int(value) for value in row)
    withheld, offered = await _withheld_regrades(session, group, storage, principal)
    regradable_count -= sum(withheld.values())
    # Grouped by source job: a 500-task group polls hundreds of rows, not its slots.
    slots = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(JobSubmission.job_id, sa.func.count())
            .select_from(RunGroupAttemptCurrentExecution)
            .join(RunGroupAttemptExecution, current_join)
            .join(
                JobSubmission,
                JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
            )
            .where(RunGroupAttemptExecution.group_id == group_id, retryable)
            .group_by(JobSubmission.job_id)
        )
    }
    sources = await session.scalars(
        sa.select(JobSubmission)
        .options(
            load_only(JobSubmission.estimated_usd, JobSubmission.harbor_job_config),
            selectinload(JobSubmission.model_route).selectinload(JobModelRoute.targets),
        )
        .where(JobSubmission.job_id == sa.any_(uuid_array(slots)))
    )
    return GroupOperatorRetryStateRead(
        can_run_again=await _can_run_again(session, group, principal),
        retryable_estimated_usd=sum(
            (_slot_spend_or_zero(source) * slots[source.job_id] for source in sources),
            Decimal(0),
        ).quantize(_USD_SCALE, rounding=ROUND_CEILING),
        active_count=active_count,
        pending_count=pending_count,
        retryable_count=retryable_count,
        # A cancelled group's retryable slots include cancelled ones, never failed.
        unavailable_count=failed_count - pending_count - failed_retryable_count,
        void_rerun_count=void_rerun_count,
        recoverable_count=recoverable_count,
        regradable_count=regradable_count,
        # Read only by the submitter, whose access these reasons use, or an admin, who
        # sees every task (`visible_to`), so none names a task its reader cannot see.
        regrade_skipped_details=dict(withheld),
        regrade_on_newest=await _grades_newest_members(session, group, offered),
        newer_version_task_ids=await newer_version_task_ids(
            session, group, principal, void_pairs
        ),
    )


async def replacement_estimates(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> list[tuple[str | None, float]]:
    """Total each submitter's replacement estimates for the account ceiling."""
    rows = await session.execute(
        sa.select(JobSubmission.submitted_by, JobSubmission.estimated_usd).where(
            JobSubmission.job_id == sa.any_(uuid_array(job_ids))
        )
    )
    estimates: defaultdict[str | None, list[float | None]] = defaultdict(list)
    for submitter, estimated_usd in rows.tuples():
        estimates[submitter].append(estimated_usd)
    return [
        (submitter, total_estimated_usd(values))
        for submitter, values in estimates.items()
    ]


async def recover_run_group_results(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> ResultRecoveryResult:
    """445: hand each current failed run whose VM succeeded back to the worker's
    result-processing lane; no VM runs, and a second press finds nothing to do."""
    group = await _locked_run_group(session, group_id)
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    sources = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.job_id.in_(
                    sa.select(RunGroupAttemptCurrentExecution.job_id)
                    .join(
                        RunGroupAttemptSlot,
                        RunGroupAttemptSlot.slot_id
                        == RunGroupAttemptCurrentExecution.slot_id,
                    )
                    .where(RunGroupAttemptSlot.group_id == group_id)
                ),
                _recoverable_result_clause(),
            )
            .order_by(JobSubmission.job_id)
            .with_for_update(key_share=True, of=JobSubmission)
            .execution_options(populate_existing=True)
        )
    )
    recovered: list[UUID] = []
    for source in sources:
        # A job workflow terminalizes a RUNNING row that has a terminal status.
        source.status = RunStatus.RUNNING
        source.finished_at = None
        source.terminalization_attempts = 0
        # Its workflow ended with the FAILED row; the dispatcher starts a new one.
        source.workflow_run_id = None
        source.last_error = None
        # A succeeded proof's only error is the extraction complaint being redone.
        source.terminal_error = None
        source.failure_stage = None
        source.failure_reason = None
        source.failure_retryable = None
        recovered.append(source.job_id)
    await session.flush()
    return ResultRecoveryResult(group_id=group_id, recovered_job_ids=tuple(recovered))


def _retry_request_digest(
    *,
    slot_id: UUID,
    classification: RetryClassification,
    max_retries: int,
    spend_ceiling_usd: Decimal | None,
) -> str:
    """The digest one slot's retry request is stored under; an operator's request
    hashes no ceiling, the automatic scheduler's hashes the group's frozen one."""
    return canonical_run_group_digest(
        {
            "slot_id": str(slot_id),
            "disposition": classification.disposition.value,
            "reason": classification.reason.value,
            "max_retries": max_retries,
            "spend_ceiling_usd": (
                None
                if spend_ceiling_usd is None
                else _canonical_derived_decimal(spend_ceiling_usd)
            ),
        }
    )


def _operator_retry_request_digest(
    *,
    group_id: UUID,
    reason_codes: tuple[SystemErrorKind, ...],
    max_replacements: int,
    regrade: bool,
) -> str:
    """The digest an operator's group retry is stored under, so a resent key that
    names different reasons, another limit or the other action is a different intent."""
    intent: dict[str, Any] = {
        "group_id": str(group_id),
        "reason_codes": sorted(reason.value for reason in reason_codes),
        "max_replacements": max_replacements,
    }
    if regrade:
        intent["action"] = (
            "regrade"  # absent for a rerun, whose stored keys still match
        )
    return canonical_run_group_digest(intent)


def _canonical_derived_decimal(value: Decimal) -> str:
    try:
        return canonical_derived_retry_spend(value)
    except ValueError as exc:
        raise RunGroupRefused("retry spend must be finite and non-negative") from exc


class _RetainedTrial(NamedTuple):
    """Only the timing and result flags needed to protect work during recovery."""

    job_id: UUID
    executions: int
    trial_count: int
    exception_type: str | None
    grade_status: str | None
    setup_started: bool | None
    has_work: bool | None

    def blocks_retry(self, source: JobSubmission) -> bool:
        """A packed job may have kept another slot's successful trial."""
        row = retry_policy_row(source.failure_reason, source.failure_stage)
        if self.executions != 1 or source.failure_retryable is not True:
            return True
        if row is None or not row.automatic:
            return True
        if row.after_trial:
            return False
        return not (
            row.empty_setup_exception is not None
            and self.exception_type == row.empty_setup_exception
            and self.trial_count == 1
            and grade_status_unscored(self.grade_status)
            and self.setup_started is True
            and self.has_work is False
            and source.failure_stage == "agent"
            and source.retry_of_trial_id is None
            and source.source_agent_job_id is None
            and not _is_grading_replacement(source.harbor_job_config)
        )


async def _retained_trials(
    session: AsyncSession, source_job_ids: Sequence[UUID]
) -> list[_RetainedTrial]:
    """Read evidence for the entire batch without fetching trial payloads."""
    if not source_job_ids:
        return []
    payload = Trial.harbor_payload
    executions = (
        sa.select(sa.func.count())
        .select_from(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == Trial.job_id)
        .scalar_subquery()
    )
    work = sa.or_(
        sa.func.coalesce(payload[GATEWAY_USAGE_KEY]["requests"].astext, "0") != "0",
        sa.func.coalesce(Trial.n_cache_tokens, 0) > 0,
        sa.func.coalesce(Trial.cost_usd, 0) > 0,
        *(
            payload[key].astext.is_not(None)
            for key in (
                "agent_setup",
                "agent_execution",
                "agent_result",
                "step_results",
                "verifier",
                "verifier_result",
            )
        ),
        sa.func.coalesce(Trial.n_input_tokens, 0) > 0,
        sa.func.coalesce(Trial.n_output_tokens, 0) > 0,
        sa.exists().where(TrialReward.trial_id == Trial.trial_id),
    )
    result = await session.execute(
        sa.select(
            Trial.job_id,
            executions,
            sa.func.count().over(partition_by=Trial.job_id),
            Trial.exception_type,
            Trial.grade_status,
            sa.func.jsonb_typeof(payload["environment_setup"]["started_at"])
            == "string",
            work,
        ).where(Trial.job_id == sa.any_(uuid_array(source_job_ids)))
    )
    return [_RetainedTrial(*record) for record in result.tuples()]


def _retained_retry_classification(source: JobSubmission) -> RetryClassification:
    if (
        source.failure_stage is None
        and source.failure_reason is None
        and source.failure_retryable is None
    ):
        raise RunGroupRetryPending("terminal failure classification is still pending")
    kind = _RETAINED_SYSTEM_FAILURES.get(
        (source.failure_reason or "", source.failure_stage or "")
    )
    if source.failure_retryable is not True or kind is None:
        raise RunGroupRefused(
            "logical attempt has no retained retryable system failure"
        )
    return classify_retry_outcome(SystemError(kind))


def _operator_retry_classification(source: JobSubmission) -> RetryClassification:
    """445: an operator may rerun any failed run; the caller checks it is failed. A
    succeeded source is only ever reran for its void trials."""
    if source.status is RunStatus.SUCCEEDED:
        return classify_retry_outcome(SystemError(SystemErrorKind.VOID_TRIAL))
    if source.status is RunStatus.CANCELLED:
        return classify_retry_outcome(SystemError(SystemErrorKind.CANCELLED_TRIAL))
    kind = _RETAINED_SYSTEM_FAILURES.get(
        (source.failure_reason or "", source.failure_stage or "")
    )
    if source.failure_retryable is True and kind is not None:
        return classify_retry_outcome(SystemError(kind))
    return classify_retry_outcome(SystemError(SystemErrorKind.PLATFORM_FAILURE))


def _batch_grader_source(source: JobSubmission) -> bool:
    """A Batch grader source whose phase tree is read before the lock."""
    return (
        source.environment == "gcpbatch"
        and source.source_agent_job_id is None
        and source.retry_of_trial_id is None
        and _is_grader_regrade(source)
    )


def _is_grader_regrade(source: JobSubmission) -> bool:
    """A grader-stage failure regrades retained output only when the source backs
    exactly one slot: a packed job records no slot-to-trial link (Macroscope PR 244)."""
    if source.retained_output_ref is None:
        return False
    if source.sandbox_graded_in_place:
        return False  # its output ref is the in-place agent tree; its trial regrades
    if _is_grading_replacement(source.harbor_job_config):
        # A grading replacement is single-slot and has no new agent phase.
        return (
            source.failure_stage == "grader" or source.source_agent_job_id is not None
        )
    if source.failure_stage != "grader":
        return False
    targets = source.harbor_job_config.get("agents")
    attempts = source.harbor_job_config.get("n_attempts")
    return (
        isinstance(targets, list)
        and len(targets) == 1
        and type(attempts) is int
        and attempts == 1
    )


class _SourceProvenanceState(NamedTuple):
    """The stored source fields a pre-read Batch outcome depends on, compared again
    under the retry lock; the tree read takes its inputs by name."""

    retained_output_ref: str | None
    task_id: UUID | None
    environment: str
    source_agent_job_id: UUID | None
    retry_of_trial_id: UUID | None
    task_digest: str | None
    handle: tuple[str, str] | None
    package_copy: PackageCopySpec | None = None

    def compared(self) -> tuple[_SourceProvenanceState, tuple[object, ...] | None]:
        """What the locked check compares: the handle cut to its provider and what the
        tree read checks, so a runner rewrite of any other field compares equal."""
        handle = self.handle
        key = None if handle is None else (handle[0], attested_handle_key(handle[1]))
        return self._replace(handle=None), key


# Review finding shown invalid: an operator Regrade skips this source with its reason
# and stores no decision (`_retry_run_group_failures` logs it and goes on), so the next
# press reads it afresh; only the automatic scheduler stores a refusal, so it defers.
class SourceChangedDuringRead(RunGroupRefused):
    """A source's stored identity moved during its evidence read; retry afresh."""


# Review: the snapshot's readers are the retry coordinator's pre-lock and locked phases;
# keeping them together exposes the shared candidate and identity checks.
@dataclass(frozen=True, slots=True)
class _SourceProvenanceSnapshot:
    """A Batch provenance result and the stored identity that was read for it."""

    state: _SourceProvenanceState
    outcome: dict[str, Any] | None
    error: TaskStorageUnreachable | None = None


def _agent_failed(provenance: Mapping[str, Any] | None) -> bool:
    """Whether source provenance records an agent failure, which a regrade refuses."""
    return provenance is not None and provenance.get("outcome") == "failed"


async def _source_provenance_state(
    session: AsyncSession, source: JobSubmission
) -> _SourceProvenanceState:
    """Read the source ref, task and handle without taking a new lock."""
    # Review: the group task's (task_id, task_digest) FK pins a slot's task, so its
    # digest cannot change in place while the slot exists.
    task_row = (
        (
            await session.execute(
                sa.select(Task.digest, Task.archive_digest).where(
                    Task.task_id == source.task_id
                )
            )
        ).one_or_none()
        if source.task_id is not None
        else None
    )
    digest = task_row.digest if task_row is not None else None
    archive_digest = task_row.archive_digest if task_row is not None else None
    handle = (
        await session.execute(
            sa.select(RunnerHandle.provider, RunnerHandle.handle).where(
                RunnerHandle.job_id == source.job_id
            )
        )
    ).one_or_none()
    return _SourceProvenanceState(
        retained_output_ref=source.retained_output_ref,
        task_id=source.task_id,
        environment=source.environment,
        source_agent_job_id=source.source_agent_job_id,
        retry_of_trial_id=source.retry_of_trial_id,
        task_digest=digest,
        handle=(handle.provider, handle.handle) if handle is not None else None,
        package_copy=source_package_copy(
            digest, archive_digest, source.harbor_job_config
        ),
    )


def _current_slot_candidates(
    group_id: UUID,
    candidates: sa.ColumnElement[bool],
    job_ids: frozenset[UUID] | None,
) -> sa.Select[
    tuple[
        RunGroupAttemptSlot,
        RunGroupAttemptCurrentExecution,
        RunGroupAttemptExecution,
        JobSubmission,
        RunGroup,
    ]
]:
    """Current slots of *group_id* that *candidates* selects, in replacement order.
    The retry loop locks these rows; the regrade budget reads them first, unlocked."""
    return (
        sa.select(
            RunGroupAttemptSlot,
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptExecution,
            JobSubmission,
            RunGroup,
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
                RunGroupAttemptExecution.job_id
                == RunGroupAttemptCurrentExecution.job_id,
            ),
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptSlot.group_id)
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            candidates,
            (
                RunGroupAttemptCurrentExecution.job_id == sa.any_(uuid_array(job_ids))
                if job_ids is not None
                else sa.true()
            ),
        )
        .order_by(
            RunGroupAttemptSlot.task_id,
            RunGroupAttemptSlot.target_ordinal,
            RunGroupAttemptSlot.sample_ordinal,
        )
    )


async def _regrade_source_slot_counts(
    session: AsyncSession,
    group: RunGroup,
    *,
    job_ids: frozenset[UUID] | None,
    reason_codes: tuple[SystemErrorKind, ...] | None,
) -> dict[UUID, int]:
    """Each regrade source's current slot count, in the replacement loop's order."""
    rows = tuple(
        AutomaticRetryCandidate(*row)
        for row in (
            await session.execute(
                _current_slot_candidates(
                    group.group_id, _operator_regrade_candidates(group), job_ids
                )
            )
        ).tuples()
    )
    selected = set(reason_codes) if reason_codes is not None else None
    rows_by_source: dict[UUID, list[AutomaticRetryCandidate]] = {}
    for row in rows:
        try:
            classification = _operator_retry_classification(row.source)
        except RunGroupRefused:
            continue
        if selected is not None and classification.reason not in selected:
            continue
        rows_by_source.setdefault(row.source.job_id, []).append(row)
    return {job_id: len(source_rows) for job_id, source_rows in rows_by_source.items()}


def _regrade_source_ids_within_budget(
    slot_counts: Mapping[UUID, int], max_replacements: int, refused: AbstractSet[UUID]
) -> list[UUID]:
    """Regrade sources the slot budget keeps, in the replacement loop's order. One that
    no longer fits is skipped, and a *refused* one is kept without spending a slot."""
    # Review findings shown invalid: this is the caller's existing max_replacements
    # slot budget, already bounded 1..256, not a new cap. A refused source spends no
    # slot, so a press can read past it; the walk's note in `_operator_source_snapshots`
    # gives that read's bound: each source at most once per press.
    remaining = max_replacements
    kept: list[UUID] = []
    for source_job_id, slots in slot_counts.items():
        if slots > remaining:
            continue
        kept.append(source_job_id)
        if source_job_id not in refused:
            remaining -= slots
    return kept


async def _prefetch_source_provenance(
    session: AsyncSession,
    job_ids: Sequence[UUID],
    storage: ObjectStorage | None,
    *,
    package_digests: PackageDigests | None = None,
    reason_codes: tuple[SystemErrorKind, ...] | None = None,
) -> dict[UUID, _SourceProvenanceSnapshot]:
    """Verify candidate no-Trial Batch sources before retry locks are acquired; the
    session is closed before any tree read, so the caller must not have written yet."""
    if storage is None or not job_ids:
        return {}
    loaded = {
        source.job_id: source
        for source in await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.job_id == sa.any_(uuid_array(job_ids))
            )
        )
    }
    states: dict[UUID, _SourceProvenanceState] = {}
    for source in (loaded[job_id] for job_id in job_ids if job_id in loaded):
        if (
            (
                reason_codes is not None
                and _operator_retry_classification(source).reason not in reason_codes
            )
            or not _batch_grader_source(source)
            or await session.scalar(
                sa.select(sa.exists().where(Trial.job_id == source.job_id))
            )
        ):
            continue
        states[source.job_id] = await _source_provenance_state(session, source)
    if states:
        # Ends the read-only transaction and frees its connection for the tree reads.
        # Every caller prefetches before its first write, so the close loses no work.
        await session.close()
    snapshots: dict[UUID, _SourceProvenanceSnapshot] = {}
    if package_digests is None:
        package_digests = {}
    for job_id, state in states.items():
        try:
            outcome = await retained_agent_provenance(
                job_id,
                state.retained_output_ref,
                state.handle,
                state.task_digest,
                storage,
                package_copy=state.package_copy,
                package_digests=package_digests,
            )
            snapshots[job_id] = _SourceProvenanceSnapshot(state, outcome)
        except TaskStorageUnreachable as exc:
            snapshots[job_id] = _SourceProvenanceSnapshot(state, None, exc)
    return snapshots


async def _checked_source_provenance(
    session: AsyncSession,
    source: JobSubmission,
    storage: ObjectStorage | None,
    snapshots: Mapping[UUID, _SourceProvenanceSnapshot],
) -> dict[str, Any] | None:
    """Use a pre-read Batch outcome only while its source identity is unchanged."""
    if (
        storage is not None
        and source.environment == "gcpbatch"
        and source.source_agent_job_id is None
        and source.retry_of_trial_id is None
        and not await session.scalar(
            sa.select(sa.exists().where(Trial.job_id == source.job_id))
        )
    ):
        snapshot = snapshots.get(source.job_id)
        current = await _source_provenance_state(session, source)
        if snapshot is None:
            raise RunGroupRefused(SOURCE_AGENT_OUTCOME_UNAVAILABLE)
        if snapshot.state.compared() != current.compared():
            raise SourceChangedDuringRead(SOURCE_AGENT_OUTCOME_UNAVAILABLE)
        if snapshot.error is not None:
            raise snapshot.error
        return snapshot.outcome
    return await source_agent_provenance(session, source, None)


def _is_grading_replacement(config: dict[str, Any]) -> bool:
    """A config `_build_frozen_grading_replacement` produced: no agents, one
    retained-output regrade source (PR 244 review, consecutive grader failures)."""
    if config.get("agents"):
        return False
    sources = config.get("source_jobs")
    return (
        isinstance(sources, list)
        and len(sources) == 1
        and isinstance(sources[0], dict)
        and sources[0].get("action") == "regrade"
        and sources[0].get("type") == "cas"
    )


def _estimated_slot_spend(source: JobSubmission) -> Decimal:
    """The source's estimate for one slot, the one a replacement stores."""
    if source.estimated_usd is not None:
        total_estimate = Decimal(str(source.estimated_usd))
    elif source.model_route is not None:
        total_estimate = source.model_route.total_estimated_usd
    else:
        return Decimal(0)
    return _per_slot(source, total_estimate)


def _per_slot(source: JobSubmission, total_estimate: Decimal) -> Decimal:
    """One slot's part of *total_estimate*, which the source budgeted for all slots."""
    if _is_grading_replacement(source.harbor_job_config):
        return total_estimate  # one slot: the estimate is already per slot
    targets = source.harbor_job_config.get("agents")
    attempts = source.harbor_job_config.get("n_attempts")
    if (
        not isinstance(targets, list)
        or not targets
        or type(attempts) is not int
        or attempts < 1
    ):
        raise RunGroupRefused("retry source has no frozen spend denominator")
    return total_estimate / Decimal(len(targets) * attempts)


def _slot_spend_or_zero(source: JobSubmission) -> Decimal:
    """A slot's estimate as a replacement will store it (`estimated_usd` is a float),
    so the sum is what `_retained_group_spend` later adds up, never a hair below it."""
    try:
        return Decimal(str(float(_estimated_slot_spend(source))))
    except RunGroupRefused:
        return Decimal(0)  # no frozen denominator: the retry itself refuses this slot


async def _retained_group_spend(
    session: AsyncSession, group_id: UUID, *, initial_only: bool = False
) -> Decimal:
    """Retained spend: actuals, but at least its estimate for a retry whose cost is
    partial or missing; `initial_only`: the launch's own, the ceiling's base (194)."""
    lineage_jobs = (
        sa.select(
            RunGroupAttemptExecution.job_id,
            RunGroupAttemptExecution.attempt_number,
        )
        .where(RunGroupAttemptExecution.group_id == group_id)
        .distinct()
        .subquery()
    )
    retained = tuple(
        (
            await session.execute(
                sa.select(
                    Job.cost_usd,
                    Job.judge_cost_usd,
                    JobSubmission.estimated_usd,
                    JobSubmission.judge_estimated_usd,
                    lineage_jobs.c.attempt_number,
                    JobEnv.value.label("judge_selector"),
                    # Review finding shown invalid: a regrade's judge runs on its
                    # route's only key, whose metered spend is the job's cost_usd, so
                    # it needs no share floor; that floor is for a judge-only key
                    # read apart from the agent's.
                    JobGatewayRoute.judge_token_id.is_not(None).label("judge_key"),
                    Job.cost_measurement_source,
                    Job.harbor_payload[PARTIAL_TRIAL_COST_KEY]
                    .as_boolean()
                    .label("partial_trial_cost"),
                )
                .select_from(JobSubmission)
                .join(lineage_jobs, lineage_jobs.c.job_id == JobSubmission.job_id)
                .outerjoin(Job, Job.job_id == JobSubmission.job_id)
                .outerjoin(
                    JobEnv,
                    (JobEnv.job_id == JobSubmission.job_id)
                    & (JobEnv.name == JUDGE_SELECTOR),
                )
                .outerjoin(
                    JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id
                )
            )
        ).tuples()
    )
    # Review finding shown invalid: a launch job with judge but no agent spend drops out
    # of this sum and its `initial_only` baseline alike, so the extra ceiling still
    # holds; an unmeasured retry counts its estimate plus judge spend past its share.
    spent = Decimal(0)
    for (
        actual,
        judge,
        estimate,
        share,
        attempt_number,
        selector,
        judge_key,
        cost_source,
        partial,
    ) in retained:
        if initial_only and attempt_number > 0:
            continue
        counted = Decimal(0)
        if actual is not None:
            counted = Decimal(str(actual)) + _paid_judge_spend(
                judge, share, selector, judge_key, cost_source
            )
        if (actual is None or partial) and estimate is not None and attempt_number > 0:
            held = _judge_above_share(judge, share, estimate, selector, judge_key)
            counted = max(counted, Decimal(str(estimate)) + held)
        spent += counted
    return spent


def _paid_judge_spend(
    judge: float | None,
    share: float | None,
    selector: str | None,
    judge_key: bool,
    cost_source: CostMeasurementSource | None,
) -> Decimal:
    """A measured paid judge's spend, no less than its share on its own key or beside a
    harness cost; a gateway-metered cost already holds a shared key's calls."""
    if not _billed_gateway_judge(selector):
        return Decimal(0)
    harness_cost = cost_source not in (
        None,
        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
    )
    floor = share if judge_key or harness_cost else None
    return Decimal(str(max(judge or 0.0, floor or 0.0)))


def _judge_above_share(
    judge: float | None,
    share: float | None,
    estimate: float,
    selector: str | None,
    judge_key: bool,
) -> Decimal:
    """What an unmeasured job's paid judge read past the share its estimate holds, or
    past the whole estimate when a row from before the share column stores none."""
    if judge is None or not judge_key:
        return Decimal(0)
    if not _billed_gateway_judge(selector):
        return Decimal(0)
    # Review finding shown invalid: an unmeasured retry counts its whole estimate, which
    # covers a judge reading below it; adding that reading would count an unknown
    # in-budget share twice, so max(estimate, judge) is the bound (STA-180 D2).
    held = estimate if share is None else share
    return max(Decimal(str(judge)) - Decimal(str(held)), Decimal(0))


def _clone_model_route(
    source: JobModelRoute | None,
    target_ordinal: int,
    slot_estimate: Decimal | None,
    agent_credential_id: UUID | None = None,
) -> JobModelRoute | None:
    if source is None:
        return None
    if target_ordinal >= len(source.targets):
        raise RunGroupRefused("retry source has no frozen model target")
    target = source.targets[target_ordinal]
    return JobModelRoute(
        route_id=uuid4(),
        gateway_kind=source.gateway_kind,
        provider=source.provider,
        credential_id=(
            agent_credential_id
            if agent_credential_id is not None
            else source.credential_id
        ),
        credential_source=source.credential_source,
        endpoint=source.endpoint,
        api_key_env=source.api_key_env,
        base_url_env=source.base_url_env,
        catalog_observed_at=source.catalog_observed_at,
        fresh_until=source.fresh_until,
        total_estimated_usd=slot_estimate or Decimal(0),
        targets=[
            JobModelTarget(
                ordinal=0,
                harness_name=target.harness_name,
                provider_model_id=target.provider_model_id,
                harbor_model_name=target.harbor_model_name,
                input_usd_per_token=target.input_usd_per_token,
                output_usd_per_token=target.output_usd_per_token,
                request_usd=target.request_usd,
                image_usd=target.image_usd,
                web_search_usd=target.web_search_usd,
                internal_reasoning_usd=target.internal_reasoning_usd,
                input_cache_read_usd_per_token=target.input_cache_read_usd_per_token,
                input_cache_write_usd_per_token=target.input_cache_write_usd_per_token,
                price_observed_at=target.price_observed_at,
            )
        ],
    )


def _clone_gateway_route(
    source: JobGatewayRoute | None,
    lifecycle: GatewayRouteLifecycle | None,
    replacement_job_id: UUID,
    *,
    compaction: bool | None = None,
    own_key_prices: Mapping[str, Any] | None = None,
) -> JobGatewayRoute | None:
    """The source's route for a replacement job; `compaction` overrides its column
    when the replacement keeps fewer agents than the source ran."""
    if source is None:
        return None
    if lifecycle is None or lifecycle.gateway_id != source.gateway_id:
        raise RunGroupRefused("retry replacement gateway route is unavailable")
    if source.is_byok and own_key_prices is None:
        name = provider_display_name(source.provider) if source.provider else "BYOK"
        raise RunGroupRefused(
            f"{name} BYOK retries require a fresh model admission; submit a new run"
        )
    prices = (
        own_key_prices
        if source.is_byok and own_key_prices is not None
        else {
            "input_cost_per_token": source.input_cost_per_token,
            "output_cost_per_token": source.output_cost_per_token,
            "catalog_endpoint": source.catalog_endpoint,
            "catalog_observed_at": source.catalog_observed_at,
        }
    )
    return JobGatewayRoute(
        gateway_id=source.gateway_id,
        key_alias=f"ge-job-{replacement_job_id}",
        model=source.model,
        judge_model=source.judge_model,
        model_quantization=source.model_quantization,
        judge_model_quantization=source.judge_model_quantization,
        model_context_length=source.model_context_length,
        judge_model_context_length=source.judge_model_context_length,
        compaction=source.compaction if compaction is None else compaction,
        model_supports_reasoning=source.model_supports_reasoning,
        model_default_reasoning_effort=source.model_default_reasoning_effort,
        model_sampling=source.model_sampling,
        judge_model_sampling=source.judge_model_sampling,
        model_load_settings=source.model_load_settings,
        model_parallel_slots=source.model_parallel_slots,
        protocol=source.protocol,
        token_id=None,
        secret_ref=lifecycle.secret_ref(replacement_job_id),
        judge_secret_ref=judge_key_secret_ref(
            lifecycle, replacement_job_id, source.model, source.judge_model
        ),
        funding_route=source.funding_route,
        credential_id=source.credential_id,
        provider=source.provider,
        upstream_model=source.upstream_model,
        # The same login's entry serves the replacement; no entry is made per job.
        deployment_alias=source.deployment_alias,
        **prices,
    )


def _keep_compaction_of(config: dict[str, Any], agent: object) -> bool:
    """Narrow *config*'s frozen `gateway_compaction` to the one agent a retry keeps,
    dropping the key when that agent has none; True when its setting stays."""
    frozen = config.pop("gateway_compaction", None)
    name = agent.get("name") if isinstance(agent, Mapping) else None
    if not isinstance(frozen, Mapping) or name not in frozen:
        return False
    config["gateway_compaction"] = {name: frozen[name]}
    return True


def _images_or_copy(
    source: JobSubmission, images: Sequence[JobSandboxImage] | None
) -> list[JobSandboxImage]:
    """The recomputed images, else a copy of the source's frozen rows."""
    return (
        list(images)
        if images is not None
        else [
            JobSandboxImage(
                reference=row.reference, registry_reference=row.registry_reference
            )
            for row in source.sandbox_images
        ]
    )


def _build_frozen_replacement(
    source: JobSubmission,
    slot: RunGroupAttemptSlot,
    source_attempt_number: int,
    gateway_route_lifecycle: GatewayRouteLifecycle | None,
    credentials: Sequence[tuple[CredentialRole, UUID]] | None = None,
    publish_hold: Mapping[str, Any] | None = None,
    sandbox_images: Sequence[JobSandboxImage] | None = None,
    organization_id: UUID | None = None,
    own_key_prices: Mapping[str, Any] | None = None,
) -> JobSubmission:
    if source.kind != HARBOR_RUN_KIND:
        raise RunGroupRefused("retry source is not an ordinary Harbor run")
    expected_config = strip_lane_reservation(deepcopy(source.harbor_job_config))
    targets = expected_config.get("agents")
    target_ordinal = slot_agent_index(
        targets if isinstance(targets, list) else [],
        slot.target_ordinal,
        source_attempt_number,
    )
    if not isinstance(targets, list) or target_ordinal >= len(targets):
        raise RunGroupRefused("retry source has no frozen agent target")
    expected_config["agents"] = [targets[target_ordinal]]
    expected_config["n_attempts"] = 1
    compaction = _keep_compaction_of(expected_config, targets[target_ordinal])
    has_estimate = source.estimated_usd is not None or source.model_route is not None
    slot_estimate = _estimated_slot_spend(source) if has_estimate else None
    replacement_job_id = uuid4()
    # No retry_of_job_id and no run_group_jobs row: the replacement's group and source
    # come from run_group_attempt_executions (group_job_membership, _parent_job).
    resolved_credentials = (
        credentials
        if credentials is not None
        else [(row.role, row.credential_id) for row in source.credentials]
    )
    agent_credential_id = next(
        (cid for role, cid in resolved_credentials if role is CredentialRole.AGENT),
        None,
    )
    images = _images_or_copy(source, sandbox_images)
    return JobSubmission(
        job_id=replacement_job_id,
        kind=HARBOR_RUN_KIND,
        submitted_by=source.submitted_by,
        organization_id=organization_id,
        task_id=slot.task_id,
        deployment=source.deployment,
        status=RunStatus.PENDING,
        environment=source.environment,
        sandbox_project_id=source.sandbox_project_id,
        sandbox_region=source.sandbox_region,
        sandbox_machine_type=source.sandbox_machine_type,
        sandbox_provisioning_model=source.sandbox_provisioning_model,
        sandbox_vcpus=source.sandbox_vcpus,
        sandbox_memory_mib=source.sandbox_memory_mib,
        sandbox_disk_gib=source.sandbox_disk_gib,
        sandbox_gpus=JobSandboxGpu.copies(source.sandbox_gpus),
        sandbox_graded_in_place=source.sandbox_graded_in_place,
        harbor_job_config=expected_config,
        estimated_usd=(float(slot_estimate) if slot_estimate is not None else None),
        judge_estimated_usd=(
            float(_per_slot(source, Decimal(str(source.judge_estimated_usd))))
            if source.judge_estimated_usd is not None
            else None
        ),
        max_attempts=source.max_attempts,
        credential_source=source.credential_source,
        env=[JobEnv(name=row.name, value=row.value) for row in source.env],
        credentials=[
            JobCredential(role=role, credential_id=credential_id)
            for role, credential_id in resolved_credentials
        ],
        model_route=_clone_model_route(
            source.model_route, target_ordinal, slot_estimate, agent_credential_id
        ),
        gateway_route=_clone_gateway_route(
            source.gateway_route,
            gateway_route_lifecycle,
            replacement_job_id,
            compaction=compaction,
            own_key_prices=own_key_prices,
        ),
        sandbox_images=images,
        **replacement_hold(images, publish_hold),
    )


def _build_frozen_grading_replacement(
    source: JobSubmission,
    slot: RunGroupAttemptSlot,
    credentials: Sequence[tuple[CredentialRole, UUID]],
    sandbox_images: Sequence[JobSandboxImage] | None = None,
    publish_hold: Mapping[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    organization_id: UUID | None = None,
) -> JobSubmission:
    """Regrade the source's retained agent output; the agent never runs.
    Only correct for a single-slot source -- `_is_grader_regrade` enforces
    that before this is ever called (Macroscope PR 244 review)."""
    if source.kind != HARBOR_RUN_KIND:
        raise RunGroupRefused("retry source is not an ordinary Harbor run")
    if source.retained_output_ref is None:
        raise RunGroupRefused("retry source has no retained output to regrade")
    config = strip_lane_reservation(deepcopy(source.harbor_job_config))
    config.pop(START_SH_KEY, None)
    config.pop("agents", None)
    config.pop("n_attempts", None)
    # Whole tree, no trial name: a slot's source backs one slot (`_is_grader_regrade`),
    # and a trial-level regrade of a packed run is never a slot execution: only this
    # module registers executions, and its regrades take one-slot jobs (2026-10-26).
    config["source_jobs"] = [
        {"action": "regrade", "type": "cas", "path": source.retained_output_ref}
    ]
    judge_credential_id = next(
        (cid for role, cid in credentials if role is CredentialRole.JUDGE), None
    )
    images = _images_or_copy(source, sandbox_images)
    return JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by=source.submitted_by,
        organization_id=organization_id,
        task_id=slot.task_id,
        deployment=source.deployment,
        status=RunStatus.PENDING,
        source_agent_job_id=source.source_agent_job_id or source.job_id,
        source_agent_provenance=provenance,
        environment=source.environment,
        sandbox_project_id=source.sandbox_project_id,
        sandbox_region=source.sandbox_region,
        sandbox_machine_type=source.sandbox_machine_type,
        sandbox_provisioning_model=source.sandbox_provisioning_model,
        sandbox_disk_gib=source.sandbox_disk_gib,
        sandbox_gpus=JobSandboxGpu.copies(source.sandbox_gpus),
        harbor_job_config=config,
        # Carried so a second grader-stage failure still regrades (PR 244).
        retained_output_ref=source.retained_output_ref,
        # The agent never runs; the source's own estimate is a safe (if
        # conservative) ceiling until grading-only cost is split out.
        estimated_usd=source.estimated_usd,
        judge_estimated_usd=source.judge_estimated_usd,
        max_attempts=source.max_attempts,
        credential_source=source.credential_source,
        env=[JobEnv(name=row.name, value=row.value) for row in source.env],
        credentials=(
            [
                JobCredential(
                    role=CredentialRole.JUDGE, credential_id=judge_credential_id
                )
            ]
            if judge_credential_id is not None
            else []
        ),
        sandbox_images=images,
        **replacement_hold(images, publish_hold),
    )


def _build_version_regrade_retry(
    source: JobSubmission,
    credentials: Sequence[tuple[CredentialRole, UUID]],
    sandbox_images: Sequence[JobSandboxImage] | None = None,
    publish_hold: Mapping[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    organization_id: UUID | None = None,
) -> JobSubmission:
    """*source*, a regrade of another version than its slot's, again: the same version,
    trial, evidence and admitted machine, on any lane; the agent never runs."""
    judge_credential_id = next(
        (cid for role, cid in credentials if role is CredentialRole.JUDGE), None
    )
    images = _images_or_copy(source, sandbox_images)
    return JobSubmission(
        job_id=uuid4(),
        kind=source.kind,
        submitted_by=source.submitted_by,
        organization_id=organization_id,
        task_id=source.task_id,
        deployment=source.deployment,
        status=RunStatus.PENDING,
        retry_of_trial_id=source.retry_of_trial_id,
        grading_purpose=source.grading_purpose,
        source_agent_job_id=source.source_agent_job_id,
        source_agent_provenance=provenance,
        source_evidence_digest=source.source_evidence_digest,
        environment=source.environment,
        sandbox_project_id=source.sandbox_project_id,
        sandbox_region=source.sandbox_region,
        sandbox_machine_type=source.sandbox_machine_type,
        sandbox_provisioning_model=source.sandbox_provisioning_model,
        sandbox_disk_gib=source.sandbox_disk_gib,
        sandbox_gpus=JobSandboxGpu.copies(source.sandbox_gpus),
        harbor_job_config=strip_lane_reservation(deepcopy(source.harbor_job_config)),
        retained_output_ref=source.retained_output_ref,
        estimated_usd=source.estimated_usd,
        judge_estimated_usd=source.judge_estimated_usd,
        max_attempts=source.max_attempts,
        credential_source=source.credential_source,
        env=[JobEnv(name=row.name, value=row.value) for row in source.env],
        credentials=(
            [
                JobCredential(
                    role=CredentialRole.JUDGE, credential_id=judge_credential_id
                )
            ]
            if judge_credential_id is not None
            else []
        ),
        sandbox_images=images,
        **replacement_hold(images, publish_hold),
    )


_REPLACEMENT_SOURCE_LOADS = (
    selectinload(JobSubmission.env),
    selectinload(JobSubmission.credentials),
    selectinload(JobSubmission.sandbox_images),
    selectinload(JobSubmission.model_route).selectinload(JobModelRoute.targets),
    selectinload(JobSubmission.gateway_route),
)


async def _require_team(
    session: AsyncSession,
    slot: RunGroupAttemptSlot,
    source: JobSubmission,
    judge_credential_id: UUID | None,
    catalogs: ModelCatalogService | None,
) -> None:
    """Refuse a team's retry unless every seat and the judge still run as launched. The
    target row outlives a deleted key, so a missing one is refused, never dropped."""
    seats = await session.scalars(
        sa.select(RunGroupTeamTargetSeat)
        .where(
            RunGroupTeamTargetSeat.group_id == slot.group_id,
            RunGroupTeamTargetSeat.target_ordinal == slot.target_ordinal,
            RunGroupTeamTargetSeat.credential_id.is_not(None),
        )
        .order_by(RunGroupTeamTargetSeat.seat_name)
    )
    keys = {seat.seat_name: seat.credential_id for seat in seats if seat.credential_id}
    await require_seat_keys(
        session,
        keys,
        user_id=source.submitted_by or "",
        refusal=RunGroupCredentialRefused,
    )
    await require_seat_bindings(
        session,
        source.job_id,
        keys,
        user_id=source.submitted_by or "",
        catalogs=catalogs,
        refusal=RunGroupCredentialRefused,
    )
    judge = (
        await session.get(UserCredential, judge_credential_id)
        if judge_credential_id is not None
        else None
    )
    try:
        await require_team_judge(
            session, catalogs, {row.name: row.value for row in source.env}, judge
        )
    except JobSubmissionRefused as exc:
        raise RunGroupCredentialRefused(str(exc)) from exc


async def _agent_run_source(
    session: AsyncSession, slot: RunGroupAttemptSlot, grading: JobSubmission
) -> tuple[JobSubmission, int]:
    """The run in this slot whose agent output *grading* regraded, and its attempt
    number. An operator's rerun of a grading-only job clones this run's config."""
    row = (
        await session.execute(
            sa.select(JobSubmission, RunGroupAttemptExecution.attempt_number)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .where(
                RunGroupAttemptExecution.slot_id == slot.slot_id,
                JobSubmission.job_id == grading.source_agent_job_id,
                JobSubmission.purged_at.is_(None),
            )
            .options(*_REPLACEMENT_SOURCE_LOADS)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise RunGroupRefused("the run that executed the agent is no longer retained")
    return row[0], row[1]


async def _regrade_trial_id(
    session: AsyncSession, source: JobSubmission
) -> UUID | None:
    """The trial an operator's Regrade grades again: the failed run's own, else the
    one a failed regrade job was grading; None when the run kept no trial."""
    own = await session.scalar(
        sa.select(Trial.trial_id)
        .where(Trial.job_id == source.job_id)
        .order_by(Trial.trial_id)
        .limit(1)
    )
    return own or source.retry_of_trial_id


@dataclass(frozen=True, slots=True)
class _SourceEvidence:
    """One side's trial payloads and the answered calls its validated count proves."""

    payloads: list[Mapping[str, Any]]
    requests: int | None

    @classmethod
    def read(
        cls, payloads: list[Mapping[str, Any]], trial_count: int | None
    ) -> _SourceEvidence:
        """Pair *payloads* with the requests of their one-trial count, if any."""
        requests = (
            source_agent_requests(payloads[0], trial_count)
            if len(payloads) == 1
            else None
        )
        return cls(payloads, requests)


def _source_only_refusal(
    provenance: Mapping[str, Any] | None,
    recorded: AttemptFailure | None,
    own: _SourceEvidence,
    retained: _SourceEvidence,
) -> str | None:
    """A source-only regrade's refusal from its provenance, its source's recorded
    failure, its own trials and its source agent's; preview and press share it."""
    if has_provenance_decision(provenance):
        if failure := provenance_failure(provenance) or recorded:
            return source_agent_failure_refusal(failure)
        if own.payloads and (
            len(own.payloads) != 1 or not agent_outputs_recorded(own.payloads[0])
        ):
            return SOURCE_AGENT_OUTCOME_UNAVAILABLE
        return None
    if own.payloads and (
        refusal := source_agent_trial_refusal(own.payloads, own.requests)
    ):
        return refusal
    return source_agent_trial_refusal(retained.payloads, retained.requests)


async def _source_only_regrade_refusal(
    session: AsyncSession, source: JobSubmission, *, automatic: bool
) -> str | None:
    """Check retained trials, allowing a pre-start automatic retry without one."""
    assert source.source_agent_job_id is not None
    rows = await source_agent_trial_payloads(
        session, {source.source_agent_job_id, source.job_id}
    )
    own = rows.get(source.job_id, [])
    retained = rows.get(source.source_agent_job_id, [])
    provenance = source.source_agent_provenance
    decided = has_provenance_decision(provenance)
    identity = (
        proven_source_identity(source.source_agent_job_id, provenance)
        if decided and provenance_failure(provenance) is None
        else None
    )
    recorded = (
        (await recorded_source_failures(session, [identity])).get(identity)
        if identity is not None
        else None
    )
    counts = await source_job_trial_counts(
        session, [source.job_id, source.source_agent_job_id]
    )
    refusal = _source_only_refusal(
        provenance,
        recorded,
        _SourceEvidence.read(own, counts.get(source.job_id)),
        _SourceEvidence.read(retained, counts.get(source.source_agent_job_id)),
    )
    if refusal and automatic and not decided and not retained and not own:
        original = await session.scalar(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == source.source_agent_job_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        row = (
            retry_policy_row(original.failure_reason, original.failure_stage)
            if original is not None and original.failure_stage == "grader"
            else None
        )
        ref = original.retained_output_ref if original is not None else None
        digest, _, owner = (ref or "").rpartition(":")
        if (
            original is not None
            and original.purged_at is None
            and (
                original.status is RunStatus.FAILED
                or original.terminal_status is RunStatus.FAILED
            )
            and digest.startswith("cas:")
            and len(digest) > len("cas:")
            and owner == str(original.job_id)
            and ref == source.retained_output_ref
            and row is not None
            and row.pre_start
        ):
            return None
    return refusal


async def owner_principal(session: AsyncSession, user_id: str) -> Principal:
    """The run's owner with their own role, so the task page's visibility rule is
    theirs and not that of an admin who pressed the button."""
    role = await session.scalar(sa.select(User.role).where(User.user_id == user_id))
    return Principal(user_id=user_id, role=role or Role.CONTRIBUTOR)


async def _trial_regrade_job(
    session: AsyncSession,
    trial_id: UUID,
    owner: Principal,
    regrade: GradingRegrade,
    group: RunGroup,
    *,
    gateway_route_lifecycle: GatewayRouteLifecycle | None,
    organization_cache: OrganizationCache | None = None,
) -> JobSubmission:
    """Queue the task page's regrade of one trial of *group* for the run's *owner*,
    under every refusal it applies, and word a refusal as a run-group one."""
    try:
        # Locked first, as the task page's regrade locks it, so the check cannot race.
        trial = await session.scalar(
            sa.select(Trial)
            .where(Trial.trial_id == trial_id)
            .with_for_update(key_share=True)
        )
        root = (
            await regrade_root_trial(session, trial, check_source=True)
            if trial is not None
            else None
        )
        if root is not None and root is not trial:
            await session.execute(
                sa.select(Trial.trial_id)
                .where(Trial.trial_id == root.trial_id)
                .with_for_update(key_share=True)
            )
        # Active first, as the task page reads it (`retry_grading_job`).
        replacement = (
            await session.scalar(replacement_gradings(root.trial_id).limit(1))
            if root is not None
            else None
        )
        if replacement is not None and grading_replacement_is_active(replacement):
            # The task page hands that job back; a slot takes only a job made for it.
            raise RunGroupRefused(_REGRADE_ALREADY_ACTIVE)
        # Review note: the task-wide active-job gate inside does not block a second
        # slot of the same task. `active_task_job` ignores a job that backs a run-group
        # execution, and each regrade is registered on its slot before the next call
        # (test_one_press_regrades_two_slots_of_the_same_task).

        # Review (admission per slot under the group's locks) stands: a press admits
        # once per slot it replaces, at most its replacement limit; an outage refuses
        # the whole press (503, rolled back) as it does a launch, and batching waits on
        # a measured slow press (Evidence rule 4).
        own = root.task_id if root is not None else None
        # Review finding (the member read repeats per slot) stands: one read took 24 ms
        # at the largest benchmark (330 members, 2026-11-13), a press makes at most its
        # replacement limit of them, and batching waits on a measured slow press
        # (Evidence rule 4).

        # Named, so an owner's newer version outside the group's benchmark never grades
        # a slot its readers read; a version the owner cannot see is refused as no task.
        chosen = (
            (await _regrade_versions(session, group, owner, [own])).get(own)
            if own is not None
            else None
        )
        return await retry_grading_job(
            session,
            trial_id,
            meter=regrade.meter,
            principal=owner,
            storage=regrade.storage,
            task_id=chosen.task_id if chosen is not None else own,
            admit_version=regrade.admit_version,
            pending_publishes=regrade.pending_publishes,
            gateway_route_lifecycle=gateway_route_lifecycle,
            estimated_tokens_per_trial=regrade.estimated_tokens_per_trial,
            blended_usd_per_million_tokens=regrade.blended_usd_per_million_tokens,
            may_spend_owner_keys=regrade.may_spend_owner_keys,
            lane_refusal=regrade.lane_refusal,
            # `retry_grading_job` uses this root instead of walking again before its
            # locks, and still runs the source check under them.
            walked_root=root,
            organization_cache=organization_cache,
            # The operator's press reads the balance once for all it queued.
            balance_checked=True,
        )
    except (
        JobSubmissionRefused,
        RegradeEligibilityUnavailable,
        CredentialNotFound,
        CredentialForbidden,
    ) as exc:
        raise RunGroupRefused(str(exc)) from exc


def _execution_read(
    row: RunGroupAttemptExecution, current: RunGroupAttemptCurrentExecution
) -> AttemptExecutionRead:
    return AttemptExecutionRead(
        row.attempt_number,
        row.job_id,
        row.predecessor_job_id,
        row.reason_code,
        row.next_attempt_at,
        row.automatic_retry_decision,
        row.automatic_retry_error,
        row.automatic_retry_evaluated_at,
        row.attempt_number == current.attempt_number and row.job_id == current.job_id,
    )


async def create_run_group_attempt_replacement(
    session: AsyncSession,
    slot_id: UUID,
    principal: Principal,
    *,
    idempotency_key: str,
    policy: AttemptRetryPolicy,
    now: datetime,
    jitter: timedelta = timedelta(0),
    provider_retry_after: timedelta | None = None,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    storage: ObjectStorage | None = None,
    source_snapshots: Mapping[UUID, _SourceProvenanceSnapshot] | None = None,
    organization_cache: OrganizationCache | None = None,
    catalogs: ModelCatalogService | None = None,
    model_admission: ModelAdmission | None = None,
) -> AttemptReplacementResult:
    """Create a retry, using storage to verify a retained Batch source when needed."""
    if source_snapshots is None:
        replay = await session.scalar(
            sa.select(
                sa.exists().where(
                    RunGroupAttemptRetryRequest.submitted_by == principal.user_id,
                    RunGroupAttemptRetryRequest.idempotency_key == idempotency_key,
                )
            )
        )
        slot = await session.get(RunGroupAttemptSlot, slot_id) if not replay else None
        group = await session.get(RunGroup, slot.group_id) if slot is not None else None
        source_id = (
            await session.scalar(
                sa.select(RunGroupAttemptCurrentExecution.job_id).where(
                    RunGroupAttemptCurrentExecution.slot_id == slot_id
                )
            )
            if group is not None and can_read_run_group(group, principal)
            else None
        )
        source_snapshots = await _prefetch_source_provenance(
            session, [source_id] if source_id is not None else [], storage
        )
    return await _create_run_group_attempt_replacement(
        session,
        slot_id,
        principal,
        idempotency_key=idempotency_key,
        policy=policy,
        now=now,
        jitter=jitter,
        provider_retry_after=provider_retry_after,
        gateway_route_lifecycle=gateway_route_lifecycle,
        storage=storage,
        source_snapshots=source_snapshots,
        operator_request_id=None,
        organization_cache=organization_cache,
        catalogs=catalogs,
        model_admission=model_admission,
    )


async def _create_run_group_attempt_replacement(
    session: AsyncSession,
    slot_id: UUID,
    principal: Principal,
    *,
    idempotency_key: str,
    policy: AttemptRetryPolicy,
    now: datetime,
    jitter: timedelta = timedelta(0),
    provider_retry_after: timedelta | None = None,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    operator_request_id: UUID | None,
    acquire_idempotency_lock: bool = True,
    regrade: GradingRegrade | None = None,
    replaces_trial_id: UUID | None = None,
    storage: ObjectStorage | None = None,
    source_snapshots: Mapping[UUID, _SourceProvenanceSnapshot] | None = None,
    organization_cache: OrganizationCache | None = None,
    catalogs: ModelCatalogService | None = None,
    model_admission: ModelAdmission | None = None,
) -> AttemptReplacementResult:
    """Create the replacement job for a failed attempt slot under the retry policy, or
    for *replaces_trial_id*, a void or failed trial of a succeeded job."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise RunGroupRefused("retry idempotency key must not be blank")
    if not isinstance(policy, AttemptRetryPolicy):
        raise RunGroupRefused("retry policy is required")
    max_retries = policy.max_retries
    spend_ceiling_usd = policy.spend_ceiling_usd
    if type(max_retries) is not int or max_retries < 0:
        raise RunGroupRefused("max retries must be a non-negative integer")
    if spend_ceiling_usd is None:
        if operator_request_id is None:
            raise RunGroupRefused("an automatic retry requires a spend ceiling")
    elif (
        not isinstance(spend_ceiling_usd, Decimal)
        or not spend_ceiling_usd.is_finite()
        or spend_ceiling_usd < 0
    ):
        raise RunGroupRefused("spend ceiling must be a finite non-negative Decimal")
    scope = json.dumps(
        ["run-group-attempt-retry", principal.user_id, idempotency_key],
        separators=(",", ":"),
    )
    if acquire_idempotency_lock:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": scope},
        )
    slot = await session.get(RunGroupAttemptSlot, slot_id)
    if slot is None:
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    group = await _locked_run_group(session, slot.group_id)
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run-group attempt slot {slot_id}")
    if operator_request_id is None and (
        group.retry_max_retries != max_retries
        or group.retry_spend_ceiling_usd != spend_ceiling_usd
    ):
        raise RunGroupRefused("retry policy differs from submitted group authority")
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution)
        .where(RunGroupAttemptCurrentExecution.slot_id == slot_id)
        .with_for_update()
    )
    if current is None:
        raise RunGroupRefused("logical attempt slot has no current execution")
    existing = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest).where(
            RunGroupAttemptRetryRequest.submitted_by == principal.user_id,
            RunGroupAttemptRetryRequest.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        classification = classify_retry_outcome(SystemError(existing.reason_code))
        digest = _retry_request_digest(
            slot_id=slot_id,
            classification=classification,
            max_retries=max_retries,
            spend_ceiling_usd=spend_ceiling_usd,
        )
        if existing.slot_id != slot_id or existing.request_digest != digest:
            raise RunGroupRefused("idempotency key belongs to another retry intent")
        execution = await session.get(
            RunGroupAttemptExecution,
            (existing.slot_id, existing.replacement_attempt_number),
        )
        if execution is None:
            raise RunGroupRefused("retry request replacement lineage is incomplete")
        return AttemptReplacementResult(_execution_read(execution, current), True)
    if group.cancel_requested_at is not None:
        raise RunGroupRefused("the run group was cancelled")
    source = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == current.job_id)
        .options(*_REPLACEMENT_SOURCE_LOADS)
        .with_for_update(key_share=True, of=JobSubmission)
        .execution_options(populate_existing=True)
    )
    void_rerun = (
        source is not None
        and source.status is RunStatus.SUCCEEDED
        and operator_request_id is not None
        and replaces_trial_id is not None
        and regrade is None
    )
    # Only the group retry that reopens a cancelled group reaches a cancelled source.
    cancelled_rerun = (
        source is not None
        and source.status is RunStatus.CANCELLED
        and operator_request_id is not None
        and regrade is None
    )
    if source is None or not _replaceable_execution(
        source.purged_at,
        source.status,
        source.terminal_status,
        rerun=void_rerun or cancelled_rerun,
    ):
        raise RunGroupRefused(_UNREPLACEABLE_EXECUTION)
    # A replacement copies its source's lane; one on a lane that left never starts.
    if retired := retired_lane_refusal(source.environment):
        raise RunGroupRefused(retired)
    classification = (
        _retained_retry_classification(source)
        if operator_request_id is None
        else _operator_retry_classification(source)
    )
    # The failed attempt's payer and organization, read before `source` may become the
    # run it clones.
    payer = payer_decision_for(AttemptOutcome.FAILED, source.failure_reason).payer
    admitted_organization = source.organization_id
    source_attempt_number = current.attempt_number
    cas_regrade = _is_grading_replacement(source.harbor_job_config)
    # A Docker regrade keeps its agents and names a trial, so no rerun may clone it.
    local_regrade = source.retry_of_trial_id is not None and not cas_regrade
    # The scheduler retries a regrade of a newer version than the slot's as that same
    # regrade, since the slot's version and agent run would grade the old one (review).
    version_regrade = (
        regrade is None
        and operator_request_id is None
        and source.retry_of_trial_id is not None
        and source.task_id != slot.task_id
    )
    if (
        regrade is None
        and not version_regrade
        and (local_regrade or (operator_request_id is not None and cas_regrade))
    ):
        # An operator's retry reruns the agent; a grading-only job has none to clone.
        source, source_attempt_number = await _agent_run_source(session, slot, source)
    # 194: the frozen automatic ceiling is extra spend on top of the first launch;
    # an operator retry has none, only the account ceiling.
    absolute_ceiling_usd = spend_ceiling_usd
    if absolute_ceiling_usd is not None:
        absolute_ceiling_usd += await _retained_group_spend(
            session, slot.group_id, initial_only=True
        )
    schedule = decide_retry_schedule(
        classification,
        retry_attempt_count=current.attempt_number,
        max_retries=max_retries,
        cumulative_spend_usd=await _retained_group_spend(session, slot.group_id),
        estimated_next_spend_usd=_estimated_slot_spend(source),
        spend_ceiling_usd=absolute_ceiling_usd,
        base_delay=_RETRY_BASE_DELAY,
        max_delay=_RETRY_MAX_DELAY,
        jitter=jitter,
        now=now,
        provider_retry_after=provider_retry_after,
    )
    if schedule.reason is not RetryScheduleReason.SCHEDULED:
        if schedule.reason is RetryScheduleReason.RETRY_COUNT_EXHAUSTED:
            raise RunGroupRetryExhausted(schedule.reason)
        if schedule.reason is RetryScheduleReason.SPEND_CEILING_EXCEEDED:
            raise RunGroupRetryExhausted(schedule.reason)
        if schedule.reason is RetryScheduleReason.SCHEDULE_WINDOW_EXCEEDED:
            raise RunGroupRetryExhausted(schedule.reason)
        raise RunGroupRefused(f"logical attempt retry refused: {schedule.reason.value}")
    assert schedule.next_attempt_at is not None
    digest = _retry_request_digest(
        slot_id=slot_id,
        classification=classification,
        max_retries=max_retries,
        spend_ceiling_usd=spend_ceiling_usd,
    )
    reserved = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest).where(
            RunGroupAttemptRetryRequest.slot_id == slot_id,
            RunGroupAttemptRetryRequest.source_attempt_number == current.attempt_number,
        )
    )
    if reserved is not None:
        raise RunGroupRefused("current logical attempt already has a retry request")
    # The automatic scheduler regrades a grader-stage failure and an operator's Retry
    # reruns it; an operator's Regrade grades the run's trial, or its retained output.
    grader_regrade = version_regrade or (
        _is_grader_regrade(source)
        and (operator_request_id is None or regrade is not None)
    )
    if grader_regrade and regrade is None and source.retry_of_trial_id is not None:
        root_trial = await session.get(Trial, source.retry_of_trial_id)
        if root_trial is None:
            raise RunGroupRefused("retained source agent outcome is unavailable")
        try:
            await regrade_root_trial(session, root_trial, check_source=True)
        except JobSubmissionRefused as exc:
            raise RunGroupRefused(str(exc)) from exc
    if (
        (regrade is not None or grader_regrade)
        and source.retry_of_trial_id is None
        and source.source_agent_job_id is not None
        and (
            refusal := await _source_only_regrade_refusal(
                session, source, automatic=operator_request_id is None
            )
        )
    ):
        raise RunGroupRefused(refusal)
    regrade_trial_id = (
        await _regrade_trial_id(session, source) if regrade is not None else None
    )
    if (
        regrade is None
        and not grader_regrade
        and not await session.scalar(
            sa.select(_runnable_retry_task(principal, slot.task_id, group.campaign_id))
        )
    ):
        raise RunGroupRefused("current task access does not allow a new agent attempt")
    if regrade is not None and regrade_trial_id is None and not grader_regrade:
        raise RunGroupRefused("the run holds no agent output to grade again")
    package_retry = (
        regrade is None
        and not grader_regrade
        and START_SH_KEY in source.harbor_job_config
    )
    if package_retry:
        task = (
            await session.get(Task, source.task_id)
            if source.task_id is not None
            else None
        )
        if refusal := await start_sh_retry_refusal(session, source, task, principal):
            raise RunGroupRefused(refusal)
    copies_team = False
    if regrade is not None and regrade_trial_id is not None:
        replacement = await _trial_regrade_job(
            session,
            regrade_trial_id,
            # A retry runs for the run's owner, whoever was allowed to press it.
            await owner_principal(session, source.submitted_by or principal.user_id),
            regrade,
            group,
            gateway_route_lifecycle=gateway_route_lifecycle,
            organization_cache=organization_cache,
        )
    else:
        if source.gateway_route is not None:
            if grader_regrade:
                # 182: a self-hosted alias couples agent and judge model in one
                # row; regrading a foreign digest through it is not yet built.
                raise RunGroupRefused(
                    "grader regrade does not yet support a self-hosted gateway route"
                )
            # A frozen self-hosted alias is cloned only while it may still run.
            reason = await self_hosted_route_refusal(
                session,
                user_id=source.submitted_by or "",
                model=source.gateway_route.entry_model,
                judge_model=source.gateway_route.judge_model,
                model_quantization=source.gateway_route.model_quantization,
                judge_model_quantization=(
                    source.gateway_route.judge_model_quantization
                ),
                model_sampling=source.gateway_route.model_sampling,
                judge_model_sampling=source.gateway_route.judge_model_sampling,
                model_context_length=source.gateway_route.model_context_length,
                judge_model_context_length=source.gateway_route.judge_model_context_length,
                model_load_settings=source.gateway_route.model_load_settings,
                protocol=source.gateway_route.protocol,
                require_snapshot_match=True,
                hold_sampling=True,
            )
            if reason is not None:
                raise RunGroupRefused(reason)
        source_bindings = [(row.role, row.credential_id) for row in source.credentials]
        if grader_regrade:
            # 182: the agent never runs, so an unusable agent credential
            # must not block a regrade that only needs the judge (PR 244).
            source_bindings = [
                (role, credential_id)
                for role, credential_id in source_bindings
                if role is CredentialRole.JUDGE
            ]
        try:
            credentials = await reresolve_for_retry(
                session,
                user_id=source.submitted_by or "",
                bindings=source_bindings,
            )
        except (CredentialNotFound, CredentialForbidden) as exc:
            raise RunGroupCredentialRefused(
                "the original credential is unavailable to the run owner; "
                "explicitly select an owned credential for a new run"
            ) from exc
        except CredentialUnusable as exc:
            raise RunGroupCredentialRefused(str(exc)) from exc
        judge_cred_id = next(
            (cid for role, cid in credentials if role is CredentialRole.JUDGE), None
        )
        if judge_cred_id is not None:
            judge_cred = await session.get(UserCredential, judge_cred_id)
            source_judge_selector = next(
                (row.value for row in source.env if row.name == "REWARDKIT_JUDGE"), None
            )
            if judge_cred is not None and is_raw_judge_credential(
                judge_cred, source_judge_selector
            ):
                target_task_id = (
                    source.task_id
                    if grader_regrade and source.retry_of_trial_id is not None
                    else slot.task_id
                )
                admitted = await raw_judge_credential_admitted_for_job(
                    session,
                    submitted_by=source.submitted_by,
                    kind=source.kind,
                    job_id=source.job_id,
                    task_id=target_task_id,
                )
                if refusal := raw_judge_credential_refusal(
                    judge_cred, source_judge_selector, admitted=admitted
                ):
                    raise RunGroupCredentialRefused(refusal)
        # Review finding (a regrade skips the team's judge check) shown invalid:
        # STA-1073 leaves regrades as they were, on the judge key's health and access.
        if not grader_regrade and runs_team(source.harbor_job_config):
            await _require_team(session, slot, source, judge_cred_id, catalogs)
            copies_team = True
        images, hold = await replacement_images(session, source)
        provenance = (
            await _checked_source_provenance(
                session,
                source,
                regrade.storage if regrade is not None else storage,
                source_snapshots or {},
            )
            if grader_regrade
            else None
        )
        if _agent_failed(provenance):
            refusal = source_agent_failure_refusal(provenance_failure(provenance))
            assert refusal is not None
            raise RunGroupRefused(refusal)
        # An automatic retry of a failure the customer pays for is new work; of one
        # the platform pays for, recovery that stays where it was admitted (STA-741 d3).
        organization_id = (
            admitted_organization
            if operator_request_id is None and payer is not Payer.USER
            else await retry_organization(
                session, source, source.submitted_by, cache=organization_cache
            )
        )
        if operator_request_id is None and payer is Payer.USER:
            try:
                organization_id = await admit_launch(
                    session,
                    user_id=source.submitted_by,
                    organization_id=organization_id,
                )
            except SpendRefused as exc:
                raise RunGroupRefused(str(exc)) from exc
        own_key_prices = None
        route = source.gateway_route
        if not grader_regrade and route is not None and route.is_byok:
            # An own-key gateway route is retried only by its submitter (automatic
            # retries act as them), so the owner's group retry never spends it.
            if principal.user_id != source.submitted_by:
                raise RunGroupCredentialRefused(
                    "only the run's submitter retries it on their own API key"
                )
            # Review (2026-12-19: the copied estimate dodges the ceiling) does not hold:
            # the ceiling adds the estimate to the group's actual spend, which counts
            # what each retry really cost, and platform retries copy it the same way.
            try:
                own_key_prices = await own_key_retry_prices(
                    session,
                    route,
                    catalogs,
                    user_id=source.submitted_by or "",
                    admission=model_admission,
                )
            except (CredentialNotFound, CredentialForbidden) as exc:
                raise RunGroupCredentialRefused(
                    "the original credential is unavailable to the run owner"
                ) from exc
            except JobSubmissionRefused as exc:
                raise RunGroupRefused(str(exc)) from exc
        replacement = (
            _build_version_regrade_retry(
                source,
                credentials,
                images,
                publish_hold=hold,
                provenance=provenance,
                organization_id=organization_id,
            )
            if version_regrade
            else _build_frozen_grading_replacement(
                source,
                slot,
                credentials,
                images,
                publish_hold=hold,
                provenance=provenance,
                organization_id=organization_id,
            )
            if grader_regrade
            else _build_frozen_replacement(
                source,
                slot,
                source_attempt_number,
                gateway_route_lifecycle,
                credentials,
                publish_hold=hold,
                sandbox_images=images,
                organization_id=organization_id,
                own_key_prices=own_key_prices,
            )
        )
    attempt_number = current.attempt_number + 1
    replacement.available_at = schedule.next_attempt_at
    if copies_team:
        await hold_retry_seat_keys(
            session, source.job_id, refusal=RunGroupCredentialRefused
        )
    session.add(replacement)
    await session.flush()
    if copies_team:
        await clone_team(
            session,
            source.job_id,
            replacement.job_id,
            lifecycle=gateway_route_lifecycle,
            catalogs=catalogs,
            admission=model_admission,
            refusal=RunGroupRefused,
        )
    elif package_retry and source.harbor_job_config[START_SH_KEY].get("gateway_seats"):
        try:
            await freeze_launcher_seats(
                session,
                replacement,
                lifecycle=gateway_route_lifecycle,
                catalogs=catalogs,
                admission=model_admission,
                own_keys=get_settings().cheaperinference_byok_enabled,
                retry=True,
            )
        except JobSubmissionRefused as exc:
            raise RunGroupRefused(str(exc)) from exc
    # A regrade on a newer version grades its published bytes; the execution keeps the
    # slot's task id, and scoring credits the slot through the trial's lineage.
    same_version = replacement.task_id == source.task_id
    draft_run = await session.get(DraftRevisionRun, source.job_id)
    if same_version and draft_run is not None:
        # The replacement replays the source's draft bytes: it runs that revision too.
        session.add(
            DraftRevisionRun(
                job_id=replacement.job_id,
                revision_id=draft_run.revision_id,
                digest=draft_run.digest,
            )
        )
    execution = RunGroupAttemptExecution(
        slot_id=slot.slot_id,
        attempt_number=attempt_number,
        group_id=slot.group_id,
        task_id=slot.task_id,
        job_id=replacement.job_id,
        predecessor_attempt_number=current.attempt_number,
        predecessor_job_id=current.job_id,
        reason_code=classification.reason,
        next_attempt_at=schedule.next_attempt_at,
        replaces_trial_id=replaces_trial_id,
    )
    session.add(execution)
    request = RunGroupAttemptRetryRequest(
        request_id=uuid4(),
        operator_request_id=operator_request_id,
        slot_id=slot.slot_id,
        group_id=slot.group_id,
        task_id=slot.task_id,
        submitted_by=principal.user_id,
        idempotency_key=idempotency_key,
        request_digest=digest,
        source_attempt_number=current.attempt_number,
        source_job_id=current.job_id,
        reason_code=classification.reason,
        next_attempt_at=schedule.next_attempt_at,
        max_retries=max_retries,
        spend_ceiling_usd=spend_ceiling_usd,
        replacement_attempt_number=attempt_number,
        replacement_job_id=replacement.job_id,
    )
    session.add(request)
    await session.flush()
    current.attempt_number = attempt_number
    current.job_id = replacement.job_id
    await session.flush()
    return AttemptReplacementResult(_execution_read(execution, current), False)


async def _retryable_reason_codes_present(
    session: AsyncSession, group: RunGroup, *, void_reruns: bool
) -> tuple[SystemErrorKind, ...]:
    """182: every operator reason among the slots `_operator_retry_candidates` picks
    -- the "retry retryable failures" one-click default."""
    current_join = sa.and_(
        RunGroupAttemptExecution.slot_id == RunGroupAttemptCurrentExecution.slot_id,
        RunGroupAttemptExecution.attempt_number
        == RunGroupAttemptCurrentExecution.attempt_number,
        RunGroupAttemptExecution.job_id == RunGroupAttemptCurrentExecution.job_id,
    )
    pairs = (
        (
            await session.execute(
                sa.select(JobSubmission.failure_reason, JobSubmission.failure_stage)
                .select_from(RunGroupAttemptCurrentExecution)
                .join(RunGroupAttemptExecution, current_join)
                .join(
                    JobSubmission,
                    JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
                )
                .where(
                    RunGroupAttemptExecution.group_id == group.group_id,
                    _operator_retry_candidates(group),
                )
                .add_columns(JobSubmission.failure_retryable, JobSubmission.status)
                .distinct()
            )
        )
        .tuples()
        .all()
    )
    kinds = set()
    for reason, stage, retryable, status in pairs:
        kind = _RETAINED_SYSTEM_FAILURES.get((reason or "", stage or ""))
        if status is RunStatus.CANCELLED:
            kinds.add(SystemErrorKind.CANCELLED_TRIAL)
        elif retryable is True and kind is not None:
            kinds.add(kind)
        else:
            kinds.add(SystemErrorKind.PLATFORM_FAILURE)
    if void_reruns:
        kinds.add(SystemErrorKind.VOID_TRIAL)
    return tuple(sorted(kinds, key=lambda kind: kind.value))


async def retry_run_group_failures(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    *,
    meter: CostMeter,
    idempotency_key: str,
    reason_codes: tuple[SystemErrorKind, ...] | None,
    max_replacements: int,
    now: datetime,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    may_spend_owner_keys: bool,
    lane_refusal: Callable[[str], str | None] = lambda lane: None,
    regrade: GradingRegrade | None = None,
    job_ids: frozenset[UUID] | None = None,
    catalogs: ModelCatalogService | None = None,
) -> OperatorRetryResult:
    """`_retry_run_group_failures` under the ceiling and prepaid gate: a rerun is new
    spend, put to both as a first submit is (Codex, PR 441); a refusal adds nothing."""
    source_snapshots, budgeted_source_ids = await _operator_source_snapshots(
        session,
        group_id,
        principal,
        idempotency_key=idempotency_key,
        reason_codes=reason_codes,
        max_replacements=max_replacements,
        may_spend_owner_keys=may_spend_owner_keys,
        regrade=regrade,
        job_ids=job_ids,
    )
    publishes: dict[UUID, ImagePublishPlan] = {}
    if regrade is not None:
        regrade = replace(regrade, pending_publishes=publishes)
    async with session.begin_nested():
        result = await _retry_run_group_failures(
            session,
            group_id,
            principal,
            idempotency_key=idempotency_key,
            reason_codes=reason_codes,
            max_replacements=max_replacements,
            now=now,
            gateway_route_lifecycle=gateway_route_lifecycle,
            may_spend_owner_keys=may_spend_owner_keys,
            lane_refusal=lane_refusal,
            regrade=regrade,
            job_ids=job_ids,
            source_snapshots=source_snapshots,
            budgeted_source_ids=budgeted_source_ids,
            catalogs=catalogs,
        )
        if not result.replayed and result.replacement_job_ids:
            for submitted_by, estimated_usd in await replacement_estimates(
                session, result.replacement_job_ids
            ):
                await enforce_ceiling(
                    meter, user_id=submitted_by, estimated_usd=estimated_usd
                )
            payers = await session.execute(
                sa.select(JobSubmission.submitted_by, JobSubmission.organization_id)
                .where(
                    JobSubmission.job_id
                    == sa.any_(uuid_array(result.replacement_job_ids))
                )
                .distinct()
            )
            for submitted_by, organization_id in payers.tuples():
                await admit_launch(
                    session, user_id=submitted_by, organization_id=organization_id
                )
            # A per-source savepoint may have discarded a previously planned job.
            try:
                await publish_admitted_images(
                    publishes[key]
                    for key in result.replacement_job_ids
                    if key in publishes
                )
            except JobSubmissionRefused as exc:
                raise RunGroupRefused(str(exc)) from exc
    return result


async def _operator_source_snapshots(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    *,
    idempotency_key: str,
    reason_codes: tuple[SystemErrorKind, ...] | None,
    max_replacements: int,
    may_spend_owner_keys: bool,
    regrade: GradingRegrade | None,
    job_ids: frozenset[UUID] | None,
) -> tuple[dict[UUID, _SourceProvenanceSnapshot], set[UUID] | None]:
    """Refuse malformed arguments, then read the regrade candidates' Batch evidence
    before the retry's savepoint, and return that evidence with the budgeted ids."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise RunGroupRefused("retry idempotency key must not be blank")
    if reason_codes is not None and (
        not reason_codes or len(reason_codes) != len(set(reason_codes))
    ):
        raise RunGroupRefused("retry reason codes must be nonempty and unique")
    if reason_codes is not None and any(
        not isinstance(reason, SystemErrorKind) for reason in reason_codes
    ):
        raise RunGroupRefused("retry reason codes must be typed system failures")
    if reason_codes is not None and any(
        classify_retry_outcome(SystemError(reason)).disposition
        is not RetryDisposition.RETRY_ELIGIBLE
        for reason in reason_codes
    ):
        raise RunGroupRefused("retry reason codes must contain retryable failures")
    if type(max_replacements) is not int or not 1 <= max_replacements <= 256:
        raise RunGroupRefused("max replacements must be between 1 and 256")
    source_snapshots: dict[UUID, _SourceProvenanceSnapshot] = {}
    budgeted_source_ids: set[UUID] | None = None
    if regrade is not None and not await session.scalar(
        sa.select(
            sa.exists().where(
                RunGroupOperatorRetryRequest.submitted_by == principal.user_id,
                RunGroupOperatorRetryRequest.idempotency_key == idempotency_key,
            )
        )
    ):
        visible_group = await session.get(RunGroup, group_id)
        if (
            visible_group is not None
            and can_read_run_group(visible_group, principal)
            and (
                may_spend_owner_keys
                or (
                    visible_group.submitted_by == principal.user_id
                    and not await group_spends_owner_keys(session, group_id)
                )
            )
        ):
            slot_counts = await _regrade_source_slot_counts(
                session, visible_group, job_ids=job_ids, reason_codes=reason_codes
            )
            budgeted_source_ids = set()
            package_digests: PackageDigests = {}
            # Review finding shown invalid: a press reads each source at most once, as
            # every press did before #2596, and each pass queries and reads only newly
            # kept sources; its rescan took 44 ms at 500 refusals and 0.7 s at 2,000.
            # A storage error spends its slot, as the press then answers 503 regardless.
            while True:
                # A source whose read shows its agent failed is refused under the lock
                # and spends no slot, so the walk reads on past it before the lock.
                refused = {
                    job_id
                    for job_id, snapshot in source_snapshots.items()
                    if _agent_failed(snapshot.outcome)
                }
                source_ids = _regrade_source_ids_within_budget(
                    slot_counts, max_replacements, refused
                )
                unread = [
                    job_id for job_id in source_ids if job_id not in budgeted_source_ids
                ]
                if not unread:
                    break
                budgeted_source_ids.update(unread)
                source_snapshots |= await _prefetch_source_provenance(
                    session,
                    unread,
                    regrade.storage,
                    reason_codes=reason_codes,
                    package_digests=package_digests,
                )
    return source_snapshots, budgeted_source_ids


async def _retry_run_group_failures(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    *,
    idempotency_key: str,
    reason_codes: tuple[SystemErrorKind, ...] | None,
    max_replacements: int,
    now: datetime,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    may_spend_owner_keys: bool,
    lane_refusal: Callable[[str], str | None] = lambda lane: None,
    regrade: GradingRegrade | None = None,
    job_ids: frozenset[UUID] | None = None,
    source_snapshots: Mapping[UUID, _SourceProvenanceSnapshot],
    budgeted_source_ids: set[UUID] | None = None,
    catalogs: ModelCatalogService | None = None,
) -> OperatorRetryResult:
    """Replace failed current slots and void trials of succeeded jobs (only those of
    *job_ids* when given), or regrade with *regrade*; a repeated key replays."""
    scope = json.dumps(
        ["run-group-operator-retry", principal.user_id, idempotency_key],
        separators=(",", ":"),
    )
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )
    group = await _locked_run_group(session, group_id)
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    if not may_spend_owner_keys and await group_spends_owner_keys(session, group_id):
        raise RunGroupRefused(OWNER_KEYS_SPEND_REFUSAL)
    # Replacements run on the submitter's credentials; outside `local` only the
    # owner may spend someone else's.
    if not may_spend_owner_keys and group.submitted_by != principal.user_id:
        raise RunGroupRefused(
            "only the owner retries a run group someone else launched"
        )
    lanes = await session.scalars(
        sa.select(JobSubmission.environment)
        .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
        .where(RunGroupJob.group_id == group_id)
        .distinct()
    )
    for lane in sorted(lanes):
        if refusal := lane_refusal(lane):
            raise RunGroupRefused(refusal)
    existing = await session.scalar(
        sa.select(RunGroupOperatorRetryRequest).where(
            RunGroupOperatorRetryRequest.submitted_by == principal.user_id,
            RunGroupOperatorRetryRequest.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        # Replay what this key actually authorized -- never recompute an
        # omitted reason_codes against the group's changed state (PR 244).
        authorized_reasons = tuple(
            await session.scalars(
                sa.select(RunGroupOperatorRetryReason.reason_code).where(
                    RunGroupOperatorRetryReason.request_id == existing.request_id
                )
            )
        )
        digest = _operator_retry_request_digest(
            group_id=group_id,
            reason_codes=(
                reason_codes if reason_codes is not None else authorized_reasons
            ),
            max_replacements=max_replacements,
            regrade=regrade is not None,
        )
        if existing.group_id != group_id or existing.request_digest != digest:
            raise RunGroupRefused("idempotency key belongs to another retry intent")
        existing_replacement_job_ids = tuple(
            await session.scalars(
                sa.select(RunGroupAttemptRetryRequest.replacement_job_id)
                .join(
                    RunGroupAttemptSlot,
                    RunGroupAttemptSlot.slot_id == RunGroupAttemptRetryRequest.slot_id,
                )
                .where(
                    RunGroupAttemptRetryRequest.operator_request_id
                    == existing.request_id
                )
                .order_by(
                    RunGroupAttemptSlot.task_id,
                    RunGroupAttemptSlot.target_ordinal,
                    RunGroupAttemptSlot.sample_ordinal,
                )
            )
        )
        return OperatorRetryResult(
            group_id=group_id,
            affected_count=existing.affected_count,
            created_count=existing.created_count,
            skipped_count=existing.skipped_count,
            replayed=True,
            replacement_job_ids=existing_replacement_job_ids,
        )
    # A genuinely new idempotency key: resolve and validate reason_codes
    # against the group's current state now, not before the replay check.
    void_pairs = (
        await _void_rerun_pairs(session, group, job_ids) if regrade is None else {}
    )
    if reason_codes is None:
        reason_codes = await _retryable_reason_codes_present(
            session, group, void_reruns=bool(void_pairs)
        )
    if not reason_codes:
        raise RunGroupRefused("retry reason codes must be nonempty and unique")
    digest = _operator_retry_request_digest(
        group_id=group_id,
        reason_codes=reason_codes,
        max_replacements=max_replacements,
        regrade=regrade is not None,
    )
    rows = tuple(
        AutomaticRetryCandidate(*row)
        for row in (
            (
                await session.execute(
                    _current_slot_candidates(
                        group_id,
                        (
                            # Void pairs skip no access check: every selected slot is
                            # replaced by `_create_run_group_attempt_replacement`, which
                            # refuses a non-regrade rerun unless `_runnable_retry_task`
                            # still holds for the principal (revoked shares included).
                            sa.or_(
                                _operator_retry_candidates(group),
                                RunGroupAttemptSlot.slot_id
                                == sa.any_(uuid_array(void_pairs)),
                            )
                            if regrade is None
                            else _operator_regrade_candidates(group)
                        ),
                        job_ids,
                    ).with_for_update(of=RunGroupAttemptCurrentExecution)
                )
            ).tuples()
        )
    )
    selected_reasons = set(reason_codes)
    rows_by_source: dict[UUID, list[AutomaticRetryCandidate]] = {}
    for row in rows:
        try:
            classification = _operator_retry_classification(row.source)
        except RunGroupRefused:
            continue
        if classification.reason in selected_reasons:
            rows_by_source.setdefault(row.source.job_id, []).append(row)
    affected_count = sum(len(source_rows) for source_rows in rows_by_source.values())
    request = RunGroupOperatorRetryRequest(
        request_id=uuid4(),
        group_id=group_id,
        submitted_by=principal.user_id,
        idempotency_key=idempotency_key,
        request_digest=digest,
        max_replacements=max_replacements,
        affected_count=affected_count,
        created_count=0,
        skipped_count=affected_count,
    )
    session.add(request)
    await session.flush()
    session.add_all(
        RunGroupOperatorRetryReason(
            request_id=request.request_id,
            reason_code=reason,
        )
        for reason in sorted(reason_codes, key=lambda reason: reason.value)
    )
    await session.flush()
    replacement_job_ids: list[UUID] = []
    credential_refusal: RunGroupCredentialRefused | None = None
    skipped_reasons: Counter[str] = Counter()
    # Review (PR 2618): each refusal is kept whole. The 300-character cut from #767
    # had no recorded incident, so Code rule 12 removed it, and distinct reasons no
    # longer merge under one shortened key.
    skipped_details: Counter[str] = Counter()
    remaining = max_replacements
    reopened_from = group.cancel_requested_at if rows_by_source else None
    paused_from, last_reopened = group.paused_at, group.reopened_at
    if reopened_from is not None:
        # Retrying a cancelled group reopens it running, with any earlier pause lifted,
        # so its reruns are admitted and retried.
        # Review finding shown invalid: an admin operator cancel stops spend but never
        # locked the group; its owner could already Run again it (`_can_run_again`
        # ignores cancels), so this grants no relaunch the owner lacked.
        group.cancel_requested_at = group.paused_at = None
        # Read under the row lock, so the reopen follows a racing cancel's stamps.
        group.reopened_at = datetime.now(UTC)
        await session.flush()
    # Review findings shown invalid: `GradingRegrade.storage` is never None, so a Batch
    # source outside the budget read has no snapshot, nor has one that turned due after
    # it. Only one that kept a trial (`batch_trials`) takes an unspent slot with no tree
    # read; the note below says why the others do not.
    unbudgeted_batch = (
        {
            job_id
            for job_id, source_rows in rows_by_source.items()
            if job_id not in budgeted_source_ids
            and job_id not in source_snapshots
            and _batch_grader_source(source_rows[0].source)
        }
        if budgeted_source_ids is not None
        else set()
    )
    batch_trials: set[UUID] | None = None
    organization_cache: OrganizationCache = {}
    # One admission per batch reads each own key's model list once.
    model_admission = ModelAdmission()
    for source_job_id, source_rows in rows_by_source.items():
        if len(source_rows) > remaining:
            skipped_reasons["replacement_limit"] += len(source_rows)
            continue
        if source_job_id in unbudgeted_batch and batch_trials is None:
            # Which unbudgeted Batch sources kept a trial, read in one query for all.
            batch_trials = set(
                await session.scalars(
                    sa.select(Trial.job_id)
                    .where(Trial.job_id == sa.any_(uuid_array(unbudgeted_batch)))
                    .distinct()
                )
            )
        # Review finding shown invalid for an unread Batch source: giving it the
        # unspent slot would read its tree under the retry lock, or refuse it as
        # unavailable. A source that does not need that read still follows the
        # unspent slot budget, including after a refusal that spends nothing.
        if source_job_id in unbudgeted_batch and source_job_id not in (
            batch_trials or ()
        ):
            skipped_reasons["replacement_limit"] += len(source_rows)
            continue
        source_replacements: list[UUID] = []
        try:
            async with session.begin_nested():
                for candidate in source_rows:
                    result = await _create_run_group_attempt_replacement(
                        session,
                        candidate.slot.slot_id,
                        principal,
                        idempotency_key=(
                            "run-group-operator-retry/v1:"
                            f"{request.request_id}:{candidate.slot.slot_id}"
                        ),
                        policy=AttemptRetryPolicy(
                            max_retries=candidate.current.attempt_number + 1,
                            spend_ceiling_usd=None,
                        ),
                        now=now,
                        gateway_route_lifecycle=gateway_route_lifecycle,
                        operator_request_id=request.request_id,
                        acquire_idempotency_lock=False,
                        regrade=regrade,
                        replaces_trial_id=void_pairs.get(candidate.slot.slot_id),
                        source_snapshots=source_snapshots,
                        organization_cache=organization_cache,
                        catalogs=catalogs,
                        model_admission=model_admission,
                    )
                    source_replacements.append(result.execution.job_id)
        except RunGroupCredentialRefused as exc:
            credential_refusal = exc
            skipped_reasons[_CREDENTIAL_REFUSAL_PREFIX.rstrip(": ")] += len(source_rows)
            skipped_details[str(exc)] += len(source_rows)
            await session.execute(
                sa.update(RunGroupAttemptExecution)
                .where(
                    RunGroupAttemptExecution.group_id == group_id,
                    RunGroupAttemptExecution.job_id == source_job_id,
                )
                .values(
                    automatic_retry_decision=_REPLACEMENT_REFUSED,
                    automatic_retry_error=str(exc),
                    automatic_retry_evaluated_at=now,
                )
            )
            continue
        except RunGroupRefused as exc:
            logger.warning("operator retry skipped source %s: %s", source_job_id, exc)
            skipped_reasons[_refusal_code(exc)] += len(source_rows)
            skipped_details[str(exc)] += len(source_rows)
            continue
        replacement_job_ids.extend(source_replacements)
        remaining -= len(source_replacements)
    if reopened_from is not None and not replacement_job_ids:
        # Nothing reran, so the group stays cancelled, and paused if it was.
        group.cancel_requested_at, group.paused_at = reopened_from, paused_from
        group.reopened_at = last_reopened
    if credential_refusal is not None and not replacement_job_ids:
        raise credential_refusal
    request.created_count = len(replacement_job_ids)
    request.skipped_count = affected_count - request.created_count
    await session.flush()
    return OperatorRetryResult(
        group_id=group_id,
        affected_count=affected_count,
        created_count=request.created_count,
        skipped_count=request.skipped_count,
        skipped_reasons=dict(skipped_reasons),
        skipped_details=dict(skipped_details),
        replayed=False,
        replacement_job_ids=tuple(replacement_job_ids),
    )


async def retry_run_group_job(
    session: AsyncSession,
    source: JobSubmission,
    *,
    meter: CostMeter,
    principal: Principal,
    gateway_route_lifecycle: GatewayRouteLifecycle | None,
    may_spend_owner_keys: bool,
    lane_refusal: Callable[[str], str | None],
    catalogs: ModelCatalogService | None = None,
) -> JobSubmission:
    """Rerun one run-group job through its slots (a failed job's slots, or a succeeded
    job's void trials) and return the first replacement; a repeat returns it again."""
    ran = await session.execute(
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.job_id)
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptExecution.slot_id,
        )
        .where(
            sa.or_(
                RunGroupAttemptExecution.job_id == source.job_id,
                RunGroupAttemptExecution.predecessor_job_id == source.job_id,
            )
        )
        # The operator retry's own result order, so a replay returns the same first job.
        .order_by(
            RunGroupAttemptExecution.attempt_number,
            RunGroupAttemptSlot.task_id,
            RunGroupAttemptSlot.target_ordinal,
            RunGroupAttemptSlot.sample_ordinal,
        )
    )
    rows = ran.all()
    if not rows:
        raise JobSubmissionRefused("this attempt has no retryable agent failure")
    group_id = rows[0].group_id
    replacements = [row.job_id for row in rows if row.job_id != source.job_id]
    current = await session.scalar(
        sa.select(
            sa.exists().where(RunGroupAttemptCurrentExecution.job_id == source.job_id)
        )
    )
    group = await session.get(RunGroup, group_id)
    assert group is not None
    # A regradable trial owes no rerun here on purpose (review, issue 1870): the card
    # sends it to Retry grading on its trial page, as a void one with output was.
    settled = not current or (
        source.status is RunStatus.SUCCEEDED
        and not await _void_rerun_pairs(session, group, frozenset({source.job_id}))
    )
    if settled and replacements:
        replayed = await session.get(JobSubmission, replacements[0])
        if replayed is not None:
            return replayed
    try:
        result = await retry_run_group_failures(
            session,
            group_id,
            principal,
            meter=meter,
            idempotency_key=f"job-retry:{source.job_id}:{len(replacements)}",
            reason_codes=None,
            max_replacements=256,
            now=datetime.now(UTC),
            gateway_route_lifecycle=gateway_route_lifecycle,
            may_spend_owner_keys=may_spend_owner_keys,
            lane_refusal=lane_refusal,
            job_ids=frozenset({source.job_id}),
            catalogs=catalogs,
        )
    except RunGroupRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    first = next(iter(result.replacement_job_ids), None)
    if first is None:
        detail = "; ".join(result.skipped_details) or (
            "this attempt has no retryable agent failure"
        )
        raise JobSubmissionRefused(detail)
    created = await session.get(JobSubmission, first)
    assert created is not None
    return created


def _automatic_retryable_source() -> sa.ColumnElement[bool]:
    """Whether a job's failure is eligible for an automatic retry decision."""
    return sa.and_(
        JobSubmission.status == RunStatus.FAILED,
        JobSubmission.cancel_requested_at.is_(None),
        JobSubmission.failure_retryable.is_(True),
        sa.tuple_(JobSubmission.failure_reason, JobSubmission.failure_stage).in_(
            tuple(_RETAINED_SYSTEM_FAILURES)
        ),
    )


def automatic_retry_due() -> sa.ColumnElement[bool]:
    """Whether this failed job has a current slot awaiting an automatic decision."""
    eligible_current = sa.exists(
        sa.select(sa.literal(1))
        .select_from(RunGroupAttemptCurrentExecution)
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
                RunGroupAttemptExecution.job_id
                == RunGroupAttemptCurrentExecution.job_id,
            ),
        )
        .where(
            RunGroupAttemptCurrentExecution.job_id == JobSubmission.job_id,
            RunGroupAttemptExecution.automatic_retry_decision.is_(None),
        )
    )
    # A held slot waits: once its regrade fails, the source is due again.
    return sa.and_(
        _automatic_retryable_source(), eligible_current, ~_regrade_holds_slot()
    )


async def _still_due_sources(
    session: AsyncSession, candidates: Sequence[UUID]
) -> tuple[UUID, ...]:
    """Filter candidate job IDs to those still due after concurrent work."""
    if not candidates:
        return ()
    due = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == sa.any_(uuid_array(candidates)),
                automatic_retry_due(),
            )
        )
    )
    return tuple(job_id for job_id in candidates if job_id in due)


async def _set_lock_timeout(session: AsyncSession, value: str) -> str:
    """Set this transaction's `lock_timeout` to *value*; return the one it replaces."""
    replaced = await session.scalar(sa.select(sa.func.current_setting("lock_timeout")))
    await session.execute(sa.select(sa.func.set_config("lock_timeout", value, True)))
    return str(replaced)


async def _slots_regrades_held(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> list[UUID]:
    """The current jobs of slots whose trial a regrade in *job_ids* grades, so the
    regrade's finish decides the slot its hold no longer covers."""
    regrade = aliased(JobSubmission)
    kept = aliased(Trial)
    return list(
        await session.scalars(
            sa.select(JobSubmission.job_id)
            .distinct()
            .join(
                RunGroupAttemptCurrentExecution,
                RunGroupAttemptCurrentExecution.job_id == JobSubmission.job_id,
            )
            .join(
                kept,
                sa.or_(
                    kept.job_id == JobSubmission.job_id,
                    kept.trial_id == JobSubmission.retry_of_trial_id,
                ),
            )
            .join(regrade, regrade.retry_of_trial_id == kept.trial_id)
            .where(
                regrade.job_id == sa.any_(uuid_array(job_ids)),
                regrade.replaces_grade,
            )
        )
    )


async def schedule_automatic_run_group_retries(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    source_job_ids: Sequence[UUID] | None = None,
    exclude_source_job_ids: Sequence[UUID] = (),
    deployment: str | None = None,
    storage: ObjectStorage | None = None,
    catalogs: ModelCatalogService | None = None,
) -> AutomaticRetryBatchResult:
    """Evaluate a bounded batch of failed sources atomically, in one `deployment`.
    Named `source_job_ids` wait for locks that a batch over all due sources skips."""
    if type(limit) is not int or limit < 1 or limit > 100:
        raise ValueError("automatic retry batch limit must be between 1 and 100")
    if source_job_ids is not None:
        source_job_ids = [
            *source_job_ids,
            *await _slots_regrades_held(session, source_job_ids),
        ]
    named = source_job_ids is not None
    scope: list[sa.ColumnElement[bool]] = (
        [JobSubmission.job_id == sa.any_(uuid_array(source_job_ids))]
        if source_job_ids is not None
        else []
    )
    if deployment is not None:
        scope.append(JobSubmission.deployment == deployment)
    if exclude_source_job_ids:
        scope.append(
            JobSubmission.job_id != sa.all_(uuid_array(exclude_source_job_ids))
        )
    source_job_ids = tuple(
        await session.scalars(
            sa.select(JobSubmission.job_id)
            .where(
                *scope,
                automatic_retry_due(),
            )
            .order_by(JobSubmission.finished_at, JobSubmission.job_id)
            .limit(limit)
        )
    )
    if not source_job_ids:
        return AutomaticRetryBatchResult(0, 0, 0, 0)
    source_snapshots = await _prefetch_source_provenance(
        session, source_job_ids, storage
    )
    previous_lock_timeout: str | None = None
    if named:
        # Every lock below is taken in one order (groups, slots, then sources, each
        # sorted), so two named calls queue on a shared row instead of deadlocking.
        previous_lock_timeout = await _set_lock_timeout(
            session, f"{_DECISION_LOCK_TIMEOUT_SECONDS}s"
        )
    eligible = source_job_ids
    source_group_pairs = tuple(
        (
            await session.execute(
                sa.select(
                    RunGroupAttemptCurrentExecution.job_id,
                    RunGroupAttemptSlot.group_id,
                )
                .join(
                    RunGroupAttemptSlot,
                    RunGroupAttemptSlot.slot_id
                    == RunGroupAttemptCurrentExecution.slot_id,
                )
                .where(
                    RunGroupAttemptCurrentExecution.job_id
                    == sa.any_(uuid_array(source_job_ids))
                )
                .distinct()
            )
        )
        .tuples()
        .all()
    )
    candidate_group_ids = sorted({group_id for _, group_id in source_group_pairs})
    # Review: source lock is FOR NO KEY UPDATE (no job writer then locks group/slot);
    # Add Judge locks the group FOR KEY SHARE first, so the slot crossing cannot form.
    locked_group_ids = set(
        await session.scalars(
            sa.select(RunGroup.group_id)
            .where(RunGroup.group_id == sa.any_(uuid_array(candidate_group_ids)))
            .order_by(RunGroup.group_id)
            .with_for_update(skip_locked=not named)
        )
    )
    groups_by_source: dict[UUID, set[UUID]] = {}
    for source_job_id, group_id in source_group_pairs:
        groups_by_source.setdefault(source_job_id, set()).add(group_id)
    source_job_ids = tuple(
        source_job_id
        for source_job_id in source_job_ids
        if (group_ids := groups_by_source.get(source_job_id))
        and group_ids <= locked_group_ids
    )
    if not source_job_ids:
        if previous_lock_timeout is not None:
            await _set_lock_timeout(session, previous_lock_timeout)
        # Review: a named call waited for these groups, so a source dropped here lost
        # its group or slots meanwhile. Nothing is left to decide, so `held` is empty.
        held = () if named else await _still_due_sources(session, eligible)
        return AutomaticRetryBatchResult(
            0,
            0,
            0,
            0,
            held=held,
            decided_elsewhere=tuple(
                job_id for job_id in eligible if job_id not in held
            ),
        )
    # Undecided rows only, so a slot an earlier refusal decided cannot hold a source.
    authoritative_counts = dict(
        (
            await session.execute(
                sa.select(
                    RunGroupAttemptCurrentExecution.job_id,
                    sa.func.count(),
                )
                .join(
                    RunGroupAttemptExecution,
                    sa.and_(
                        RunGroupAttemptExecution.slot_id
                        == RunGroupAttemptCurrentExecution.slot_id,
                        RunGroupAttemptExecution.attempt_number
                        == RunGroupAttemptCurrentExecution.attempt_number,
                        RunGroupAttemptExecution.job_id
                        == RunGroupAttemptCurrentExecution.job_id,
                    ),
                )
                .where(
                    RunGroupAttemptCurrentExecution.job_id
                    == sa.any_(uuid_array(source_job_ids)),
                    RunGroupAttemptExecution.automatic_retry_decision.is_(None),
                )
                .group_by(RunGroupAttemptCurrentExecution.job_id)
            )
        )
        .tuples()
        .all()
    )
    rows = tuple(
        AutomaticRetryCandidate(*row)
        for row in (
            (
                await session.execute(
                    sa.select(
                        RunGroupAttemptSlot,
                        RunGroupAttemptCurrentExecution,
                        RunGroupAttemptExecution,
                        JobSubmission,
                        RunGroup,
                    )
                    .join(
                        RunGroupAttemptCurrentExecution,
                        RunGroupAttemptCurrentExecution.slot_id
                        == RunGroupAttemptSlot.slot_id,
                    )
                    .join(
                        RunGroupAttemptExecution,
                        sa.and_(
                            RunGroupAttemptExecution.slot_id
                            == RunGroupAttemptCurrentExecution.slot_id,
                            RunGroupAttemptExecution.attempt_number
                            == RunGroupAttemptCurrentExecution.attempt_number,
                            RunGroupAttemptExecution.job_id
                            == RunGroupAttemptCurrentExecution.job_id,
                        ),
                    )
                    .join(
                        JobSubmission,
                        JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
                    )
                    .join(RunGroup, RunGroup.group_id == RunGroupAttemptSlot.group_id)
                    .where(
                        RunGroupAttemptExecution.automatic_retry_decision.is_(None),
                        RunGroupAttemptCurrentExecution.job_id
                        == sa.any_(uuid_array(source_job_ids)),
                        JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
                    )
                    .order_by(
                        RunGroup.created_at,
                        RunGroup.group_id,
                        RunGroupAttemptSlot.task_id,
                        RunGroupAttemptSlot.target_ordinal,
                        RunGroupAttemptSlot.sample_ordinal,
                    )
                    .with_for_update(
                        of=RunGroupAttemptCurrentExecution,
                        skip_locked=not named,
                    )
                )
            ).tuples()
        )
    )
    evaluated = 0
    created = 0
    exhausted = 0
    refused = 0
    settled: list[UUID] = []
    deferred: list[UUID] = []
    sources = {row.source.job_id: row.source for row in rows}
    retained_trial_jobs = {
        trial.job_id
        for trial in await _retained_trials(session, tuple(sources))
        if trial.blocks_retry(sources[trial.job_id])
    }
    rows_by_source: dict[UUID, list[AutomaticRetryCandidate]] = {}
    for row in rows:
        rows_by_source.setdefault(row.source.job_id, []).append(row)
    # A source with no undecided row left was decided elsewhere, so it is not settled.
    complete_source_ids = tuple(
        source_job_id
        for source_job_id in source_job_ids
        if 0
        < len(rows_by_source.get(source_job_id, []))
        == authoritative_counts.get(source_job_id, 0)
    )
    # The trial page holds FOR SHARE on its trial's job until its regrade commits, so a
    # source regrading a trial is locked with that trial's job, then its hold re-read.
    regraded = await session.execute(
        sa.select(JobSubmission.job_id, Trial.job_id)
        .join(Trial, Trial.trial_id == JobSubmission.retry_of_trial_id)
        .where(JobSubmission.job_id == sa.any_(uuid_array(complete_source_ids)))
    )
    roots = {source: root for source, root in regraded.tuples() if root is not None}
    locked_rows = (
        await session.execute(
            sa.select(JobSubmission.job_id, _automatic_retryable_source())
            .where(
                sa.or_(
                    sa.and_(
                        JobSubmission.job_id
                        == sa.any_(uuid_array(complete_source_ids)),
                        _automatic_retryable_source(),
                    ),
                    JobSubmission.job_id == sa.any_(uuid_array(list(roots.values()))),
                )
            )
            .order_by(JobSubmission.job_id)
            # Review finding shown invalid: `key_share=True` compiles to FOR NO KEY
            # UPDATE, not FOR KEY SHARE. It conflicts with the page's FOR SHARE, so
            # this read waits for that regrade's commit, or skips the row.
            .with_for_update(key_share=True, skip_locked=not named)
        )
    ).tuples()
    locked = {job_id: retryable for job_id, retryable in locked_rows}
    retryable = [
        job_id
        for job_id in complete_source_ids
        if locked.get(job_id) and roots.get(job_id, job_id) in locked
    ]
    held_now = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == sa.any_(uuid_array(retryable)),
                _regrade_holds_slot(),
            )
        )
    )
    locked_source_ids = set(retryable) - held_now
    if previous_lock_timeout is not None:
        # Only the three waits above are bounded; the writes below wait as before.
        await _set_lock_timeout(session, previous_lock_timeout)
    organization_cache: OrganizationCache = {}
    # One admission per batch reads each own key's model list once.
    model_admission = ModelAdmission()
    for source_job_id in source_job_ids:
        source_rows = rows_by_source.get(source_job_id, [])
        if source_job_id not in locked_source_ids:
            continue
        evaluated += len(source_rows)
        slot_ids = [row.slot.slot_id for row in source_rows]
        decision: str
        error: str | None = None
        if source_job_id in retained_trial_jobs:
            settled.append(source_job_id)
            decision = _REPLACEMENT_REFUSED
            error = "automatic retry requires a source with no retained trials"
            refused += len(source_rows)
            await session.execute(
                sa.update(RunGroupAttemptExecution)
                .where(
                    RunGroupAttemptExecution.slot_id == sa.any_(uuid_array(slot_ids)),
                    RunGroupAttemptExecution.job_id == source_job_id,
                    RunGroupAttemptExecution.automatic_retry_decision.is_(None),
                )
                .values(
                    automatic_retry_decision=decision,
                    automatic_retry_error=error,
                    automatic_retry_evaluated_at=now,
                )
            )
            continue
        try:
            async with session.begin_nested():
                for candidate in source_rows:
                    slot = candidate.slot
                    current = candidate.current
                    source = candidate.source
                    group = candidate.group
                    key = (
                        "run-group-auto-retry/v1:"
                        f"{slot.slot_id}:{current.attempt_number}:{source.job_id}"
                    )
                    await create_run_group_attempt_replacement(
                        session,
                        slot.slot_id,
                        await owner_principal(session, group.submitted_by),
                        idempotency_key=key,
                        policy=AttemptRetryPolicy(
                            max_retries=group.retry_max_retries,
                            spend_ceiling_usd=group.retry_spend_ceiling_usd,
                        ),
                        now=now,
                        jitter=_automatic_retry_jitter(
                            slot.slot_id, current.attempt_number, source.job_id
                        ),
                        gateway_route_lifecycle=gateway_route_lifecycle,
                        storage=storage,
                        source_snapshots=source_snapshots,
                        organization_cache=organization_cache,
                        catalogs=catalogs,
                        model_admission=model_admission,
                    )
        except RunGroupRetryExhausted as exc:
            decision = exc.reason.value
            exhausted += len(source_rows)
        except (TaskStorageUnreachable, SourceChangedDuringRead) as exc:
            # Review finding shown invalid: only a grader regrade reads evidence here,
            # its source backs one slot and its replacement builds no gateway route, so
            # a deferral leaves no effect outside the rolled-back savepoint.
            logger.warning(
                "automatic retry deferred source=%s cause=%s",
                source_job_id,
                type(exc.__cause__ or exc).__name__,
            )
            evaluated -= len(source_rows)
            deferred.append(source_job_id)
            continue
        except RunGroupRefused as exc:
            decision = _REPLACEMENT_REFUSED
            error = str(exc)
            refused += len(source_rows)
        else:
            decision = RetryScheduleReason.SCHEDULED.value
            created += len(source_rows)
        settled.append(source_job_id)
        await session.execute(
            sa.update(RunGroupAttemptExecution)
            .where(
                RunGroupAttemptExecution.slot_id == sa.any_(uuid_array(slot_ids)),
                RunGroupAttemptExecution.job_id == source_job_id,
                RunGroupAttemptExecution.automatic_retry_decision.is_(None),
            )
            .values(
                automatic_retry_decision=decision,
                automatic_retry_error=error,
                automatic_retry_evaluated_at=now,
            )
        )
    await session.flush()
    # The replacements queued their families, which project before the asks take owners.
    ask_at_commit(session, settled)
    await project_before_locks(session)
    unsettled = [
        job_id
        for job_id in eligible
        if job_id not in settled and job_id not in deferred
    ]
    # A named source left unsettled was decided or replaced while this call waited.
    held = () if named else await _still_due_sources(session, unsettled)
    return AutomaticRetryBatchResult(
        evaluated,
        created,
        exhausted,
        refused,
        sources=tuple(settled),
        held=held,
        decided_elsewhere=tuple(job_id for job_id in unsettled if job_id not in held),
        deferred=tuple(deferred),
    )
