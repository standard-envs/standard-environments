"""Which author-scoped task versions build their images on demand, and trust receipts.

A private, shared, collaborative or public-fork version that passed the server's schema
check builds through the same isolated build as Skill2Env, its image sources checked at
each launch. A trust receipt records the author's local nop and oracle scores for it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    Task,
    TaskDraft,
    TaskOwnerTrust,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.task_storage import task_storage_reachable
from ge_core.bundle import CorruptBundleObject, LegacyTarballBundle, admission_view
from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
from ge_core.harbor.source_approval import approved_source_images
from ge_core.models.review import ReviewState
from ge_core.models.task import RUNG_TARGETS, TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

# Review (PR 4886), shown invalid: `author_scoped_tasks` gates only unprivileged
# on-demand source builds for already `runnable_to` callers, secured by digest-pinned
# `approved_source_images` and the isolated builder. Privileged verifiers, `start.sh`
# and raw judge keys enforce `contributor_authored_lineage` separately.

#: The rungs an author picked, which run unreviewed; every wider audience needs review.
TRUSTABLE_VISIBILITY = frozenset(
    {
        TaskVisibility.PRIVATE,
        TaskVisibility.SHARED,
        TaskVisibility.COLLABORATIVE,
        TaskVisibility.PUBLIC_FORK,
    }
)


class TrustRefused(ValueError):
    """The version cannot be trusted; the message says which condition failed."""


TASK_SECRET_REFUSAL = (
    "Saved task secrets require an accepted version, a curated benchmark, "
    "or your own work without unreviewed ancestry from another contributor."
)
START_SH_OWNER_REFUSAL = (
    "only the person who added this task version may launch its start.sh"
)
START_SH_LINEAGE_REFUSAL = (
    "a fork of an unreviewed task from another contributor cannot launch "
    "start.sh until accepted in review"
)


def _gate_evidence(evidence: Mapping[str, Any]) -> list[str]:
    """Why a local gate document does not show nop 0.0 and oracle 1.0 as floats.

    The document is the author's own attestation; the source approval and the isolated
    builder below are what make running the bytes safe, not this check."""
    return [
        f"{rung.value} did not score {target}"
        for rung, target in RUNG_TARGETS.items()
        if not (
            type(reward := evidence.get(f"{rung.value}_reward")) is float
            and reward == target
        )
    ]


def _checked_at(value: Any) -> datetime | None:
    """The gate document's `checked_at`, or None when it is absent or unreadable."""
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def trust_task(
    session: AsyncSession,
    storage: ObjectStorage,
    task: Task,
    principal: Principal,
    evidence: Mapping[str, Any],
) -> TaskOwnerTrust:
    """Record the owner's local gate scores for the exact version."""
    if task.contributor_id != principal.user_id:
        raise TrustRefused("only the task's author may trust its version")
    if task.visibility not in TRUSTABLE_VISIBILITY:
        raise TrustRefused(
            f"a {task.visibility.value} task runs only after review; trust is for "
            "private, shared, collaborative or public-fork versions"
        )
    if task.state is ReviewState.ACCEPTED:
        raise TrustRefused("an accepted version already builds its images on demand")
    if not await contributor_authored_lineage(
        session,
        user_id=principal.user_id,
        contributor_id=task.contributor_id,
        state=task.state,
        visibility=task.visibility,
        forked_from_digest=getattr(task, "forked_from_digest", None),
    ):
        raise TrustRefused(
            "a fork of an unreviewed task from another contributor cannot be "
            "owner-trusted until accepted in review"
        )
    generated = await session.scalar(
        sa.select(Task.generated_origin).where(Task.task_id == task.task_id)
    )
    if generated is not None:
        # Admission checks a generated version's receipts first and never reaches trust.
        raise TrustRefused("a Skill2Env-generated version runs after revalidation")
    gate = await session.get(ValidityGateResult, task.task_id)
    # The canary guards training corpora, not runs, so trust does not require it.
    if gate is None or not gate.schema_valid:
        raise TrustRefused("the version failed the server's schema check")
    if reasons := _gate_evidence(evidence):
        raise TrustRefused(
            "the local validity gate did not pass: " + "; ".join(reasons)
        )
    if task.archive_digest is None:
        raise TrustRefused("the version has no stored bundle")
    try:
        with task_storage_reachable(storage):
            async with admission_view(storage, task.archive_digest) as root:
                sources = await asyncio.to_thread(inspect_image_sources, root)
                if sources is None:
                    raise TrustRefused(
                        "the version declares no [metadata.ge] "
                        'image_policy = "on_demand"'
                    )
                await asyncio.to_thread(approved_source_images, root, sources)
    except (ImageSourceError, LegacyTarballBundle) as exc:
        raise TrustRefused(f"the version's image sources are refused: {exc}") from exc
    except (FileNotFoundError, CorruptBundleObject) as exc:
        raise TrustRefused(f"the stored bundle cannot be read: {exc}") from exc
    await session.execute(
        pg_insert(TaskOwnerTrust)
        .values(
            task_id=task.task_id,
            digest=task.digest,
            trusted_by=principal.user_id,
            nop_reward=evidence["nop_reward"],
            oracle_reward=evidence["oracle_reward"],
            gate_checked_at=_checked_at(evidence.get("checked_at")),
        )
        .on_conflict_do_nothing(index_elements=[TaskOwnerTrust.task_id])
    )
    trust = await session.get(TaskOwnerTrust, task.task_id, populate_existing=True)
    assert trust is not None
    from ge_api.services.canonical_task_counts import refresh_canonical_member_readiness

    await refresh_canonical_member_readiness(session, [task.task_id])
    return trust


async def author_scoped_tasks(
    session: AsyncSession, tasks: Sequence[tuple[UUID, str | None]]
) -> set[UUID]:
    """The ids whose exact version is still author-scoped and passed the server's schema
    check; such a version builds on demand, the launch checking its image sources."""
    versions = [(task_id, digest) for task_id, digest in tasks if digest is not None]
    if not versions:
        return set()
    return set(
        await session.scalars(
            sa.select(Task.task_id)
            .join(ValidityGateResult, ValidityGateResult.task_id == Task.task_id)
            .where(
                in_arrays(
                    (Task.task_id, Task.digest),
                    uuid_array(task_id for task_id, _ in versions),
                    text_array(digest for _, digest in versions),
                ),
                Task.visibility.in_(TRUSTABLE_VISIBILITY),
                ValidityGateResult.schema_valid.is_(True),
            )
        )
    )


async def privileged_verifier_approved(
    session: AsyncSession | None, task_id: UUID | None, archive_digest: str | None
) -> bool:
    """Check review or explicit owner trust for the exact stored task bytes.
    On-demand versions can use existing trust receipts. Prebuilt versions use review."""
    if session is None or task_id is None or archive_digest is None:
        return False
    # Bind the receipt to the exact version and its current contributor so a
    # changed digest or contributor cannot inherit past approval.
    owner_trusted = sa.exists().where(
        TaskOwnerTrust.task_id == Task.task_id,
        TaskOwnerTrust.digest == Task.digest,
        TaskOwnerTrust.trusted_by == Task.contributor_id,
    )
    task = await session.scalar(
        sa.select(Task).where(
            Task.task_id == task_id,
            Task.archive_digest == archive_digest,
            sa.or_(Task.state == ReviewState.ACCEPTED, owner_trusted),
        )
    )
    if task is None:
        return False
    if task.state is ReviewState.ACCEPTED:
        return True
    return await contributor_authored_lineage(
        session,
        user_id=task.contributor_id,
        contributor_id=task.contributor_id,
        state=task.state,
        visibility=task.visibility,
        forked_from_digest=task.forked_from_digest,
    )


def raw_judge_credential_admitted(
    *,
    submitted_by: str | None,
    contributor_id: str | None,
    state: ReviewState | None,
    visibility: TaskVisibility | None,
) -> bool:
    """Whether a raw non-proxied judge credential may reach this row on its own.
    Only owned, review-accepted, or curated benchmark tasks qualify; no admin bypass."""
    if submitted_by is not None and contributor_id == submitted_by:
        return True
    return state is ReviewState.ACCEPTED or visibility is TaskVisibility.BENCHMARK


@dataclass(frozen=True, slots=True)
class LineageSubject:
    """Task or draft lineage fields used for batched contributor-trust checks."""

    contributor_id: str | None
    state: ReviewState | None
    visibility: TaskVisibility | None
    forked_from_digest: str | None = None
    base_task_id: UUID | None = None


async def _fork_lineages_trusted(
    session: AsyncSession, *, submitted_by: str, parent_digests: Sequence[str]
) -> dict[str, bool]:
    """Whether each digest in *parent_digests* reaches an accepted/benchmark ancestor
    or stays wholly owned by *submitted_by*; missing, cyclic or foreign rows refuse."""
    unique_digests = list(dict.fromkeys(parent_digests))
    if not unique_digests:
        return {}
    lineage = sa.text(
        """
        WITH RECURSIVE chain(
            digest, contributor_id, state, visibility, parent_digest, visited
        ) AS (
            SELECT
                t.digest,
                t.contributor_id,
                t.state::text,
                t.visibility::text,
                t.forked_from_digest,
                ARRAY[t.digest]
            FROM tasks t
            WHERE t.digest = ANY(:start_digests)
            UNION ALL
            SELECT
                p.digest,
                p.contributor_id,
                p.state::text,
                p.visibility::text,
                p.forked_from_digest,
                c.visited || p.digest
            FROM chain c
            JOIN tasks p ON p.digest = c.parent_digest
            WHERE c.parent_digest IS NOT NULL
              AND NOT (p.digest = ANY(c.visited))
              AND c.state <> 'accepted'
              AND c.visibility <> 'benchmark'
              AND c.contributor_id = :submitted_by
        )
        SELECT DISTINCT digest, contributor_id, state, visibility, parent_digest
        FROM chain
        """
    ).bindparams(sa.bindparam("start_digests", type_=sa.ARRAY(sa.Text)))
    rows = (
        await session.execute(
            lineage, {"start_digests": unique_digests, "submitted_by": submitted_by}
        )
    ).all()
    by_digest = {row.digest: row for row in rows}
    results: dict[str, bool] = {}
    for start in unique_digests:
        cur: str | None = start
        visited: set[str] = set()
        trusted = True
        while cur is not None:
            if cur in results:
                trusted = results[cur]
                break
            if cur in visited:
                trusted = False
                break
            visited.add(cur)
            row = by_digest.get(cur)
            if row is None:
                trusted = False
                break
            if (
                row.state == ReviewState.ACCEPTED.value
                or row.visibility == TaskVisibility.BENCHMARK.value
            ):
                trusted = True
                break
            if row.contributor_id != submitted_by:
                trusted = False
                break
            cur = row.parent_digest
        results[start] = trusted
    return results


async def contributor_authored_lineage(
    session: AsyncSession,
    *,
    user_id: str | None,
    contributor_id: str | None,
    state: ReviewState | None,
    visibility: TaskVisibility | None,
    forked_from_digest: str | None = None,
    base_task_id: UUID | None = None,
) -> bool:
    """Whether *user_id* owns *subject* and every unreviewed, non-benchmark ancestor
    in its fork/draft lineage; missing, cyclic or unreviewed foreign parents refuse."""
    if user_id is None or contributor_id != user_id:
        return False
    if state is ReviewState.ACCEPTED or visibility is TaskVisibility.BENCHMARK:
        return True
    parent_digests: list[str] = []
    if base_task_id is not None:
        base = await session.get(Task, base_task_id)
        if base is None:
            return False
        if (
            base.state is not ReviewState.ACCEPTED
            and base.visibility is not TaskVisibility.BENCHMARK
        ):
            if base.contributor_id != user_id:
                return False
            if base.forked_from_digest is not None:
                parent_digests.append(base.forked_from_digest)
    if forked_from_digest is not None and forked_from_digest not in parent_digests:
        parent_digests.append(forked_from_digest)
    if not parent_digests:
        return True
    trusted = await _fork_lineages_trusted(
        session, submitted_by=user_id, parent_digests=parent_digests
    )
    return all(trusted.get(digest, False) for digest in parent_digests)


async def contributor_authored_lineages(
    session: AsyncSession,
    subjects: Sequence[LineageSubject],
    *,
    user_id: str | None,
) -> list[bool]:
    """Batched `contributor_authored_lineage` across *subjects* in O(1) queries:
    at most one base-task query and one recursive fork-lineage CTE."""
    results: list[bool | None] = [None] * len(subjects)
    pending: list[int] = []
    base_ids: list[UUID] = []
    for idx, subject in enumerate(subjects):
        if user_id is None or subject.contributor_id != user_id:
            results[idx] = False
        elif (
            subject.state is ReviewState.ACCEPTED
            or subject.visibility is TaskVisibility.BENCHMARK
            or (subject.base_task_id is None and subject.forked_from_digest is None)
        ):
            results[idx] = True
        else:
            pending.append(idx)
            if subject.base_task_id is not None:
                base_ids.append(subject.base_task_id)
    if not pending:
        return [bool(result) for result in results]
    assert user_id is not None
    base_by_id: dict[UUID, Task] = {}
    unique_base_ids = list(dict.fromkeys(base_ids))
    if unique_base_ids:
        rows = await session.scalars(
            sa.select(Task).where(Task.task_id == sa.any_(uuid_array(unique_base_ids)))
        )
        base_by_id = {row.task_id: row for row in rows}
    required_digests: dict[int, list[str]] = {}
    all_parent_digests: list[str] = []
    for idx in pending:
        subject = subjects[idx]
        parent_digests: list[str] = []
        if subject.base_task_id is not None:
            base = base_by_id.get(subject.base_task_id)
            if base is None:
                results[idx] = False
                continue
            if (
                base.state is not ReviewState.ACCEPTED
                and base.visibility is not TaskVisibility.BENCHMARK
            ):
                if base.contributor_id != user_id:
                    results[idx] = False
                    continue
                if base.forked_from_digest is not None:
                    parent_digests.append(base.forked_from_digest)
        if (
            subject.forked_from_digest is not None
            and subject.forked_from_digest not in parent_digests
        ):
            parent_digests.append(subject.forked_from_digest)
        if not parent_digests:
            results[idx] = True
        else:
            required_digests[idx] = parent_digests
            all_parent_digests.extend(parent_digests)
    if all_parent_digests:
        trusted = await _fork_lineages_trusted(
            session, submitted_by=user_id, parent_digests=all_parent_digests
        )
        for idx, parent_digests in required_digests.items():
            results[idx] = all(trusted.get(digest, False) for digest in parent_digests)
    return [bool(result) for result in results]


async def raw_judge_credentials_admitted_for_subjects(
    session: AsyncSession,
    subjects: Sequence[LineageSubject],
    *,
    submitted_by: str | None,
) -> list[bool]:
    """Batched `raw_judge_credential_admitted_for_subject` in O(1) queries."""
    results: list[bool | None] = [None] * len(subjects)
    need_lineage_indices: list[int] = []
    need_lineage_subjects: list[LineageSubject] = []
    for idx, subject in enumerate(subjects):
        if (
            subject.state is ReviewState.ACCEPTED
            or subject.visibility is TaskVisibility.BENCHMARK
        ):
            results[idx] = True
        else:
            need_lineage_indices.append(idx)
            need_lineage_subjects.append(subject)
    if need_lineage_subjects:
        lineage_results = await contributor_authored_lineages(
            session, need_lineage_subjects, user_id=submitted_by
        )
        for idx, admitted in zip(need_lineage_indices, lineage_results, strict=True):
            results[idx] = admitted
    return [bool(result) for result in results]


async def raw_judge_credential_admitted_for_subject(
    session: AsyncSession,
    *,
    submitted_by: str | None,
    contributor_id: str | None,
    state: ReviewState | None,
    visibility: TaskVisibility | None,
    forked_from_digest: str | None = None,
    base_task_id: UUID | None = None,
) -> bool:
    """Whether raw judge credentials may reach *subject*, preserving fork origin trust
    so forking an unreviewed foreign task cannot launder its verifier bytes."""
    if state is ReviewState.ACCEPTED or visibility is TaskVisibility.BENCHMARK:
        return True
    return await contributor_authored_lineage(
        session,
        user_id=submitted_by,
        contributor_id=contributor_id,
        state=state,
        visibility=visibility,
        forked_from_digest=forked_from_digest,
        base_task_id=base_task_id,
    )


async def start_sh_refusal_for_subject(
    session: AsyncSession, subject: Any, user_id: str | None
) -> str | None:
    """Why *user_id* may not launch *subject*'s `start.sh`: requires authorship and
    contributor-authored or reviewed fork lineage, with no admin bypass."""
    contributor_id = getattr(subject, "contributor_id", None)
    if user_id is None or contributor_id != user_id:
        return START_SH_OWNER_REFUSAL
    if not await contributor_authored_lineage(
        session,
        user_id=user_id,
        contributor_id=contributor_id,
        state=getattr(subject, "state", None),
        visibility=getattr(subject, "visibility", None),
        forked_from_digest=getattr(subject, "forked_from_digest", None),
        base_task_id=getattr(subject, "base_task_id", None),
    ):
        return START_SH_LINEAGE_REFUSAL
    return None


async def start_sh_refusals_for_subjects(
    session: AsyncSession, subjects: Sequence[Any], user_id: str | None
) -> list[str | None]:
    """Batched `start_sh_refusal_for_subject` across *subjects* in O(1) queries."""
    results: list[str | None] = [None] * len(subjects)
    need_indices: list[int] = []
    need_subjects: list[LineageSubject] = []
    for idx, subject in enumerate(subjects):
        contributor_id = getattr(subject, "contributor_id", None)
        if user_id is None or contributor_id != user_id:
            results[idx] = START_SH_OWNER_REFUSAL
            continue
        need_indices.append(idx)
        need_subjects.append(
            LineageSubject(
                contributor_id=contributor_id,
                state=getattr(subject, "state", None),
                visibility=getattr(subject, "visibility", None),
                forked_from_digest=getattr(subject, "forked_from_digest", None),
                base_task_id=getattr(subject, "base_task_id", None),
            )
        )
    if need_subjects:
        trusted = await contributor_authored_lineages(
            session, need_subjects, user_id=user_id
        )
        for idx, ok in zip(need_indices, trusted, strict=True):
            if not ok:
                results[idx] = START_SH_LINEAGE_REFUSAL
    return results


async def start_sh_refusal_for_job(
    session: AsyncSession,
    *,
    submitted_by: str | None,
    task_id: UUID | None,
    job_id: UUID | None = None,
) -> str | None:
    """Defense-in-depth start.sh check at worker launch: resolves draft or task
    storage and requires submitter ownership with contributor-authored lineage."""
    if submitted_by is None:
        return START_SH_OWNER_REFUSAL
    if job_id is not None:
        draft_run = await session.get(DraftRevisionRun, job_id)
        if draft_run is not None:
            revision = await session.get(DraftRevision, draft_run.revision_id)
            draft = (
                await session.get(TaskDraft, revision.draft_id)
                if revision is not None
                else None
            )
            if draft is None:
                return START_SH_OWNER_REFUSAL
            return await start_sh_refusal_for_subject(session, draft, submitted_by)
    if task_id is None:
        return START_SH_OWNER_REFUSAL
    task = await session.get(Task, task_id)
    if task is None:
        return START_SH_OWNER_REFUSAL
    return await start_sh_refusal_for_subject(session, task, submitted_by)


async def job_lineage_subject(
    session: AsyncSession,
    *,
    kind: str,
    job_id: UUID | None,
    task_id: UUID | None,
    draft_revision_id: UUID | None = None,
) -> LineageSubject | None:
    """Resolve the gate or draft before considering a run's task slot."""
    if kind == "validity_gate" and job_id is not None:
        gate_run = await session.get(ValidityGateRun, job_id)
        if gate_run is None:
            return None
        task_id = gate_run.task_id
        draft_revision_id = gate_run.draft_revision_id
    elif job_id is not None and draft_revision_id is None:
        draft_run = await session.get(DraftRevisionRun, job_id)
        if draft_run is not None:
            draft_revision_id = draft_run.revision_id
    if draft_revision_id is not None:
        revision = await session.get(DraftRevision, draft_revision_id)
        draft = (
            await session.get(TaskDraft, revision.draft_id)
            if revision is not None
            else None
        )
        if draft is None:
            return None
        return LineageSubject(
            contributor_id=draft.contributor_id,
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
            forked_from_digest=draft.forked_from_digest,
            base_task_id=draft.base_task_id,
        )
    if task_id is None or (task := await session.get(Task, task_id)) is None:
        return None
    return LineageSubject(
        contributor_id=task.contributor_id,
        state=task.state,
        visibility=task.visibility,
        forked_from_digest=task.forked_from_digest,
    )


async def privileged_environment_approved(
    session: AsyncSession | None, subject: Any
) -> bool:
    """Check the author's opt-in against the ancestry of the running version."""
    if session is None or subject is None:
        return False
    author = getattr(subject, "contributor_id", None)
    return await raw_judge_credential_admitted_for_subject(
        session,
        submitted_by=author,
        contributor_id=author,
        state=subject.state,
        visibility=getattr(subject, "visibility", None),
        forked_from_digest=getattr(subject, "forked_from_digest", None),
        base_task_id=getattr(subject, "base_task_id", None),
    )


async def raw_judge_credential_admitted_for_job(
    session: AsyncSession,
    *,
    submitted_by: str | None,
    kind: str,
    job_id: UUID | None = None,
    task_id: UUID | None = None,
    draft_revision_id: UUID | None = None,
) -> bool:
    """Resolve a job or gate subject from storage and check raw judge admission.
    Draft bytes take precedence over any base task_id so drafts cannot inherit trust."""
    subject = await job_lineage_subject(
        session,
        kind=kind,
        job_id=job_id,
        task_id=task_id,
        draft_revision_id=draft_revision_id,
    )
    return subject is not None and await raw_judge_credential_admitted_for_subject(
        session,
        submitted_by=submitted_by,
        contributor_id=subject.contributor_id,
        state=subject.state,
        visibility=subject.visibility,
        forked_from_digest=subject.forked_from_digest,
        base_task_id=subject.base_task_id,
    )
