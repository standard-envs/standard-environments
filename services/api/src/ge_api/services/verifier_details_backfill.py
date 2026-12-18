"""451: store criteria for trials ingested before their grader's format was read."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobSubmission, Task, Trial, TrialCriterionResult
from ge_api.services.attempt_outcome_backfill import (
    ATTESTED_AUTHORITIES,
    _locked_submissions,
    retained_evidence_validator,
)
from ge_api.services.cli_evidence_policy import protected_projection
from ge_api.services.jobs import is_cas_regrade_config
from ge_api.services.replacement_failure import fail_stored_attempt
from ge_api.services.results import (
    _collect_reward_details,
    _task_trees,
    criterion_row_values,
    storable_criterion_rows,
)
from ge_api.services.trial_artifacts import Resolve, ResolvedTrialArtifacts
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    AttemptFailure,
    classify_grader_refusal,
)
from ge_core.harbor.evidence import holds_rewards
from ge_core.harbor.verifier_details import (
    MAX_COMPANION_BYTES,
    MAX_DETAILS_BYTES,
    VERIFIER_DETAIL_FORMATS,
    companion_patterns,
)
from ge_core.models.trial import RewardStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.task_tree import TaskPath, load_manifest_tree

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VerifierDetailsBackfillReport:
    considered: int = 0
    backfilled_trial_ids: list[UUID] = field(default_factory=list)
    #: No retained tree, no storable details, or evidence that no longer attests.
    skipped_trial_ids: list[UUID] = field(default_factory=list)
    #: Raised while being read or written; the run went on to the next trial.
    failed_trial_ids: list[UUID] = field(default_factory=list)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


def _retained_details(
    resolved: ResolvedTrialArtifacts,
    task_bundle_root: Path | None,
    still_attested: Callable[[], bool],
    task_trees: Mapping[str, TaskPath] | None = None,
    task_tree: TaskPath | None = None,
) -> dict[str, object] | None:
    """Details read between two attestations of a tree on this host. Blocking."""
    if not still_attested():
        return None
    details = _collect_reward_details(
        Path(resolved.trial_dir),
        task_bundle_root=task_bundle_root,
        task_trees=task_trees,
        task_tree=task_tree,
    )
    return details if details and still_attested() else None


async def _stored_details(
    resolved: ResolvedTrialArtifacts,
    task_bundle_root: Path | None,
    task_trees: Mapping[str, TaskPath] | None = None,
    task_tree: TaskPath | None = None,
) -> dict[str, object] | None:
    """Details read from a stored tree: only the registered detail files and the
    trial config are fetched, each checked against its content address."""
    assert resolved.tree is not None and resolved.reference is not None
    assert resolved.reference.digest is not None
    trial = resolved.trial_dir.as_posix()
    details = [
        pattern
        for row in VERIFIER_DETAIL_FORMATS
        for pattern in (
            f"{trial}/verifier/{row.filename}",
            f"{trial}/steps/*/verifier/{row.filename}",
        )
    ]
    try:
        view = await load_manifest_tree(
            resolved.tree.storage,
            resolved.reference.digest,
            [f"{trial}/config.json", *details],
            caps=dict.fromkeys(details, MAX_DETAILS_BYTES),
        )
    except (FileNotFoundError, ValueError):  # TooLarge and CorruptObject alike
        return None
    collected = await asyncio.to_thread(
        _collect_reward_details,
        view.root / trial,
        task_bundle_root=task_bundle_root,
        task_trees=task_trees,
        task_tree=task_tree,
    )
    return collected or None


async def _trial_task_tree(
    session: AsyncSession,
    trial: Trial,
    storage: ObjectStorage | None,
) -> TaskPath | None:
    """Read companions by pinned task version, whose archive may have been restored."""
    if storage is None:
        return None
    task = await session.get(Task, trial.task_id) if trial.task_id else None
    if task is None or task.archive_digest is None:
        return None
    patterns = companion_patterns()
    try:
        tree = await load_manifest_tree(
            storage,
            task.archive_digest,
            patterns,
            caps=dict.fromkeys(patterns, MAX_COMPANION_BYTES),
        )
    except (OSError, ValueError):
        return None
    return tree.root


#: The stamps a regrade can carry: ingested before its grader tree was read, and since.
_REGRADE_REASONS = frozenset(
    {"batch_phase_not_succeeded", "batch_regrade_agent_elsewhere"}
)


async def _readable_regrade(session: AsyncSession, trial: Trial) -> bool | None:
    """Whether *trial*'s retained tree is a regrade's; None when its run is protected
    or its evidence unattested, so its details are never read."""
    submission = await session.get(JobSubmission, trial.job_id)
    if submission is not None and protected_projection(submission.harbor_job_config):
        return None  # its stored tree is the private original: never public criteria
    payload = trial.harbor_payload or {}
    regrade = (
        submission is not None
        and is_cas_regrade_config(submission.harbor_job_config)
        and payload.get("_ge_evidence_reason") in _REGRADE_REASONS
        and holds_rewards(payload.get("verifier_result"))
    )
    if (
        payload.get("_ge_evidence_authority") not in ATTESTED_AUTHORITIES
        and not regrade
    ):
        return None
    return regrade


async def _attested_details(
    session: AsyncSession,
    resolve: Resolve,
    trial: Trial,
    *,
    task_bundle_root: Path | None,
    task_storage: ObjectStorage | None = None,
) -> tuple[dict[str, object] | None, Callable[[str], str]] | None:
    """A trial's grader details from its retained tree while it still attests, beside
    its run's scrubber; None for a protected or unattested run or no readable tree."""
    regrade = await _readable_regrade(session, trial)
    if regrade is None:
        return None
    job = await session.get(Job, trial.job_id)
    task_tree = await _trial_task_tree(session, trial, task_storage)
    task_trees = (
        await _task_trees(session, trial.job_id, task_storage)
        if task_tree is None and trial.job_id is not None
        else {}
    )
    resolved = await resolve(trial.trial_id) if job is not None else None
    if job is None or resolved is None:
        return None
    still_attested = retained_evidence_validator(trial, job, resolved, regrade=regrade)
    try:
        details: dict[str, object] | None = None
        if resolved.tree is None:
            details = await asyncio.to_thread(
                _retained_details,
                resolved,
                task_bundle_root,
                still_attested,
                task_trees,
                task_tree,
            )
        elif still_attested():
            details = await _stored_details(
                resolved, task_bundle_root, task_trees, task_tree
            )
        return details, resolved.scrubber
    finally:
        await resolved.aclose()


async def _backfill_one(
    session: AsyncSession,
    resolve: Resolve,
    trial: Trial,
    *,
    task_bundle_root: Path | None,
    dry_run: bool,
    task_storage: ObjectStorage | None = None,
) -> bool:
    """Store one trial's criteria; False when it holds nothing storable."""
    attested = await _attested_details(
        session,
        resolve,
        trial,
        task_bundle_root=task_bundle_root,
        task_storage=task_storage,
    )
    if attested is None:
        return False
    details, scrub = attested
    rows = await storable_criterion_rows(
        session, trial.trial_id, details, scrub=scrub, agent_name=trial.agent_name
    )
    existing = {
        (row.dimension, row.criterion_id): row
        for row in await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    }
    changed = False
    for row in rows:
        previous = existing.get((row.dimension, row.criterion_id))
        if previous is None:
            changed = True
            if not dry_run:
                session.add(
                    TrialCriterionResult(**criterion_row_values(trial.trial_id, row))
                )
        elif previous.score == row.score and previous.error == row.error:
            for field_name in ("description", "reasoning", "raw", "criterion_name"):
                value = getattr(row, field_name)
                if getattr(previous, field_name) is None and value is not None:
                    changed = True
                    if not dry_run:
                        setattr(previous, field_name, value)
    return changed


async def backfill_verifier_details(
    session: AsyncSession,
    resolve: Resolve,
    *,
    task_bundle_root: Path | None,
    job_id: UUID | None = None,
    trial_ids: Sequence[UUID] | None = None,
    limit: int | None = None,
    after: UUID | None = None,
    dry_run: bool = False,
    task_storage: ObjectStorage | None = None,
) -> VerifierDetailsBackfillReport:
    """Add missing criteria and repair missing text on attested, scored trials.
    Commit each trial separately; record failures and continue to the next trial."""
    # A judge-only filter would wrongly exclude programmatic check descriptions.
    # Missing text stays retryable; --after advances past unavailable reports.
    authority = Trial.harbor_payload["_ge_evidence_authority"].astext
    query = (
        sa.select(Trial.trial_id)
        .where(
            sa.or_(
                authority.in_(sorted(ATTESTED_AUTHORITIES)),
                Trial.harbor_payload["_ge_evidence_reason"].astext.in_(
                    sorted(_REGRADE_REASONS)
                ),
            ),
            sa.func.coalesce(Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext, "")
            != "failed",
            sa.or_(
                ~sa.exists().where(TrialCriterionResult.trial_id == Trial.trial_id),
                sa.exists().where(
                    TrialCriterionResult.trial_id == Trial.trial_id,
                    sa.or_(
                        TrialCriterionResult.description.is_(None),
                        sa.and_(
                            TrialCriterionResult.kind.in_(["judge", "llm", "agent"]),
                            TrialCriterionResult.error.is_(None),
                            TrialCriterionResult.reasoning.is_(None),
                        ),
                    ),
                ),
            ),
        )
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if trial_ids is not None:
        query = query.where(Trial.trial_id.in_(trial_ids))
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit + 1)
    trial_ids = list(await session.scalars(query))
    exhausted = limit is None or len(trial_ids) <= limit
    trial_ids = trial_ids if limit is None else trial_ids[:limit]
    backfilled: list[UUID] = []
    skipped: list[UUID] = []
    failed: list[UUID] = []
    stopped_at: UUID | None = None
    for trial_id in trial_ids:
        try:
            # Loaded per trial: a commit or rollback expires what came before it.
            trial = await session.get(Trial, trial_id)
            stored = trial is not None and await _backfill_one(
                session,
                resolve,
                trial,
                task_bundle_root=task_bundle_root,
                dry_run=dry_run,
                task_storage=task_storage,
            )
            await session.commit()
        except Exception:
            logger.exception("verifier details backfill failed for trial %s", trial_id)
            failed.append(trial_id)
            try:
                await session.rollback()
            except Exception:
                # The session itself is gone: stop here and let `--after` resume.
                logger.exception("rollback failed; stopping after trial %s", trial_id)
                stopped_at = trial_id
                break
            continue
        (backfilled if stored else skipped).append(trial_id)
    return VerifierDetailsBackfillReport(
        considered=len(trial_ids),
        backfilled_trial_ids=backfilled,
        skipped_trial_ids=skipped,
        failed_trial_ids=failed,
        last_trial_id=stopped_at or (trial_ids[-1] if trial_ids else None),
        page_exhausted=exhausted and stopped_at is None,
    )


@dataclass(frozen=True, slots=True)
class GraderRefusalBackfillReport:
    """The attempts one grader-refusal pass marks failed (a dry run only names them)
    and the trials it could not read."""

    #: Each refused trial and the failure it gets.
    refused: dict[UUID, AttemptFailure] = field(default_factory=dict)
    #: Grader files unread, or raised while read or written; the run went on.
    failed_trial_ids: list[UUID] = field(default_factory=list)
    #: The jobs of the trials it failed and committed, for `demote_failed_jobs`.
    failed_job_ids: list[UUID] = field(default_factory=list)


async def _unset_outcome(session: AsyncSession, trial_id: UUID) -> Trial | None:
    """The trial re-read under a row lock while its attempt outcome is still unset."""
    return await session.scalar(
        sa.select(Trial)
        .where(
            Trial.trial_id == trial_id,
            ~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY),
        )
        .execution_options(populate_existing=True)
        # Review (PR 1846): FOR NO KEY UPDATE, which any concurrent UPDATE of the row
        # waits on, so an outcome write waits for this commit or is seen here.
        .with_for_update(key_share=True)
    )


@contextlib.asynccontextmanager
async def preview_grader_refusals(
    session: AsyncSession, refused: Mapping[UUID, AttemptFailure]
) -> AsyncIterator[None]:
    """Apply *refused* in a savepoint rolled back when the block ends, so a dry run's
    later passes see the rows as an applied run writes them (review, PR 1846)."""
    if not refused:
        yield
        return
    async with session.begin_nested() as preview:
        # Review (PR 1846): jobs first, as ingest takes them, so ingest never holds a
        # refused trial's job while it waits on a trial this preview holds.
        await _locked_submissions(session, list(refused))
        for trial_id, failure in refused.items():
            locked = await _unset_outcome(session, trial_id)
            if locked is not None:
                await fail_stored_attempt(session, locked, failure)
        await session.flush()
        yield
        await preview.rollback()


async def backfill_grader_refusals(
    session: AsyncSession,
    resolve: Resolve,
    *,
    task_bundle_root: Path | None,
    job_id: UUID | None = None,
    dry_run: bool = False,
    task_storage: ObjectStorage | None = None,
) -> GraderRefusalBackfillReport:
    """1545: fail stored attempts whose grader said its run did not score, one commit
    per trial. An errored criterion row picks a candidate; its retained files decide."""
    # Review (1545): ingest stores the errored rows read here and fails new refusals.
    # A refusal with no crashed check has no such row and is never picked: production
    # stored none (run-outcome-classification.md), and ingest fails new ones itself.
    query = (
        sa.select(Trial.trial_id)
        .where(
            ~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY),
            sa.exists().where(
                TrialCriterionResult.trial_id == Trial.trial_id,
                TrialCriterionResult.status == RewardStatus.ERRORED.value,
            ),
        )
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    refused: dict[UUID, AttemptFailure] = {}
    failed: list[UUID] = []
    failed_jobs: set[UUID] = set()
    for trial_id in list(await session.scalars(query)):
        hit_jobs: set[UUID] = set()
        try:
            # Loaded per trial: a commit or rollback expires what came before it.
            trial = await session.get(Trial, trial_id)
            # Review (PR 1846): a protected or unattested trial is never read, so it is
            # skipped; naming it would make every run exit 1 on files it cannot read.
            readable = (
                trial is not None
                and await _readable_regrade(session, trial) is not None
            )
            attested = (
                await _attested_details(
                    session,
                    resolve,
                    trial,
                    task_bundle_root=task_bundle_root,
                    task_storage=task_storage,
                )
                if trial is not None and readable
                else None
            )
            details = attested[0] if attested is not None else None
            failure = classify_grader_refusal(details)
            if failure is not None and failure.message and attested is not None:
                # The reason is the grader's own words: masked with the run's keys.
                failure = failure._replace(message=attested[1](failure.message))
            if readable and details is None:
                # Review (PR 1846): unread files may hide a refusal, so the trial is
                # named and the CLI stops before a later pass promotes its job.
                logger.warning("grader refusal files unread for trial %s", trial_id)
                failed.append(trial_id)
            if failure is not None:
                # Lock and re-read before writing: an outcome set meanwhile is kept.
                locked = await _unset_outcome(session, trial_id)
                if locked is not None:
                    refused[trial_id] = failure
                    if not dry_run:
                        await fail_stored_attempt(
                            session, locked, failure, jobs=hit_jobs
                        )
            await session.commit()
            failed_jobs |= hit_jobs
        except Exception:
            logger.exception("grader refusal backfill failed for trial %s", trial_id)
            failed.append(trial_id)
            refused.pop(trial_id, None)
            await session.rollback()
    return GraderRefusalBackfillReport(
        refused=refused, failed_trial_ids=failed, failed_job_ids=sorted(failed_jobs)
    )
