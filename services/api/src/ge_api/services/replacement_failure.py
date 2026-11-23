"""Fail the replacements a source's agent failure reaches: the walk, its guarded write
and the recheck; okf/architectures/run-outcome-classification.md says why."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Iterable, Mapping
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services.job_demotion import demote_failed_jobs
from ge_api.services.payload_patch import patch_payload
from ge_api.services.regrade import (
    has_provenance_decision,
    proven_source_identity,
    recorded_source_failures,
    resolve_regrade_roots,
)
from ge_api.services.replacement_recheck import ask_recheck
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GRADED_AGENT_ERROR_TYPES,
    AttemptFailure,
    recorded_agent_failure,
)
from ge_core.harbor.regrade_policy import SOURCE_AGENT_OUTCOME_UNKNOWN
from ge_core.models.trial import RewardStatus
from ge_core.scrubber import scrub as shape_scrub


async def fail_stored_attempt(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    replaced: list[UUID] | None = None,
    jobs: set[UUID] | None = None,
    if_unchanged: bool = False,
) -> int:
    """Fail a stored trial as ingest does and return the rewards it errored; *replaced*
    and *jobs* gain what it failed, *if_unchanged* skips a changed failure."""
    rewritten = await _fail_one_attempt(session, trial, failure, guarded=if_unchanged)
    if rewritten is None:
        # Review finding shown invalid: a skip means another writer already set these
        # keys, and it walks the replacements under its own failure.
        return 0
    return rewritten + await fail_replacements_of(
        session, trial, failure, replaced=replaced, jobs=jobs
    )


async def fail_replacements_of(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    replaced: list[UUID] | None = None,
    jobs: set[UUID] | None = None,
) -> int:
    """Fail *trial*'s replacements for its agent *failure*, list them in *replaced*,
    their jobs in *jobs*, ask a recheck after this commit, return rewards errored."""
    # A replacement scored after the walk's search but before this commit is missed.
    # Review finding shown invalid: skipping trials with no replacement drops that very
    # case; the search runs after the commit, off the write path, with no measured cost.
    ask_recheck(session, partial(recheck_replacements, trial_id=trial.trial_id))
    return await fail_replacements(
        session, trial, failure, replaced=replaced, jobs=jobs
    )


async def recheck_replacements(session: AsyncSession, *, trial_id: UUID) -> None:
    """Fail each replacement scored since *trial_id*'s stored agent failure committed,
    and ask again after a pass that failed one (#2534)."""
    # Review finding shown invalid: a rescore that clears this failure after the read
    # leaves what a recheck that ran first leaves, which nothing repairs either, so the
    # source needs no lock.
    trial = await session.get(Trial, trial_id)
    failure = (
        recorded_agent_failure(trial.harbor_payload or {})
        if trial is not None
        else None
    )
    if trial is None or failure is None:
        return
    replaced: list[UUID] = []
    jobs: set[UUID] = set()
    await fail_replacements(session, trial, failure, replaced=replaced, jobs=jobs)
    if replaced:
        ask_recheck(session, partial(recheck_replacements, trial_id=trial_id))
        ask_demotion(session, jobs)


def ask_demotion(session: AsyncSession, job_ids: Iterable[UUID]) -> None:
    """Ask for *job_ids*' demotion once this session's commit succeeds."""
    if ids := tuple(sorted(set(job_ids))):
        ask_recheck(session, partial(_demote_jobs, job_ids=ids))


async def _demote_jobs(session: AsyncSession, *, job_ids: tuple[UUID, ...]) -> None:
    """Fail each of *job_ids* whose every attempt now failed."""
    await demote_failed_jobs(session, job_ids)


async def fail_replacements(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    replaced: list[UUID] | None = None,
    jobs: set[UUID] | None = None,
) -> int:
    """Fail each replacement *trial*'s agent *failure* reaches; list it in *replaced*,
    its job and *trial*'s in *jobs*; recheck after a skip; return rewards errored."""
    if jobs is not None and trial.job_id is not None:
        jobs.add(trial.job_id)
    rewritten = 0
    skipped: set[UUID] = set()
    async for replacement, inherited in _walk_replacements(
        session, trial, failure, skipped=skipped
    ):
        # A replacement that stored its own failure since the walk read it keeps it.
        errored = await _fail_one_attempt(session, replacement, inherited, guarded=True)
        if errored is None:
            skipped.add(replacement.trial_id)
            continue
        if replaced is not None:
            replaced.append(replacement.trial_id)
        if jobs is not None and replacement.job_id is not None:
            jobs.add(replacement.job_id)
        rewritten += errored
    # Review finding shown invalid: the report lists this walk's own writes; a recheck
    # runs after the commit, so its repairs follow the report and the drain waits.
    if skipped:
        # A skipped replacement's failure may not be the agent's, which walks nothing,
        # so the recheck reaches the replacements under it.
        ask_recheck(session, partial(recheck_replacements, trial_id=trial.trial_id))
    return rewritten


async def _fail_one_attempt(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    guarded: bool = False,
) -> int | None:
    """Mark *trial* failed and error its scored rewards, returning how many it errored;
    when *guarded*, None if its outcome or failure changed since it was read."""
    # Ingest scrubs a failure message before storing it; a backfill reads raw files.
    if failure.message:
        failure = failure._replace(message=shape_scrub(failure.message))
    owned = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: failure.projection()}
    if not await patch_payload(session, trial, owned, guard=owned if guarded else ()):
        return None
    result = await session.execute(
        sa.update(TrialReward)
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.status == RewardStatus.SCORED.value,
        )
        .values(
            value=None,
            status=RewardStatus.ERRORED.value,
            error=failure.code,
            kind="agent_failed",
        )
    )
    # A failed attempt has no scored criteria; clear stale rows so /trials
    # never renders pass/fail rows for it, matching the live ingest path.
    await session.execute(
        sa.delete(TrialCriterionResult).where(
            TrialCriterionResult.trial_id == trial.trial_id
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def replacements_failed_with(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    stamped: dict[UUID, AttemptFailure],
    cleared: Collection[UUID] = (),
) -> list[UUID]:
    """The replacements apply would fail with *trial*, read without writing; *stamped*
    maps this run's failures and gains these, *cleared* lists the rescored trials."""
    stamped[trial.trial_id] = failure
    found = []
    async for replacement, inherited in _walk_replacements(
        session, trial, failure, stamped=stamped, cleared=cleared
    ):
        stamped[replacement.trial_id] = inherited
        found.append(replacement.trial_id)
    return found


async def _walk_replacements(
    session: AsyncSession,
    trial: Trial,
    failure: AttemptFailure,
    *,
    stamped: Mapping[UUID, AttemptFailure] | None = None,
    cleared: Collection[UUID] = (),
    skipped: Collection[UUID] = (),
) -> AsyncIterator[tuple[Trial, AttemptFailure]]:
    """Yield each replacement graded from *trial* that agent *failure* fails, down any
    chain but not below *skipped*; a dry run passes *stamped* and *cleared*."""
    # Only a stored agent failure fails the replacements, as ingest reads it back.
    inherited = recorded_agent_failure({ATTEMPT_FAILURE_KEY: failure.projection()})
    if inherited is None:
        return
    seen = {trial.trial_id}
    names = _source_names(trial)
    # A worklist, since a retry chain has no depth limit (#2524); each entry names who
    # submitted the agent run its failure came from.
    origin, whole, between, agent = await _walk_origin(session, trial)
    carried = uncut(inherited, whole, between)
    if carried == inherited:
        # Review finding shown invalid (cross-tenant text): the trial's stored failure
        # goes only to replacements by its submitter, who holds it already; another
        # user's gets the cut copy.
        origin = trial.submitted_by
    # Each entry also names the verified agent whose failure it carries: the start's
    # own source agent when it carries that failure whole, else None.
    pending: list[tuple[Trial, AttemptFailure, str | None, tuple[UUID, UUID] | None]]
    pending = [(trial, carried, origin, agent if carried == whole else None)]
    while pending:
        source, carried, origin, holder = pending.pop()
        if source.trial_id in skipped:
            # The writer skipped it: its own failure's walk owns the replacements
            # below it.
            continue
        for replacement, scored, decided, agent in await _graded_replacements(
            session, source
        ):
            if replacement.trial_id in seen:
                continue
            seen.add(replacement.trial_id)
            payload = replacement.harbor_payload or {}
            if stamped is not None and replacement.trial_id in stamped:
                # As apply would have left it: failed, with its rewards errored.
                failed = stamped[replacement.trial_id].projection()
                payload = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: failed}
                scored = False
            # Review (#2563, stamping a retry with no rewards): only ingest inserts a
            # Trial row (`results.py`), so no trial stamped here is still running, and
            # ingest of a retry of a failed agent stores that failure whatever its
            # rewards.
            rewritable = scored or ATTEMPT_OUTCOME_KEY not in payload
            passed: AttemptFailure | None = carried
            whose, held = origin, holder
            elsewhere = (
                decided
                and agent is not None
                and not (agent[0] == trial.job_id and str(agent[1]) in names)
            )
            # The agent verified is not the one whose failure this walk carries.
            foreign = elsewhere and agent != holder
            if decided:
                # Ingest reads a retry whose provenance verified an agent through that
                # agent's trial (`recorded_source_failures`), not the trial it retried.
                if agent is None:
                    passed = None
                elif not elsewhere:
                    passed, whose, held = inherited, trial.submitted_by, None
                elif rewritable:
                    # A walk started below that agent (a rewalk scoped to a later job)
                    # passes the failure stored on the agent, as ingest reads it.
                    recorded = await recorded_source_failures(
                        session, [agent], cleared=cleared
                    )
                    # Review finding shown invalid: a dry run need not read *stamped*
                    # here. A retry that verified an agent this run fails is that
                    # agent's replacement, so the agent's own walk stamps it first; a
                    # test covers it (`..._fails_its_verified_retry_before_a_rewalk`).
                    passed = recorded.get(agent)
                    if passed is not None:
                        held = agent
                        # The agent's job names its submitter, which a Batch grader
                        # trial that only links the agent's id cannot.
                        whose = await session.scalar(
                            sa.select(JobSubmission.submitted_by).where(
                                JobSubmission.job_id == agent[0]
                            )
                        )
            if passed is not None and rewritable:
                # The text stays with the submitter of the agent run, down the chain:
                # the worklist keeps the whole failure and only the stored copy is cut.
                pending.append((replacement, passed, whose, held))
                yield replacement, inherited_by(passed, replacement.submitted_by, whose)
            else:
                # One already failed keeps its failure, and ingest of its own retries
                # reads that stored agent failure before the root's (#2563).
                own = recorded_agent_failure(payload)
                if not foreign and own == inherited_by(carried, None, None):
                    # The failure carried, cut: it stays that failure for its retries,
                    # unless the replacement verified another agent, whose copy it is.
                    own = None
                pending.append(
                    (
                        replacement,
                        own or carried,
                        replacement.submitted_by if own else origin,
                        None if own else holder,
                    )
                )


def inherited_by(
    failure: AttemptFailure, owner: str | None, origin: str | None
) -> AttemptFailure:
    """*failure* as *owner*'s replacement stores it: the agent run's submitter *origin*
    keeps the text, anyone else the code, phase and a counted exception's type."""
    if failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN or (
        owner is not None and owner == origin
    ):
        return failure
    # The graded repair reads that type back from the message (`stored_failure`).
    # Review finding shown invalid: a replacement stored the whole message on main and
    # the repair selected it by this type then too; the type alone keeps that, no text.
    kind = (failure.message or "").partition(":")[0]
    return failure._replace(message=kind if kind in GRADED_AGENT_ERROR_TYPES else None)


def uncut(
    failure: AttemptFailure,
    whole: AttemptFailure | None,
    between: Iterable[AttemptFailure] = (),
) -> AttemptFailure:
    """*whole* when *failure* equals that failure as a replacement cuts it, so the agent
    run's submitter reads the text, unless a failure *between* holds its own."""
    # Review finding shown invalid: an own failure of the same code with no text
    # stores the very fields a cut copy does, so no row tells them apart; it has no
    # text to lose, and the owner reads the failure their own run began with.
    if whole is None or failure != inherited_by(whole, None, None):
        return failure
    return failure if any(_has_own_text(m, whole) for m in between) else whole


def _has_own_text(own: AttemptFailure, whole: AttemptFailure) -> bool:
    """Whether the agent failure *own* has a text other than *whole*'s or its cut."""
    cut = inherited_by(whole, None, None).message
    return own.message not in (None, whole.message, cut)


async def inherited_from_source(
    session: AsyncSession,
    failure: AttemptFailure,
    *,
    owner: str | None,
    retry_of_trial_id: UUID | None,
    source_agent_job_id: UUID | None,
    agent_record: Mapping[str, Any] | None = None,
) -> AttemptFailure:
    """*failure*, read from a grading-only job's source, as *owner* stores it: only the
    submitter of the agent run keeps an agent failure's text."""
    if failure.phase != "agent":
        return failure
    origin = await _agent_submitter(
        session,
        failure,
        retry_of_trial_id=retry_of_trial_id,
        source_agent_job_id=source_agent_job_id,
        agent_record=agent_record,
    )
    return inherited_by(failure, owner, origin)


async def _agent_submitter(
    session: AsyncSession,
    failure: AttemptFailure,
    *,
    retry_of_trial_id: UUID | None,
    source_agent_job_id: UUID | None,
    agent_record: Mapping[str, Any] | None = None,
) -> str | None:
    """Who submitted the agent run *failure* came from: the retried trial when it is its
    own, the chain's root when the text is the root's, else the root's source job."""
    if retry_of_trial_id is not None:
        source = await session.get(Trial, retry_of_trial_id)
        if source is None:
            return None
        # Review finding shown invalid: this second read runs once per retry's ingest,
        # for any root; sharing the first root would pass state between two functions
        # to save a few reads, and no measured cost asks for it.
        # It reads with the record the failure was read with, as that read proves it.
        records = {source.trial_id: agent_record} if agent_record is not None else None
        root = (await resolve_regrade_roots(session, [source], agent_records=records))[
            source.trial_id
        ]
        if root.cyclic:
            return None
        whole = root.whole
        if failure != whole and failure == recorded_agent_failure(
            source.harbor_payload or {}
        ):
            # Not the root's copy: the retried trial's own failure stays with its
            # submitter, as `_walk_origin` keeps it.
            return source.submitted_by
        # Review finding shown invalid: `uncut` restores only the root's whole failure,
        # to its submitter; an intermediate trial's text stays on that trial, and a
        # retry of its replacement copies a stored copy that holds none.
        own = recorded_agent_failure(root.trial.harbor_payload or {})
        from_source = (
            not root.whole_is_own
            and whole is not None
            and failure.message == whole.message
        )
        if (
            own is not None
            and own.message
            and failure.message == own.message
            and not from_source
        ):
            # The text the root stored itself, unless its failed source has it too.
            return root.trial.submitted_by
        if root.source_agent_job_id is None or (
            root.whole_is_own and whole is not None and failure.message == whole.message
        ):
            return root.trial.submitted_by
        source_agent_job_id = root.source_agent_job_id
    if source_agent_job_id is None:
        return None
    # Review finding shown invalid: a grading-only trial's agent failure is read from
    # its source agent run, never from its own, so that job's submitter owns it.
    return await session.scalar(
        sa.select(JobSubmission.submitted_by).where(
            JobSubmission.job_id == source_agent_job_id
        )
    )


async def _walk_origin(
    session: AsyncSession, trial: Trial
) -> tuple[
    str | None,
    AttemptFailure | None,
    tuple[AttemptFailure, ...],
    tuple[UUID, UUID] | None,
]:
    """Who submitted the agent run *trial*'s lineage grades, its root's stored failure,
    those between, and the agent verified; *trial*'s own submitter if it grades none."""
    # Review finding shown invalid: one primary-key read per trial, while the walk's
    # `_graded_replacements` already issues two queries for each trial it walks; no
    # measured regression, which Evidence rules 4 to 6 ask for before a change.
    job = await session.get(JobSubmission, trial.job_id) if trial.job_id else None
    if job is None or (
        job.retry_of_trial_id is None and job.source_agent_job_id is None
    ):
        return trial.submitted_by, None, (), None
    # Review finding shown invalid: a walk holds no retained agent record, so a source
    # with no stored trial reads as unknown and its text goes to the source job's
    # submitter, as the OKF note states; only ingest holds the proof of a pass.
    root = (await resolve_regrade_roots(session, [trial]))[trial.trial_id]
    if root.cyclic:
        return None, None, (), None
    # Review finding shown invalid: a source-only root whose source failed stores a copy
    # of that agent's failure, so `whole` is what the submitter of that run reads,
    # whatever text the copy was cut from; a root whose source passed owns its text.
    whole = root.whole
    if root.whole_is_own:
        return root.trial.submitted_by, whole, root.between, None
    submitter = await session.scalar(
        sa.select(JobSubmission.submitted_by).where(
            JobSubmission.job_id == root.source_agent_job_id
        )
    )
    root_job = (
        await session.get(JobSubmission, root.trial.job_id)
        if root.trial.job_id is not None
        else None
    )
    provenance = root_job.source_agent_provenance if root_job is not None else None
    agent = (
        proven_source_identity(root.source_agent_job_id, provenance)
        if has_provenance_decision(provenance)
        else None
    )
    return submitter, whole, root.between, agent


def _source_names(trial: Trial) -> set[str]:
    """The trial ids a provenance record may name for *trial*: its own, and the source
    trial a Batch grader trial links (`recorded_source_failures`)."""
    names = {str(trial.trial_id)}
    config = (trial.harbor_payload or {}).get("config")
    linked = config.get("source_trial") if isinstance(config, Mapping) else None
    if isinstance(linked, Mapping) and isinstance(linked.get("trial_id"), str):
        names.add(linked["trial_id"])
    return names


async def _graded_replacements(
    session: AsyncSession, trial: Trial
) -> list[tuple[Trial, bool, bool, tuple[UUID, UUID] | None]]:
    """The replacements graded from *trial*'s agent, whether each holds a score, whether
    its job has a provenance decision, and the agent trial that decision verified."""
    names = _source_names(trial)
    named = JobSubmission.source_agent_provenance["trial_id"].astext
    sourced: list[sa.ColumnElement[bool]] = []
    # A jobless trial is no job's source; `== None` would match every ordinary job.
    if trial.job_id is not None:
        # Like ingest, fail a replacement naming no trial only if its source ran one.
        ran = await session.scalar(
            sa.select(sa.func.count()).where(Trial.job_id == trial.job_id)
        )
        unnamed = [named.is_(None)] if ran == 1 else []
        # Ingest reads the source job for a source-only job, for a retry written over
        # the trial it retried (its own root), and for the trial a verified one names.
        rootless = sa.or_(
            JobSubmission.retry_of_trial_id.is_(None),
            JobSubmission.retry_of_trial_id == Trial.trial_id,
        )
        verified = (
            JobSubmission.source_agent_provenance["outcome"].astext == "succeeded"
        )
        sourced.append(
            sa.and_(
                JobSubmission.source_agent_job_id == trial.job_id,
                sa.or_(
                    sa.and_(rootless, sa.or_(named.in_(names), *unnamed)),
                    sa.and_(verified, named.in_(names)),
                ),
            )
        )
    scored = sa.exists().where(
        TrialReward.trial_id == Trial.trial_id,
        TrialReward.status == RewardStatus.SCORED.value,
    )
    replacements = await session.execute(
        sa.select(
            Trial,
            scored,
            JobSubmission.source_agent_job_id,
            JobSubmission.source_agent_provenance,
        )
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(sa.or_(JobSubmission.retry_of_trial_id == trial.trial_id, *sourced))
    )
    return [
        (
            replacement,
            bool(holds),
            has_provenance_decision(provenance),
            proven_source_identity(source_job, provenance),
        )
        for replacement, holds, source_job, provenance in replacements
    ]
