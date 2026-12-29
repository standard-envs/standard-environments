"""The validity gate, run server-side (SPEC 3.4, 8.4b, 5.5; ticket 010).

The two load-bearing checks -- **nop scores 0.0** and **oracle scores 1.0** --
have only ever run from a contributor's laptop. Server-side, `_write_gate` writes
both rewards NULL and nothing ever fills them, so no task in the index has
actually been gated by us and the review queue grades on a promise. This module
is what fills them in.

**A ladder, not a pair.** A gate is two Harbor runs and `job_submissions` models
one. `JobConfig.agents` is a list and Harbor does fan out across it natively --
verified against 0.21.0, one job, two trials, twelve seconds -- so expressing
the gate as a single two-agent job works, and that is how this shipped first.
It is still wrong, because the rungs are not equivalent.

nop is **free**: a do-nothing agent writes no answer file, so a well-authored
`tests/test.sh` short-circuits to a zero reward without ever calling a judge.
oracle is **not**: `solution/solve.sh` writes the gold answer, the verifier
grades for real, and any task with a rubric invokes one. Fanning out runs the
paid rung concurrently with the free rung that might have disqualified the task
-- and the gate exists to establish that a task is in order *before a real agent
runs* (SPEC 3.4), which oracle is. A task where doing nothing already scores is
measuring something other than the work; grading the reference solution against
it answers no question, it just spends money confirming a task we ruled out.

So: **one job per rung, oracle queued only behind a clean nop.** The free rung
is therefore useful on its own -- a whole corpus can be swept for nothing, and
only the survivors cost anything. Both rungs still pass `CostMeter.check_ceiling`
before the runner is touched, the first against the whole ladder's estimate and
the second again at chain time, because the pre-flight refusal is the only point
at which we can still say no (SPEC 5.5).

Fan-out within a rung stays Harbor's. Nothing here loops over trials or
schedules anything -- the ladder sequences two *jobs*, which is our queue's job,
not Harbor's (D11).

**Void is not zero, and this is the only writer that can prove it.** 009 built the
exception taxonomy; every row in the database still reads `not_run` because
nothing ever wrote to it. A rung that threw produced no trustworthy complete
reward, so it is recorded as one exception with the reward left NULL -- never
as 0.0, which would be indistinguishable from a task a do-nothing agent
legitimately failed (R9, SPEC 5.3a). A void nop also stops the ladder: a rung
that could not answer has not established that anything is in order.

**Three rungs now, not two** (ticket 135). `quality_check_passed` was the
missing conjunct that made `passed` -- and therefore `GateOutcome.PASSING` --
unreachable for every task in the index. The third rung is Harbor's `analyze`
phase (a), `harbor.analyze.checker`: it wraps the bundle in an ephemeral
checker task, runs an agent against it, and validates a structured quality
result against the pinned rubric. `services/draft_quality.py` owns it and has
since drafts shipped; this module now chains it for tasks too, behind a clean
oracle exactly as oracle is chained behind a clean nop.

It is chained only when the ladder was budgeted for it -- see `_should_check`.
A gate queued without a `quality_estimated_usd` (the CLI's corpus sweep) still
ends at oracle and still reports `checks_failed`, which remains true: the check
has not run.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    HarborCheckRun,
    JobCredential,
    JobSubmission,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.bundles import harbor_content_digest, parse_bundle
from ge_api.services.continuation import read_task_requires_judge
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    assert_usable_for_run,
    raw_judge_credential_refusal,
    select_credentials_for_job,
)
from ge_api.services.job_env import JobEnvRefused, build_job_env
from ge_api.services.launch_admission import admit_launch
from ge_api.services.owner_trust import (
    raw_judge_credential_admitted_for_job,
    raw_judge_credential_admitted_for_subject,
)
from ge_api.services.quality import QUALITY_AGENT
from ge_cli_core.harbor.errors import classify_exception
from ge_cli_core.harbor.reward_errors import reward_error_category
from ge_cli_core.harbor.scoring import NoMainScore, main_score
from ge_cli_core.models.job_env import with_default_judge_effort
from ge_core.bundle import (  # noqa: F401 -- re-exported for callers
    CorruptBundleObject,
    LegacyTarballBundle,
    bundle_path,
    materialise_bundle,
    parse_view,
    resolve_task_path,
    task_reference,
    task_reference_digest,
)
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.models.credential import CredentialRole
from ge_core.models.review import ReviewState
from ge_core.models.task import RUNG_TARGETS as _RUNG_TARGETS
from ge_core.models.task import GateError, GateRung, TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal
from ge_core.ports.meter import CostMeter, SpendRefused, enforce_ceiling
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.task_judge import missing_launch_judge_refusal, names_no_judge_selector
from ge_core.task_tree import TaskPath

logger = logging.getLogger(__name__)

#: Routing key for gate jobs. A worker claims kinds, so this is what keeps gate
#: work off a pool sized for a lab's 5,000-trial job -- and it is a value in the
#: existing `kind` column rather than a second queue (`db/tables/jobs.py`).
GATE_KIND = "validity_gate"

#: The two rungs, in the order SPEC 3.4 states them. Harbor's own agent names
#: (`harbor.models.agent.name.AgentName`), not ours: they go into a JobConfig
#: verbatim and come back on `TrialResult.agent_info.name`, which is how a
#: trial is matched to the rung that produced it.
NOP_AGENT = "nop"
ORACLE_AGENT = "oracle"

#: Re-exported, not defined here (`ge_core.models.task`). The CLI's local gate
#: compares against the same thresholds and climbs the ladder on the same one,
#: so there is exactly one place the numbers live.
RUNG_TARGETS = _RUNG_TARGETS


class GateRunRefused(RuntimeError):
    """The gate run cannot be recorded against the task it named.

    Raised rather than logged-and-ignored: writing a gate result to the wrong
    task version is the one failure of this module that produces a *confidently
    wrong* answer, and a wrong answer in the review queue is worse than no
    answer.
    """


def gate_job_config(task_ref: str, rung: GateRung) -> dict[str, Any]:
    """The Harbor `JobConfig` for one rung, as a plain dict.

    **One agent, not two.** `JobConfig.agents` is a list and Harbor does fan out
    across it -- that was verified, and it is why the first cut of this ticket
    put both rungs in one job. It is still the wrong shape, because the rungs
    are not equivalent: fanning out runs the paid rung concurrently with the
    free one that might have disqualified the task. See `GateRung`.

    `n_attempts` is 1 because the gate is a determinism check on the task, not a
    sample of an agent's ability: running nop twice answers no question the
    first run did not.

    `job_name` and `jobs_dir` are deliberately absent -- `LocalHarborRunner`
    pins both so the output path is derived from our job id rather than from
    Harbor's timestamp default, and setting them here would be a second place
    they are decided.
    """
    return {
        "n_attempts": 1,
        "agents": [{"name": rung.value}],
        "tasks": [{"path": task_ref}],
    }


@dataclass(frozen=True, slots=True)
class GateEnqueueResult:
    job: JobSubmission
    created: bool


@dataclass(frozen=True, slots=True)
class _GateSubject:
    """One immutable bundle identity accepted by the shared gate machinery."""

    task_id: UUID | None
    draft_revision_id: UUID | None
    digest: str
    archive_digest: str
    org: str
    name: str
    contributor_id: str | None = None
    state: ReviewState | None = None
    visibility: TaskVisibility | None = None
    forked_from_digest: str | None = None
    base_task_id: UUID | None = None


async def _gate_subject_admits_raw_judge(
    session: AsyncSession, subject: _GateSubject, submitted_by: str | None
) -> bool:
    """Whether *subject* qualifies for raw non-proxied judge credentials."""
    if (
        subject.contributor_id is None
        and subject.state is None
        and subject.visibility is None
    ):
        return await raw_judge_credential_admitted_for_job(
            session,
            submitted_by=submitted_by,
            kind=GATE_KIND,
            task_id=subject.task_id,
            draft_revision_id=subject.draft_revision_id,
        )
    return await raw_judge_credential_admitted_for_subject(
        session,
        submitted_by=submitted_by,
        contributor_id=subject.contributor_id,
        state=subject.state,
        visibility=subject.visibility,
        forked_from_digest=subject.forked_from_digest,
        base_task_id=subject.base_task_id,
    )


def _run_matches_subject(run: ValidityGateRun, subject: _GateSubject) -> bool:
    return (
        run.task_id == subject.task_id
        and run.draft_revision_id == subject.draft_revision_id
        and run.digest == subject.digest
    )


async def quality_check_credential_id(
    session: AsyncSession,
    *,
    user_id: str,
    credential_id: UUID | None,
    judge_credential_id: UUID | None,
    task_default_judge: bool = False,
) -> UUID:
    """Require the exact Claude credential the future quality child will use.

    The check rung runs `QUALITY_AGENT` (claude-code), so the ladder's agent
    credential has to be one that agent can authenticate with -- resolved at
    enqueue rather than at chain time, where a refusal would land minutes later
    inside the worker with nobody to tell.
    """
    selected = await select_credentials_for_job(
        session,
        user_id=user_id,
        agents=[QUALITY_AGENT],
        agent_credential_id=credential_id,
        judge_credential_id=judge_credential_id,
        task_default_judge=task_default_judge,
    )
    quality_credential = selected.get(CredentialRole.AGENT)
    if quality_credential is None:
        raise CredentialUnusable(
            "quality checks require a verified claude-code credential"
        )
    return quality_credential.credential_id


#: The name the draft path has always called it. Kept so the authoring router
#: reads the same either way; there is one implementation.
draft_quality_credential_id = quality_check_credential_id


async def enqueue_draft_gate_run_idempotent(
    session: AsyncSession,
    draft_id: UUID,
    *,
    expected_revision_id: UUID,
    principal: Principal,
    **kwargs: Any,
) -> GateEnqueueResult:
    """Queue a gate against the exact current revision the caller observed."""
    # Import locally because authoring owns the shared draft authorization
    # predicate and also imports gate helpers for materialization.
    from ge_api.services.authoring import get_draft, revision_sealed

    draft = await get_draft(session, principal, draft_id, for_update=True)
    if draft.current_revision_id != expected_revision_id:
        from ge_api.services.authoring import AuthoringConflict

        raise AuthoringConflict(
            "draft changed since it was read; reload before gating",
            current_revision_id=draft.current_revision_id,
        )
    revision = await session.get(DraftRevision, expected_revision_id)
    if revision is None or revision.draft_id != draft.draft_id:
        raise GateRunRefused(f"draft {draft_id} has no valid current revision")
    if await revision_sealed(session, revision.revision_id):
        raise GateRunRefused("submitted draft revisions are sealed from gating")
    await session.execute(
        sa.update(DraftRevisionGateResult)
        .where(DraftRevisionGateResult.revision_id == revision.revision_id)
        .values(quality_check_passed=False)
    )
    requested_submitter = kwargs.pop("submitted_by", None)
    if requested_submitter not in (None, principal.user_id):
        raise GateRunRefused("draft gate submitter must match authorized principal")
    quality_credential_id = await quality_check_credential_id(
        session,
        user_id=principal.user_id,
        credential_id=kwargs.get("credential_id"),
        judge_credential_id=kwargs.get("judge_credential_id"),
        task_default_judge=names_no_judge_selector(kwargs.get("env")),
    )
    kwargs["credential_id"] = None
    kwargs["quality_credential_id"] = quality_credential_id
    # Filled before the replay check below, which reads the oracle's stored rows.
    kwargs["env"] = with_default_judge_effort(kwargs.get("env"))
    subject = _GateSubject(
        task_id=None,
        draft_revision_id=revision.revision_id,
        digest=revision.harbor_digest,
        archive_digest=revision.manifest_digest,
        org=draft.org,
        name=draft.name,
        contributor_id=draft.contributor_id,
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=draft.forked_from_digest,
        base_task_id=draft.base_task_id,
    )
    active_quality = await session.scalar(
        sa.select(DraftQualityCheckRun)
        .join(JobSubmission, JobSubmission.job_id == DraftQualityCheckRun.job_id)
        .where(
            DraftQualityCheckRun.revision_id == revision.revision_id,
            JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
    )
    if active_quality is not None:
        quality_job = await session.get(JobSubmission, active_quality.job_id)
        oracle_job = await session.get(
            JobSubmission, active_quality.predecessor_oracle_job_id
        )
        oracle_run = await session.get(
            ValidityGateRun, active_quality.predecessor_oracle_job_id
        )
        if quality_job is None or oracle_job is None or oracle_run is None:
            raise GateRunRefused("active quality check lost its gate jobs")
        requested_bindings: dict[CredentialRole, UUID] = {}
        if judge_credential_id := kwargs.get("judge_credential_id"):
            requested_bindings[CredentialRole.JUDGE] = judge_credential_id
        active_bindings = {
            binding.role: binding.credential_id for binding in oracle_job.credentials
        }
        legacy_quality_id = active_bindings.pop(CredentialRole.AGENT, None)
        requested_env = kwargs.get("env") or {}
        active_env = {row.name: row.value for row in oracle_job.env}
        if (
            oracle_job.submitted_by != principal.user_id
            or active_bindings != requested_bindings
            or legacy_quality_id not in (None, oracle_run.quality_credential_id)
            or active_env != requested_env
            or oracle_job.environment != kwargs.get("environment", "docker")
            or (oracle_job.estimated_usd or 0.0) != kwargs.get("estimated_usd", 0.0)
            or (oracle_run.quality_estimated_usd or 0.0)
            != kwargs.get("quality_estimated_usd", 0.0)
            or oracle_run.quality_credential_id != quality_credential_id
        ):
            raise GateRunRefused("active draft gate has incompatible intent")
        return GateEnqueueResult(job=quality_job, created=False)
    return await enqueue_gate_run_idempotent(
        session,
        subject,
        submitted_by=principal.user_id,
        **kwargs,
    )


async def gate_requires_judge(
    storage: ObjectStorage | Callable[[], ObjectStorage],
    archive_digest: str | None,
    *,
    env: Mapping[str, str] | None,
    judge_credential_id: UUID | None,
) -> bool:
    """Read `task.toml` only when no judge is given to see if the gate needs one;
    accepts a lazy storage factory so explicit-judge CLI runs skip client setup."""
    if judge_credential_id is not None or not names_no_judge_selector(env):
        return False
    resolved = storage() if callable(storage) else storage
    return await read_task_requires_judge(resolved, archive_digest)


async def enqueue_gate_run_idempotent(
    session: AsyncSession,
    task: Task | _GateSubject,
    *,
    meter: CostMeter,
    submitted_by: str | None = None,
    estimated_usd: float = 0.0,
    quality_estimated_usd: float | None = None,
    quality_credential_id: UUID | None = None,
    environment: str = "docker",
    max_attempts: int = 3,
    rung: GateRung = GateRung.NOP,
    credential_id: UUID | None = None,
    judge_credential_id: UUID | None = None,
    env: dict[str, str] | None = None,
    oracle_authorized: bool = True,
    predecessor_job_id: UUID | None = None,
    requires_judge: bool = False,
) -> GateEnqueueResult:
    """Queue one rung of the gate ladder for one task version.

    Defaults to `nop`, which is the entry point: a caller asking for "a gate
    run" is asking for the ladder, and the ladder starts free. The oracle rung
    is normally queued by `record_gate_result` once nop has come back clean;
    an explicitly paid batch may also resume a previously completed nop rung.

    **The ceiling is checked against the whole ladder, not this rung.** The
    estimate passed here is what the gate costs if it runs to completion, and
    refusing on that is the honest pre-flight: starting a ladder the caller
    cannot afford to finish buys a half-gated task and a refusal later, when
    nobody is watching. The oracle rung re-checks at chain time, because the
    balance can move in between.

    The refusal is here rather than in the worker loop for the same reason it is
    in `JobService.submit`: it has to reach the person who asked, and refusing at
    dequeue time tells them minutes later, after they have walked away.
    `SpendRefused` propagates.

    The bundle is *not* materialised here. The path is deterministic from the
    archive digest, so the config is complete at enqueue time, and the worker
    rebuilds the bytes at claim time -- which is the right side of the seam:
    the process that runs Harbor is the one that has to have Harbor's inputs on
    a filesystem it can see.

    **Gate jobs bind only the judge.** The quality credential remains on the
    gate run until the check child exists.

    `env` matters more here than anywhere else. The oracle rung is the one
    that actually invokes the judge, so `REWARDKIT_JUDGE=codex` -- the selector
    that says *which* judge to run with the credential -- is a gate concern
    first and a plain-run concern second. Omitting it from this verb while
    `job-submit` had it would have made the gate the one path that could
    authenticate a judge nobody asked for.

    Selection needs no secret store: it reads rows and derives health, and the
    plaintext is not touched until the worker launches. A run with no bound
    credential has unknown attribution; it must not be described as platform
    spend unless a real platform provider supplied it.
    """
    if isinstance(task, Task):
        locked_task = (
            await session.execute(
                sa.select(Task).where(Task.task_id == task.task_id).with_for_update()
            )
        ).scalar_one_or_none()
        if locked_task is None:
            raise GateRunRefused("task no longer exists")
        task = _GateSubject(
            task_id=locked_task.task_id,
            draft_revision_id=None,
            digest=locked_task.digest,
            archive_digest=locked_task.archive_digest or "",
            org=locked_task.org,
            name=locked_task.name,
            contributor_id=locked_task.contributor_id,
            state=locked_task.state,
            visibility=locked_task.visibility,
            forked_from_digest=locked_task.forked_from_digest,
        )
    if not task.archive_digest:
        raise GateRunRefused(
            "gate subject has no storage digest; there is no bundle to gate"
        )

    predecessor_replay: tuple[JobSubmission, ValidityGateRun] | None = None
    if predecessor_job_id is not None:
        if rung is not GateRung.ORACLE:
            raise GateRunRefused("only an oracle rung may name a predecessor job")
        predecessor_run = await session.get(ValidityGateRun, predecessor_job_id)
        if (
            predecessor_run is None
            or not _run_matches_subject(predecessor_run, task)
            or predecessor_run.rung is not GateRung.NOP
        ):
            raise GateRunRefused(
                "oracle predecessor must be this task's recorded nop rung"
            )
        replay_row = (
            await session.execute(
                sa.select(JobSubmission, ValidityGateRun)
                .join(
                    ValidityGateRun,
                    ValidityGateRun.job_id == JobSubmission.job_id,
                )
                .where(ValidityGateRun.predecessor_job_id == predecessor_job_id)
            )
        ).one_or_none()
        if replay_row is not None:
            predecessor_replay = (replay_row[0], replay_row[1])

    active_query = (
        sa.select(JobSubmission, ValidityGateRun)
        .join(ValidityGateRun, ValidityGateRun.job_id == JobSubmission.job_id)
        .where(
            ValidityGateRun.task_id.is_not_distinct_from(task.task_id),
            ValidityGateRun.draft_revision_id.is_not_distinct_from(
                task.draft_revision_id
            ),
            JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
        .order_by(JobSubmission.submitted_at.desc())
    )
    if predecessor_job_id is not None:
        active_query = active_query.where(JobSubmission.job_id != predecessor_job_id)
    active = list((await session.execute(active_query)).all())
    try:
        env_rows = build_job_env(with_default_judge_effort(env))
    except JobEnvRefused as exc:
        raise GateRunRefused(str(exc)) from exc
    # Review finding (PR 5095, reject before task-row lock) declined: every other
    # gate check (missing task/archive, env, credentials) runs under this lock, so
    # keeping judge refusal beside `build_job_env` preserves error precedence.
    if refusal := missing_launch_judge_refusal(
        requires_judge=requires_judge,
        env={row.name: row.value for row in env_rows},
        has_judge_credential=judge_credential_id is not None,
        subject_label=(
            f"Task: {task.org}/{task.name}."
            if task.task_id is not None
            else f"Draft revision: {task.draft_revision_id} of {task.org}."
        ),
    ):
        raise GateRunRefused(refusal)

    bindings: dict[CredentialRole, UUID] = {}
    if submitted_by is None and (
        credential_id or judge_credential_id or quality_credential_id
    ):
        raise GateRunRefused(
            "a gate run naming a credential must name a submitter to scope it to"
        )
    task_default_judge = names_no_judge_selector(env)
    if submitted_by is not None:
        if credential_id is not None:
            await assert_usable_for_run(
                session, credential_id=credential_id, user_id=submitted_by
            )
        if quality_credential_id is not None:
            quality_credential_id = await quality_check_credential_id(
                session,
                user_id=submitted_by,
                credential_id=quality_credential_id,
                judge_credential_id=judge_credential_id,
                task_default_judge=task_default_judge,
            )
        if judge_credential_id is not None:
            judge = await assert_usable_for_run(
                session,
                credential_id=judge_credential_id,
                user_id=submitted_by,
                role=CredentialRole.JUDGE,
                task_default_judge=task_default_judge,
            )
            judge_selector = next(
                (row.value for row in env_rows if row.name == "REWARDKIT_JUDGE"), None
            )
            if refusal := raw_judge_credential_refusal(
                judge,
                judge_selector,
                admitted=await _gate_subject_admits_raw_judge(
                    session, task, submitted_by
                ),
            ):
                raise GateRunRefused(refusal)
            bindings[CredentialRole.JUDGE] = judge.credential_id

    requested_env = {row.name: row.value for row in env_rows}
    candidates = ([predecessor_replay] if predecessor_replay is not None else []) + [
        candidate
        for candidate in active
        if predecessor_replay is None
        or candidate[0].job_id != predecessor_replay[0].job_id
    ]
    for active_job, active_run in candidates:
        recovering_oracle = rung is GateRung.NOP and active_run.rung is GateRung.ORACLE
        differences: list[str] = []
        if active_run.rung is not rung and not recovering_oracle:
            differences.append("rung")
        if active_run.oracle_authorized != oracle_authorized and not recovering_oracle:
            differences.append("oracle_authorized")
        if active_job.submitted_by != submitted_by:
            differences.append("submitted_by")
        if active_job.environment != environment:
            differences.append("environment")
        if (active_job.estimated_usd or 0.0) != estimated_usd:
            differences.append("estimated_usd")
        if active_run.quality_estimated_usd != quality_estimated_usd:
            differences.append("quality_estimated_usd")
        if active_run.quality_credential_id != quality_credential_id:
            differences.append("quality_credential_id")
        if active_job.max_attempts != max_attempts:
            differences.append("max_attempts")
        if (
            active_run.predecessor_job_id != predecessor_job_id
            and not recovering_oracle
        ):
            differences.append("predecessor_job_id")
        active_bindings = {
            binding.role: binding.credential_id for binding in active_job.credentials
        }
        legacy_quality_id = active_bindings.pop(CredentialRole.AGENT, None)
        if active_bindings != bindings:
            differences.append("credential_ids")
        if legacy_quality_id not in (None, active_run.quality_credential_id):
            differences.append("legacy_quality_credential_id")
        active_env = {row.name: row.value for row in active_job.env}
        if active_env != requested_env:
            differences.append("env")
        if not differences:
            return GateEnqueueResult(job=active_job, created=False)
        raise GateRunRefused(
            f"active gate job {active_job.job_id} has incompatible intent: "
            + ", ".join(differences)
        )

    await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=estimated_usd)
    if predecessor_job_id is None:
        organization_id = await admit_launch(session, user_id=submitted_by)
    else:
        # A chained rung is accepted work: not gated, and filed under its nop's payer.
        predecessor = await session.get_one(JobSubmission, predecessor_job_id)
        organization_id = predecessor.organization_id

    job = JobSubmission(
        credentials=[
            JobCredential(role=role, credential_id=bound)
            for role, bound in bindings.items()
        ],
        env=env_rows,
        kind=GATE_KIND,
        submitted_by=submitted_by,
        organization_id=organization_id,
        status=RunStatus.PENDING,
        environment=environment,
        harbor_job_config=gate_job_config(task_reference(task.archive_digest), rung),
        estimated_usd=estimated_usd,
        max_attempts=max_attempts,
    )
    session.add(job)
    await session.flush()

    session.add(
        ValidityGateRun(
            job_id=job.job_id,
            task_id=task.task_id,
            draft_revision_id=task.draft_revision_id,
            digest=task.digest,
            quality_estimated_usd=quality_estimated_usd,
            quality_credential_id=quality_credential_id,
            rung=rung,
            oracle_authorized=oracle_authorized,
            predecessor_job_id=predecessor_job_id,
        )
    )
    await session.flush()
    logger.info(
        "queued %s rung %s for gate subject %s",
        rung.value,
        job.job_id,
        task.task_id or task.draft_revision_id,
    )
    return GateEnqueueResult(job=job, created=True)


async def enqueue_gate_run(
    session: AsyncSession,
    task: Task,
    **kwargs: Any,
) -> JobSubmission:
    """Compatibility wrapper for callers that only need the queue row."""
    return (await enqueue_gate_run_idempotent(session, task, **kwargs)).job


async def prepare_gate_run(
    session: AsyncSession,
    job: JobSubmission,
    *,
    storage: ObjectStorage,
    bundle_root: Path,
    task_bundle_root: Path | None = None,
) -> Path:
    """Prepare the gate's pinned task for the runner and check draft identity."""
    remote = job.environment in REMOTE_PHASE_LANES
    quality = await session.get(DraftQualityCheckRun, job.job_id)
    if quality is not None:
        if remote:
            raise GateRunRefused(
                f"draft quality checks run on a local lane, not {job.environment}"
            )
        from ge_api.services.draft_quality import prepare_draft_quality_check

        return await prepare_draft_quality_check(
            session, job, storage=storage, bundle_root=bundle_root
        )
    run = await session.get(ValidityGateRun, job.job_id)
    if run is None:
        raise GateRunRefused(f"job {job.job_id} has no gate subject recorded")
    draft: TaskDraft | None = None
    reference = job.harbor_job_config["tasks"][0]["path"]
    if run.task_id is not None:
        task = await session.get(Task, run.task_id)
        if task is None or not task.archive_digest:
            raise GateRunRefused(f"gate run {job.job_id} names a task with no bundle")
        # A fork Update may since have stored the task's modes onto another manifest;
        # the job runs the one it pinned at enqueue.
        storage_digest = task_reference_digest(reference) or task.archive_digest
    else:
        revision = await session.get(DraftRevision, run.draft_revision_id)
        if revision is None:
            raise GateRunRefused(
                f"gate run {job.job_id} names a missing draft revision"
            )
        draft = await session.get(TaskDraft, revision.draft_id)
        if draft is None:
            raise GateRunRefused(
                f"gate run {job.job_id} names a draft revision with no draft"
            )
        storage_digest = revision.manifest_digest

    target = resolve_task_path(
        reference, bundle_root, task_bundle_root=task_bundle_root
    )
    if remote:
        # The Batch runner materialises its own copy from the digest; the
        # control plane checks identity from the manifest and writes nothing.
        try:
            async with parse_view(storage, storage_digest) as opened:
                await asyncio.to_thread(_check_draft_identity, opened.root, run, draft)
        except (CorruptBundleObject, LegacyTarballBundle) as exc:
            raise GateRunRefused(str(exc)) from exc
        return target
    materialised = await materialise_bundle(storage, storage_digest, target.parent)
    await asyncio.to_thread(_check_draft_identity, materialised, run, draft)
    return materialised


def _check_draft_identity(
    root: TaskPath, run: ValidityGateRun, draft: TaskDraft | None
) -> None:
    """A draft gate grades only the revision it recorded: same Harbor digest,
    same task identity."""
    if draft is None:
        return
    actual = harbor_content_digest(root)
    if actual != run.digest:
        raise GateRunRefused(
            f"draft gate materialised digest {actual}, expected {run.digest}"
        )
    metadata = parse_bundle(root)
    if (metadata.org, metadata.name) != (draft.org, draft.name):
        raise GateRunRefused("draft gate materialised task identity changed")


@dataclass(slots=True)
class RungResult:
    """One rung of the gate, read back off the trials the run produced."""

    reward: float | None = None
    exceptions: int | None = None
    #: Only when the rung voided: the code and message behind it. Recorded on
    #: the gate row only when *no* rung ran at all, since `gate_error` is the
    #: harness-level failure column and a rung that threw is an exception count.
    error: GateError | None = None
    detail: str | None = None
    #: The exact trial selected by `_read_rungs`. A job can contain a Harbor
    #: retry for the same agent; eligibility must stand on the result that
    #: actually supplied the recorded score, not every sibling trial.
    trial_id: UUID | None = None


GateProjection = ValidityGateResult | DraftRevisionGateResult


async def _locked_run_subject(
    session: AsyncSession, run: ValidityGateRun
) -> _GateSubject:
    if run.task_id is not None:
        task = await session.scalar(
            sa.select(Task)
            .where(Task.task_id == run.task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task is None or not task.archive_digest:
            raise GateRunRefused(f"gate run {run.job_id} names a task with no bundle")
        subject = _GateSubject(
            task_id=task.task_id,
            draft_revision_id=None,
            digest=task.digest,
            archive_digest=task.archive_digest,
            org=task.org,
            name=task.name,
            contributor_id=task.contributor_id,
            state=task.state,
            visibility=task.visibility,
            forked_from_digest=task.forked_from_digest,
        )
    else:
        revision = await session.scalar(
            sa.select(DraftRevision)
            .where(DraftRevision.revision_id == run.draft_revision_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if revision is None:
            raise GateRunRefused(
                f"gate run {run.job_id} names a missing draft revision"
            )
        draft = await session.get(TaskDraft, revision.draft_id)
        if draft is None:
            raise GateRunRefused(
                f"gate run {run.job_id} names a draft revision with no draft"
            )
        subject = _GateSubject(
            task_id=None,
            draft_revision_id=revision.revision_id,
            digest=revision.harbor_digest,
            archive_digest=revision.manifest_digest,
            org=draft.org,
            name=draft.name,
            contributor_id=draft.contributor_id,
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
            forked_from_digest=draft.forked_from_digest,
            base_task_id=draft.base_task_id,
        )
    if subject.digest != run.digest:
        raise GateRunRefused(
            f"gate run {run.job_id} was aimed at digest {run.digest}, "
            f"but its subject now reads {subject.digest}"
        )
    return subject


async def _gate_projection(
    session: AsyncSession, subject: _GateSubject
) -> GateProjection | None:
    if subject.task_id is not None:
        return await session.get(ValidityGateResult, subject.task_id)
    assert subject.draft_revision_id is not None
    return await session.get(DraftRevisionGateResult, subject.draft_revision_id)


async def record_gate_result(
    session: AsyncSession,
    job_id: UUID,
    *,
    run_status: RunStatus,
    run_error: str | None = None,
    meter: CostMeter | None = None,
) -> GateProjection | None:
    """Write what one finished rung proved, and climb the ladder if it earned it.

    Reads the trials the job already ingested rather than re-parsing Harbor's
    output: `ingest_job_result` has written `trials` and `trial_rewards` by the
    time this runs, and reading them back means the numbers in
    `validity_gate_results` are the same numbers a diagnostic view sees. Two
    readers of one Harbor result is how the gate and the trial list start
    disagreeing about what a task scored.

    **This writes one rung's columns, never both.** The rungs arrive in separate
    jobs, minutes apart, so writing the pair would have the oracle job blank the
    nop result it was queued because of.

    **A fresh `nop` clears the oracle columns.** Starting a new ladder
    invalidates the previous verdict: without this, a task that has begun
    failing nop would still show last week's `oracle_reward = 1.0` beside it,
    which is a passing number attached to a task we just disqualified.

    **`checked_at` marks a verdict, not activity.** A clean nop with oracle
    queued or deliberately awaiting later authorization leaves it NULL, so
    009's read model reports `not_run` -- which is true, the gate has not
    finished -- instead of `oracle_below_one`, a claim about an oracle run that
    has not happened. The latter state is resumable by a paid batch.

    **Which of the five checks this makes live.** Two directly -- `nop_reward`
    and `oracle_reward`, plus the exception counts 009 added; `canary_present`
    and `schema_valid` were already answered at ingest by `_write_gate`. The
    fifth, `quality_check_passed`, is written by the check rung this function
    chains (`record_draft_quality_result`), which is what finally makes the
    generated `passed` column reachable on a task.

    Returns None when the job is not a gate run.
    """
    from ge_api.services.draft_quality import record_draft_quality_result

    quality_gate = await record_draft_quality_result(
        session,
        job_id,
        run_status=run_status,
        run_error=run_error,
    )
    if quality_gate is not None:
        return quality_gate
    run = await session.get(ValidityGateRun, job_id)
    if run is None:
        return None

    job = await session.get(JobSubmission, job_id)
    subject = await _locked_run_subject(session, run)

    await session.refresh(run, attribute_names=["result_recorded_at"])
    if run.result_recorded_at is not None:
        return await _gate_projection(session, subject)

    # A terminal job is at-least-once work. Once its exact rung identity is in
    # immutable history, a delayed replay must not rewrite the mutable current
    # gate projection -- especially after a newer re-gate has completed.
    recorded_history_id = await session.scalar(
        sa.select(GateHistoryRung.history_id)
        .join(GateHistory, GateHistory.history_id == GateHistoryRung.history_id)
        .where(
            GateHistoryRung.job_id == job_id,
            GateHistory.task_id.is_not_distinct_from(run.task_id),
            GateHistory.draft_revision_id.is_not_distinct_from(run.draft_revision_id),
            GateHistory.digest == run.digest,
        )
    )
    if recorded_history_id is not None:
        run.result_recorded_at = datetime.now(UTC)
        await session.flush()
        return await _gate_projection(session, subject)

    # A pre-ladder row (`rung` NULL) carried both agents in one job. Read it the
    # way it was written rather than guessing a rung for it.
    rungs, finished_at = await _read_rungs(session, job_id)
    ran = [r for r in (run.rung,) if r is not None] or list(GateRung)

    values: dict[str, Any] = {}
    for rung in ran:
        result = rungs[rung.value]
        values[f"{rung.value}_reward"] = result.reward
        values[f"{rung.value}_exceptions"] = result.exceptions

    # Whether this ladder will produce its own check verdict. A ladder that
    # will must clear the old one first: leaving it standing would let the
    # window between the oracle answering and the check answering read as a
    # pass on evidence from a previous run. A ladder that will *not* leaves it
    # untouched -- the check judges the bundle's authoring, this row is keyed
    # by digest, and `_locked_run_subject` refuses outright if the digest
    # moved, so an unbudgeted re-gate of the same bytes has no reason to throw
    # away an answer that still describes them.
    clears_check = (
        subject.draft_revision_id is not None or run.quality_estimated_usd is not None
    )

    if run.rung is GateRung.NOP:
        # New ladder: the old oracle answer described bytes this run is
        # re-judging, so it stops being an answer.
        values["oracle_reward"] = None
        values["oracle_exceptions"] = None
        if clears_check:
            values["quality_check_passed"] = False
        if subject.draft_revision_id is not None:
            # Neither check job, the ladder's or a Harbor run's, names the new verdict.
            values["quality_check_job_id"] = None
            values["harbor_checks_job_id"] = None
    elif run.rung is None and await session.get(HarborCheckRun, job_id) is not None:
        # A Harbor-checks run re-judges the check: the last verdict must not seal this
        # run, and `record_harbor_checks` writes the new one in this transaction.
        values["quality_check_passed"] = False
        if subject.draft_revision_id is not None:
            # Nor may a ladder's earlier check job stay named beside the new verdict.
            values["quality_check_job_id"] = None

    gate_error, gate_error_detail = _rung_failure(rungs, ran, run_status, run_error)
    earned_oracle = _should_climb(run.rung, rungs, gate_error)
    # Meter/job folded in: chain-but-never-enqueue left checked_at NULL
    # forever -- a phantom pending gate (Devin, PR 102).
    chain = (
        run.oracle_authorized
        and earned_oracle
        and meter is not None
        and job is not None
    )
    resumable = earned_oracle and not run.oracle_authorized
    quality_chain = False
    quality_job_id: UUID | None = None

    if chain and meter is not None and job is not None:
        try:
            oracle = await _enqueue_oracle_rung(session, run, subject, job, meter=meter)
            terminal_statuses = (
                RunStatus.SUCCEEDED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            )
            if not oracle.created and (
                oracle.job.status in terminal_statuses
                or oracle.job.terminal_status in terminal_statuses
            ):
                # This exact nop already authorized and completed its one paid
                # rung. Replaying nop terminal bookkeeping is a task-level
                # no-op too: clearing oracle fields here would regress a final
                # verdict back to an in-progress ladder.
                completed_gate = await _gate_projection(session, subject)
                if completed_gate is None:
                    raise GateRunRefused(
                        "completed oracle rung has no recorded gate result"
                    )
                run.result_recorded_at = datetime.now(UTC)
                await session.flush()
                return completed_gate
        except SpendRefused as exc:
            # The ladder stops here and says why. A gate that ran out of budget
            # halfway is void -- it could not answer -- rather than pending
            # forever with nobody watching for the top-up.
            chain = False
            gate_error = GateError.HARNESS_ERROR
            gate_error_detail = f"oracle rung refused: {exc}"[:2000]
        except (
            CredentialSelectionAmbiguous,
            CredentialRolesConflict,
            CredentialNotFound,
            CredentialForbidden,
            CredentialUnusable,
            # `GateRunRefused` too: the oracle rung now carries the nop rung's
            # `job_env`, and `build_job_env` validates against the *live*
            # surface and shape set. A row that was legal when the nop rung was
            # queued becomes illegal the day a provider variable is added --
            # and uncaught, that refusal rolls back the nop rung's ingest and
            # re-polls into the same crash forever.
            GateRunRefused,
        ) as exc:
            # **This runs inside `JobService.poll`.** Uncaught, a credential
            # failure while chaining the oracle rung propagated out of
            # `record_gate_result`, rolled back the scope that had just
            # ingested the nop rung's results, and left the job to be re-polled
            # into the identical crash forever -- a poison pill that costs the
            # ingest every cycle. Treated exactly like the budget refusal: the
            # ladder stops, the gate is void, and the reason is recorded where
            # a contributor reads it.
            chain = False
            gate_error = GateError.HARNESS_ERROR
            gate_error_detail = f"oracle rung has no usable credential: {exc}"[:2000]

    if _should_check(run, rungs, gate_error) and meter is not None and job is not None:
        try:
            from ge_api.services.draft_quality import enqueue_draft_quality_check

            quality = await enqueue_draft_quality_check(session, run, job, meter=meter)
            quality_chain = True
            quality_job_id = quality.job.job_id
        except (SpendRefused, GateRunRefused) as exc:
            gate_error = GateError.HARNESS_ERROR
            gate_error_detail = f"quality check refused: {exc}"[:2000]

    values["gate_error"] = gate_error
    values["gate_error_detail"] = gate_error_detail
    values["evidence_history_id"] = None
    if run.rung is GateRung.ORACLE and clears_check:
        # The check child this rung just queued is the one that will answer;
        # until it does, the row must not carry the previous answer.
        values["quality_check_passed"] = False
        if subject.draft_revision_id is not None:
            values["quality_check_job_id"] = quality_job_id
    # The time the evidence was produced, not the time it was written, so
    # re-recording one job is a no-op rather than a row whose only change is a
    # clock reading -- which is what "idempotent" has to mean for an
    # at-least-once queue. NULL while the ladder is still climbing.
    values["checked_at"] = None if chain or resumable or quality_chain else finished_at

    projection_type = (
        ValidityGateResult if subject.task_id is not None else DraftRevisionGateResult
    )
    projection_id: dict[str, UUID]
    if subject.task_id is not None:
        projection_id = {"task_id": subject.task_id}
    else:
        assert subject.draft_revision_id is not None
        projection_id = {"revision_id": subject.draft_revision_id}
    conflict_column = (
        ValidityGateResult.task_id
        if subject.task_id is not None
        else DraftRevisionGateResult.revision_id
    )
    await session.execute(
        pg_insert(projection_type)
        .values(
            **projection_id,
            digest=subject.digest,
            canary_present=False,
            schema_valid=False,
            **values,
        )
        # `_write_gate` wrote this row at ingest, so the conflict branch is the
        # real one; the insert branch only covers a task indexed before the gate
        # row existed. Either way `task_id` is the primary key, which is what
        # makes "re-gating an unchanged digest updates the existing row" a
        # property of the schema rather than of this function.
        .on_conflict_do_update(index_elements=[conflict_column], set_=values)
    )
    await session.flush()

    gate = await _gate_projection(session, subject)
    if gate is not None:
        await session.refresh(gate)
        history_id = await _record_passing_gate_history(session, gate, run, rungs)
        if history_id is not None:
            gate.evidence_history_id = history_id
            await session.flush()
        logger.info(
            "gate %s rung %s wrote task %s: nop=%s oracle=%s outcome=%s%s",
            run.rung.value if run.rung else "both",
            job_id,
            subject.task_id or subject.draft_revision_id,
            gate.nop_reward,
            gate.oracle_reward,
            gate.outcome.value,
            " (oracle queued)" if chain else "",
        )
    run.result_recorded_at = datetime.now(UTC)
    await session.flush()
    return gate


def _should_climb(
    rung: GateRung | None,
    rungs: dict[str, RungResult],
    gate_error: GateError | None,
) -> bool:
    """Whether this rung earned the next one.

    Only a `nop` that actually answered, and answered `0.0`, does. A nop that
    voided has told us nothing about whether the task is in order, and a nop
    that scored above zero has told us it is not -- in both cases the paid rung
    would be spending money to grade a task we cannot or should not grade
    (SPEC 3.4).
    """
    if rung is not GateRung.NOP or gate_error is not None:
        return False
    nop = rungs[GateRung.NOP.value]
    return nop.exceptions == 0 and nop.reward == RUNG_TARGETS[GateRung.NOP]


def _should_check(
    run: ValidityGateRun,
    rungs: dict[str, RungResult],
    gate_error: GateError | None,
) -> bool:
    """Whether this oracle rung earned the check rung above it.

    The same shape as `_should_climb` one rung up, and for the same reason: the
    check rung runs a real agent, so it is only spent behind evidence that the
    rung below it answered cleanly.

    **`quality_estimated_usd` is the authorization, not a price hint.** A gate
    queued without one is a ladder nobody budgeted a check for -- the CLI's
    corpus sweep, or any caller written before the check rung existed. Those
    ladders end at oracle exactly as they did, with `quality_check_passed`
    false and the outcome honestly reading `checks_failed`; the check simply
    has not run. Deriving it from the budget rather than a second flag means
    the caller that pays is the caller that authorizes, and there is no way to
    set one without the other (ticket 135; the draft path refuses instead,
    because for a draft an unbudgeted gate is a contract violation rather than
    a legacy sweep).
    """
    if run.rung is not GateRung.ORACLE or gate_error is not None:
        return False
    if run.task_id is not None and run.quality_estimated_usd is None:
        return False
    oracle = rungs[GateRung.ORACLE.value]
    return oracle.exceptions == 0 and oracle.reward == RUNG_TARGETS[GateRung.ORACLE]


async def _enqueue_oracle_rung(
    session: AsyncSession,
    run: ValidityGateRun,
    task: _GateSubject,
    nop_job: JobSubmission,
    *,
    meter: CostMeter,
) -> GateEnqueueResult:
    """Queue the paid rung behind a clean nop, from the nop job's own submitter,
    environment and task; the ceiling is checked again because a balance moves."""
    return await enqueue_gate_run_idempotent(
        session,
        task,
        meter=meter,
        submitted_by=nop_job.submitted_by,
        estimated_usd=nop_job.estimated_usd or 0.0,
        quality_estimated_usd=run.quality_estimated_usd,
        quality_credential_id=run.quality_credential_id,
        environment=nop_job.environment,
        max_attempts=nop_job.max_attempts,
        rung=GateRung.ORACLE,
        # Spendless rungs bind only the judge. The quality credential remains
        # on `ValidityGateRun` until the check child exists.
        credential_id=None,
        judge_credential_id=nop_job.credential_for(CredentialRole.JUDGE),
        # Carried too: a ladder whose oracle rung selects a different judge
        # from the one the contributor chose is not the same gate.
        env={row.name: row.value for row in nop_job.env},
        oracle_authorized=True,
        predecessor_job_id=nop_job.job_id,
    )


async def _read_rungs(
    session: AsyncSession, job_id: UUID
) -> tuple[dict[str, RungResult], datetime | None]:
    """Both rungs, from the trials this job ingested."""
    rows = (
        await session.execute(
            sa.select(Trial)
            .where(Trial.job_id == job_id)
            .order_by(Trial.started_at, Trial.finished_at, Trial.trial_id)
        )
    ).scalars()

    by_agent: dict[str, Trial] = {}
    for row in rows:
        if row.agent_name in RUNG_TARGETS:
            # Last write wins: `n_attempts` is 1, so a second trial for one
            # agent means a Harbor-level retry and the later one is the outcome.
            by_agent[row.agent_name] = row

    rungs: dict[str, RungResult] = {}
    finished: list[datetime] = []
    for agent in RUNG_TARGETS:
        trial = by_agent.get(agent)
        if trial is None:
            rungs[agent] = RungResult()  # never ran: NULL, not zero
            continue
        if trial.finished_at is not None:
            finished.append(trial.finished_at)
        rungs[agent] = await _read_rung(session, trial)
        rungs[agent].trial_id = trial.trial_id

    return rungs, max(finished) if finished else None


async def _record_passing_gate_history(
    session: AsyncSession,
    gate: GateProjection,
    run: ValidityGateRun,
    current_rungs: dict[str, RungResult],
) -> UUID | None:
    """Append the exact evidence behind one passing ladder.

    The mutable gate row is a read model. Delivery eligibility needs the two
    immutable jobs and trials that produced that read model, so a later re-gate
    cannot silently change what an already-open submission stood on.

    The two-job ladder and a Harbor-checks run (both rungs in one job, each its own
    trial) are recorded; other pre-ladder rows have no exact relation to prove.
    """
    combined = run.rung is None and (
        await session.get(HarborCheckRun, run.job_id) is not None
    )
    if (
        not gate.passed
        or gate.checked_at is None
        or (
            not combined
            and (run.rung is not GateRung.ORACLE or run.predecessor_job_id is None)
        )
    ):
        return None

    if combined:
        nop_run = run
        nop_rungs = current_rungs
    else:
        assert run.predecessor_job_id is not None
        found = await session.get(ValidityGateRun, run.predecessor_job_id)
        if (
            found is None
            or found.rung is not GateRung.NOP
            or found.task_id != run.task_id
            or found.draft_revision_id != run.draft_revision_id
            or found.digest != run.digest
        ):
            raise GateRunRefused(
                f"oracle gate run {run.job_id} has no exact nop predecessor"
            )
        nop_run = found
        nop_rungs, _ = await _read_rungs(session, nop_run.job_id)
    selected = (
        (nop_run, GateRung.NOP, nop_rungs[GateRung.NOP.value]),
        (run, GateRung.ORACLE, current_rungs[GateRung.ORACLE.value]),
    )
    for selected_run, rung, result in selected:
        expected_reward = RUNG_TARGETS[rung]
        if (
            result.trial_id is None
            or result.exceptions != 0
            or result.reward != expected_reward
        ):
            raise GateRunRefused(
                f"passing gate run {selected_run.job_id} lacks exact "
                f"{rung.value} trial evidence"
            )

    history = GateHistory(
        history_id=uuid4(),
        digest=run.digest,
        task_id=run.task_id,
        draft_revision_id=run.draft_revision_id,
        checked_at=gate.checked_at,
        outcome=gate.outcome,
        canary_present=gate.canary_present,
        schema_valid=gate.schema_valid,
        quality_check_passed=gate.quality_check_passed,
        quality_check_notes=gate.quality_check_notes,
        gate_error=gate.gate_error,
        gate_error_detail=gate.gate_error_detail,
        n_rungs=2,
    )
    session.add(history)
    await session.flush()

    for selected_run, rung, result in selected:
        selected_job = await session.get(JobSubmission, selected_run.job_id)
        selected_trial = await session.get(Trial, result.trial_id)
        if selected_job is None or selected_trial is None:
            raise GateRunRefused(
                f"passing gate run {selected_run.job_id} lost its exact evidence"
            )
        history_rung_id = uuid4()
        session.add(
            GateHistoryRung(
                history_rung_id=history_rung_id,
                history_id=history.history_id,
                rung=rung,
                job_id=selected_run.job_id,
                job_credential_source=selected_job.credential_source,
                trial_credential_source=selected_trial.credential_source,
                reward=result.reward,
                exceptions=result.exceptions,
                n_trials=1,
            )
        )
        session.add(
            GateHistoryTrial(
                history_rung_id=history_rung_id,
                trial_id=result.trial_id,
            )
        )
    await session.flush()
    # The evidence-count/outcome checks are deferred so a parent and its child
    # rows can be inserted together. Force only those checks here: otherwise a
    # malformed snapshot fails at the worker's later outer commit, beyond the
    # bounded terminalization retry/error path that called this function.
    await session.execute(
        sa.text(
            "SET CONSTRAINTS trg_gate_history_complete, "
            "trg_gate_rungs_complete, trg_gate_trials_complete IMMEDIATE"
        )
    )
    await session.execute(
        sa.text(
            "SET CONSTRAINTS trg_gate_history_complete, "
            "trg_gate_rungs_complete, trg_gate_trials_complete DEFERRED"
        )
    )
    return history.history_id


async def _read_rung(session: AsyncSession, trial: Trial) -> RungResult:
    """One rung: its reward, or the reason there is not one.

    Every way a rung produces no trustworthy complete reward is void rather
    than failed (SPEC 5.3a, R9):

    * Harbor recorded an exception on the trial.
    * The trial finished with no rewards at all.
    * The rewards are multi-dimensional with no aggregate, which is an
      authoring defect: there is no single score the gate could judge.

    In every case the reward stays NULL. Writing 0.0 would make a void
    indistinguishable from a task nop legitimately scored zero on, which is the
    exact confusion 009 exists to end.
    """
    if trial.exception_type:
        code, detail = _classify(trial.exception_type, trial)
        return RungResult(exceptions=1, error=code, detail=detail)

    reward_rows = list(
        (
            await session.execute(
                sa.select(TrialReward)
                .where(TrialReward.trial_id == trial.trial_id)
                .order_by(TrialReward.dimension)
            )
        ).scalars()
    )
    errored = [row for row in reward_rows if row.status == RewardStatus.ERRORED.value]
    if errored:
        verifier_errors = [
            row
            for row in errored
            if reward_error_category(row.dimension, row.kind) == "verifier"
        ]
        judge_errors = [
            row
            for row in errored
            if reward_error_category(row.dimension, row.kind) == "judge"
        ]
        aggregate_errors = [
            row
            for row in errored
            if reward_error_category(row.dimension, row.kind) == "aggregate"
        ]
        candidates = (
            verifier_errors if verifier_errors else [*aggregate_errors, *judge_errors]
        )
        headline = next(
            (row for row in candidates if row.dimension == "reward"), candidates[0]
        )
        return RungResult(
            exceptions=1,
            error=(
                GateError.VERIFIER_FAILED
                if verifier_errors or not judge_errors
                else GateError.JUDGE_UNAVAILABLE
            ),
            detail=(
                f"trial {trial.trial_name} dimension {headline.dimension} errored"
                f" after {headline.attempts or 0} attempt(s): {headline.error}"
            ),
        )
    rewards = {row.dimension: row.value for row in reward_rows if row.value is not None}
    if not rewards:
        verifier_present = trial.harbor_payload.get(
            "verifier_result"
        ) is not None or any(
            isinstance(step, dict) and step.get("verifier_result") is not None
            for step in (trial.harbor_payload.get("step_results") or [])
        )
        return RungResult(
            exceptions=1,
            error=(
                GateError.VERIFIER_FAILED
                if verifier_present
                else GateError.REWARD_FILE_MISSING
            ),
            detail=(
                f"trial {trial.trial_name} produced no trustworthy complete reward"
                if verifier_present
                else f"trial {trial.trial_name} produced no reward file"
            ),
        )
    try:
        return RungResult(reward=main_score(rewards), exceptions=0)
    except NoMainScore as exc:
        return RungResult(
            exceptions=1, error=GateError.VERIFIER_FAILED, detail=str(exc)
        )


def _classify(exception_type: str, trial: Trial) -> tuple[GateError, str]:
    """Use the same Harbor exception taxonomy as the local CLI gate."""
    return classify_exception(exception_type), f"{trial.trial_name}: {exception_type}"


def _rung_failure(
    rungs: dict[str, RungResult],
    ran: list[GateRung],
    run_status: RunStatus,
    run_error: str | None,
) -> tuple[GateError | None, str | None]:
    """The `gate_error` code, set whenever a rung that ran could not answer.

    009's nine labels are all *trial-level* causes -- `RewardFileNotFoundError`
    is raised inside a trial, and so are the image, verifier, artifact, and
    judge failures §8.4b names. So the column is not "the job died before
    anything ran"; it is "why the gate has no answer", and leaving it NULL
    whenever a trial row happened to exist would make eight of the nine labels
    unreachable from the only writer that can set them.

    Scoped to the rungs *this job ran*. Under the ladder, a nop job that has not
    yet been followed by oracle must not report the missing oracle as a harness
    failure -- oracle has not failed, it has not been queued yet. `checked_at`
    stays NULL for that state and 009's read model reports `not_run`.

    The exception *counts* say a rung voided; this says what voided it, which
    is the half SPEC 8.4d needs to exclude voids from metrics by cause. First
    non-answering rung wins, in SPEC 3.4's order, because a gate with two
    different failures still only needs the first one fixed.
    """
    for rung in ran:
        result = rungs[rung.value]
        if result.exceptions == 0 and result.reward is not None:
            continue
        if result.error is not None:
            return result.error, result.detail
        # The rung produced no trial at all: Harbor never got that far.
        detail = run_error or (
            f"no {rung.value} trial; harbor run finished {run_status.value}"
        )
        return GateError.HARNESS_ERROR, detail[:2000]
    return None, None
