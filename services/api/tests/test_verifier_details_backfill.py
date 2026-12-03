"""Evidence, paging, rollback, and persistence for the verifier-details repair."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services import verifier_details_backfill as backfill
from ge_api.services.cli_evidence_policy import PROJECTION_KEY
from ge_api.services.run_outputs import JobOutputReference, StoredTree
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts


class _Session:
    """Small transactional session fake that routes the backfill's real selects."""

    def __init__(
        self,
        selected: list[UUID],
        *,
        trials: Mapping[UUID, Trial] | None = None,
        submissions: Mapping[UUID, JobSubmission] | None = None,
        jobs: Mapping[UUID, Job] | None = None,
        criteria: Mapping[UUID, Sequence[object]] | None = None,
        dimensions: Mapping[UUID, Sequence[object]] | None = None,
        fail_commit_trial: UUID | None = None,
    ) -> None:
        """Keep only rows and transaction state exercised by this backfill."""
        self.selected = selected
        self.trials = trials or {}
        self.submissions = submissions or {}
        self.jobs = jobs or {}
        self.criteria = criteria or {}
        self.dimensions = dimensions or {}
        self.fail_commit_trial = fail_commit_trial
        self.current_trial_id: UUID | None = None
        self.statements: list[sa.Select] = []
        self.pending: list[TrialCriterionResult] = []
        self.persisted: list[TrialCriterionResult] = []
        self.commit_attempts: list[tuple[UUID, ...]] = []
        self.rollbacks = 0

    async def scalars(self, statement: sa.Select) -> list[object]:
        """Return fixture rows for the real ORM statement's selected table."""
        self.statements.append(statement)
        columns = tuple(statement.selected_columns)
        table = columns[0].table
        if table is Trial.__table__ and len(columns) == 1:
            return list(self.selected)
        if table is TrialCriterionResult.__table__:
            if self.current_trial_id is None:
                return []
            return list(self.criteria.get(self.current_trial_id, []))
        if table is TrialReward.__table__:
            if self.current_trial_id is None:
                return []
            return list(self.dimensions.get(self.current_trial_id, []))
        raise AssertionError(f"unexpected scalar selection from {table}")

    async def get(
        self, model: type, identity: UUID, **_kwargs: object
    ) -> object | None:
        """Return the requested ORM row and track the active trial."""
        if model is Trial:
            self.current_trial_id = identity
            return self.trials.get(identity)
        if model is JobSubmission:
            return self.submissions.get(identity)
        if model is Job:
            return self.jobs.get(identity)
        return None

    def add(self, row: TrialCriterionResult) -> None:
        """Stage a criterion row until its trial commits."""
        self.pending.append(row)

    async def commit(self) -> None:
        """Commit staged rows or simulate one transaction failure."""
        trial_ids = tuple(row.trial_id for row in self.pending)
        self.commit_attempts.append(trial_ids)
        if self.fail_commit_trial in trial_ids:
            raise RuntimeError("simulated per-trial commit failure")
        self.persisted.extend(self.pending)
        self.pending.clear()

    async def rollback(self) -> None:
        """Discard writes from the failed trial before the next one runs."""
        self.rollbacks += 1
        self.pending.clear()


async def _close() -> None:
    """Close a fake reference without external IO."""


def _trial(trial_id: UUID, job_id: UUID, payload: dict[str, object]) -> Trial:
    """Build the minimum stored trial shape used by the real evidence checks."""
    return Trial(
        trial_id=trial_id,
        job_id=job_id,
        trial_name="trial",
        task_name="sample/task",
        agent_name="codex",
        harbor_payload=payload,
    )


def _job(job_id: UUID) -> Job:
    """Build a stored job for retained-evidence validation."""
    return Job(job_id=job_id, harbor_job_id=UUID(int=1000 + job_id.int))


def _submission(job_id: UUID, config: Mapping[str, Any]) -> JobSubmission:
    """Build the job configuration consumed by the evidence policy."""
    return JobSubmission(job_id=job_id, harbor_job_config=dict(config))


def _write_tree(root: Path, detail: Mapping[str, Any]) -> None:
    """Write a local manifest view with one RewardKit report."""
    trial_dir, verifier = root / "trial", root / "trial" / "verifier"
    verifier.mkdir(parents=True)
    (trial_dir / "config.json").write_text('{"task":{"path":"task"}}')
    (verifier / "reward-details.json").write_text(json.dumps({"quality": detail}))


def _resolved(trial_id: UUID) -> ResolvedTrialArtifacts:
    """Resolve a content-addressed tree rooted at the fake loader's trial folder."""
    return ResolvedTrialArtifacts(
        trial_id,
        PurePosixPath("trial"),
        PurePosixPath("."),
        "codex",
        tree=cast(StoredTree, SimpleNamespace(storage=object())),
        reference=cast(
            JobOutputReference,
            SimpleNamespace(digest=str(trial_id), close=_close),
        ),
    )


def _literal_sql(statement: sa.ClauseElement | None) -> str:
    """Compile the captured query or predicate as PostgreSQL sees it."""
    if statement is None:
        return ""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_query_pins_evidence_missingness_and_high_value_selectors() -> None:
    """The real selection keeps attested retryable rows and applies its cursor/page."""
    trial_ids = [UUID(int=value) for value in range(1, 5)]
    selected = trial_ids[:3]
    job_id = UUID(int=90)
    after = UUID(int=0)
    session = _Session(selected)

    async def no_artifacts(_trial_id: UUID) -> ResolvedTrialArtifacts:
        """This selector case has no trial rows to resolve."""
        raise AssertionError("no selected row should need artifacts")

    report = await backfill.backfill_verifier_details(
        cast(AsyncSession, session),
        no_artifacts,
        task_bundle_root=None,
        job_id=job_id,
        trial_ids=trial_ids,
        after=after,
        limit=2,
    )

    statement = session.statements[0]
    where = _literal_sql(statement.whereclause)
    compiled = _literal_sql(statement)
    for fragment in (
        "authority') IN ('batch_attested', 'host_attested') OR ",
        "reason') IN ('batch_phase_not_succeeded', 'batch_regrade_agent_elsewhere')",
        "_ge_attempt_outcome'), '') != 'failed'",
        "NOT (EXISTS",
        "OR (EXISTS",
        "description IS NULL",
        "error IS NULL",
        "reasoning IS NULL",
        f"trials.job_id = '{job_id}'",
        "trials.trial_id IN (",
        f"trials.trial_id > '{after}'",
    ):
        assert fragment in where
    kinds = re.search(r"trial_criterion_results\.kind IN \(([^)]+)\)", where)
    assert kinds is not None
    assert {value.strip() for value in kinds[1].split(",")} == {
        "'judge'",
        "'llm'",
        "'agent'",
    }
    assert where.count("trial_criterion_results.trial_id = trials.trial_id") == 2
    assert all(f"'{trial_id}'" in where for trial_id in trial_ids)
    assert "ORDER BY trials.trial_id" in compiled and "LIMIT 3" in compiled
    assert (report.considered, report.skipped_trial_ids, report.last_trial_id) == (
        2,
        trial_ids[:2],
        trial_ids[1],
    )
    assert report.page_exhausted is False


async def test_refuses_protected_and_unscored_regrade_evidence_before_resolution() -> (
    None
):
    """Private projections and regrades without rewards never open their trees."""
    protected_id, unscored_id = UUID(int=21), UUID(int=22)
    protected_job, unscored_job = UUID(int=31), UUID(int=32)
    cas_regrade = {"source_jobs": [{"action": "regrade", "type": "cas"}]}
    protected = _trial(
        protected_id,
        protected_job,
        {
            "_ge_evidence_authority": "host_attested",
            "verifier_result": {"rewards": {"quality": 1.0}},
        },
    )
    unscored = _trial(
        unscored_id,
        unscored_job,
        {
            "_ge_evidence_reason": "batch_phase_not_succeeded",
            "verifier_result": {"rewards": {}},
        },
    )
    session = _Session(
        [protected_id, unscored_id],
        trials={protected_id: protected, unscored_id: unscored},
        submissions={
            protected_job: _submission(
                protected_job, {PROJECTION_KEY: {"policy": "numeric-grading-v1"}}
            ),
            unscored_job: _submission(unscored_job, cas_regrade),
        },
        jobs={protected_job: _job(protected_job), unscored_job: _job(unscored_job)},
    )
    resolved: list[UUID] = []

    async def resolve(trial_id: UUID) -> None:
        """Record any forbidden tree resolution without contacting storage."""
        resolved.append(trial_id)

    report = await backfill.backfill_verifier_details(
        cast(AsyncSession, session), resolve, task_bundle_root=None
    )

    assert report.skipped_trial_ids == [protected_id, unscored_id]
    assert report.failed_trial_ids == []
    assert resolved == []


async def test_commit_failure_rolls_back_one_trial_and_backfills_the_next(
    monkeypatch, tmp_path: Path
) -> None:
    """Roll back the first insert, then commit both an insert and a text repair."""
    failed_id, repaired_id = UUID(int=41), UUID(int=42)
    failed_job, repaired_job = UUID(int=51), UUID(int=52)
    cas_regrade = {"source_jobs": [{"action": "regrade", "type": "cas"}]}
    failed_trial = _trial(
        failed_id,
        failed_job,
        {
            "_ge_evidence_authority": "host_attested",
            "verifier_result": {"rewards": {"quality": 1.0}},
        },
    )
    repaired_trial = _trial(
        repaired_id,
        repaired_job,
        {
            "_ge_evidence_reason": "batch_phase_not_succeeded",
            "verifier_result": {"rewards": {"quality": 1.0}},
        },
    )
    roots = {
        str(failed_id): tmp_path / "failed",
        str(repaired_id): tmp_path / "repaired",
    }
    detail = {
        "criteria": [
            {
                "id": "criterion-a",
                "name": "Safety",
                "value": 1.0,
                "description": "Criterion description",
                "reasoning": "Observed result",
                "raw": "pass",
            }
        ]
    }
    _write_tree(roots[str(failed_id)], detail)
    _write_tree(
        roots[str(repaired_id)],
        {
            "criteria": [
                *detail["criteria"],
                {"id": "criterion-b", "name": "Correctness", "value": 0.5},
            ]
        },
    )

    async def load_tree(_storage, digest: str, _paths, *, caps):
        """Expose only this fixture's locally written manifest view."""
        assert caps
        return SimpleNamespace(root=roots[digest])

    monkeypatch.setattr(backfill, "load_manifest_tree", load_tree)
    existing = SimpleNamespace(
        trial_id=repaired_id,
        dimension="quality",
        criterion_id="criterion-a",
        score=1.0,
        error=None,
        description=None,
        reasoning=None,
        raw=None,
        criterion_name=None,
    )
    session = _Session(
        [failed_id, repaired_id],
        trials={failed_id: failed_trial, repaired_id: repaired_trial},
        submissions={
            failed_job: _submission(failed_job, {}),
            repaired_job: _submission(repaired_job, cas_regrade),
        },
        jobs={failed_job: _job(failed_job), repaired_job: _job(repaired_job)},
        criteria={repaired_id: [existing]},
        dimensions={failed_id: ["quality"], repaired_id: ["quality"]},
        fail_commit_trial=failed_id,
    )
    resolved: list[UUID] = []

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts:
        """Return each trial's fixture artifact reference."""
        resolved.append(trial_id)
        return _resolved(trial_id)

    report = await backfill.backfill_verifier_details(
        cast(AsyncSession, session), resolve, task_bundle_root=None
    )

    criteria_reads = [
        statement
        for statement in session.statements
        if tuple(statement.selected_columns)[0].table is TrialCriterionResult.__table__
    ]
    assert [_literal_sql(statement.whereclause) for statement in criteria_reads] == [
        f"trial_criterion_results.trial_id = '{failed_id}'",
        f"trial_criterion_results.trial_id = '{repaired_id}'",
    ]
    assert report.considered == 2
    assert report.backfilled_trial_ids == [repaired_id]
    assert report.skipped_trial_ids == []
    assert report.failed_trial_ids == [failed_id]
    assert report.last_trial_id == repaired_id and report.page_exhausted is True
    assert resolved == [failed_id, repaired_id]
    assert session.rollbacks == 1
    assert session.commit_attempts == [(failed_id,), (repaired_id,)]
    assert [
        (row.trial_id, row.dimension, row.criterion_id, row.criterion_name, row.score)
        for row in session.persisted
    ] == [(repaired_id, "quality", "criterion-b", "Correctness", 0.5)]
    assert existing.description == "Criterion description"
    assert existing.reasoning == "Observed result"
    assert existing.raw == "pass" and existing.criterion_name == "Safety"
    assert existing.score == 1.0 and existing.error is None


async def test_same_score_different_error_does_not_fill_criterion_details(
    monkeypatch, tmp_path: Path
) -> None:
    """An errored criterion with a different error must retain its missing text."""
    trial_id, job_id = UUID(int=61), UUID(int=71)
    trial = _trial(
        trial_id,
        job_id,
        {
            "_ge_evidence_authority": "host_attested",
            "verifier_result": {"rewards": {"quality": 1.0}},
        },
    )
    root = tmp_path / "different-error"
    _write_tree(
        root,
        {
            "criteria": [
                {
                    "id": "criterion-a",
                    "name": "Safety",
                    "value": 1.0,
                    "error": "incoming error",
                    "description": "Criterion description",
                    "reasoning": "Observed result",
                    "raw": "pass",
                }
            ]
        },
    )

    async def load_tree(_storage, _digest: str, _paths, *, caps):
        """Expose this trial's local manifest view at the artifact boundary."""
        assert caps
        return SimpleNamespace(root=root)

    monkeypatch.setattr(backfill, "load_manifest_tree", load_tree)
    existing = SimpleNamespace(
        trial_id=trial_id,
        dimension="quality",
        criterion_id="criterion-a",
        score=None,
        error="stored error",
        description=None,
        reasoning=None,
        raw=None,
        criterion_name=None,
    )
    session = _Session(
        [trial_id],
        trials={trial_id: trial},
        jobs={job_id: _job(job_id)},
        criteria={trial_id: [existing]},
        dimensions={trial_id: ["quality"]},
    )

    async def resolve(_trial_id: UUID) -> ResolvedTrialArtifacts:
        """Return this trial's fixture artifact reference."""
        return _resolved(trial_id)

    report = await backfill.backfill_verifier_details(
        cast(AsyncSession, session), resolve, task_bundle_root=None
    )

    assert (
        existing.description,
        existing.reasoning,
        existing.raw,
        existing.criterion_name,
    ) == (None, None, None, None)
    assert (existing.score, existing.error) == (None, "stored error")
    assert report.skipped_trial_ids == [trial_id]
    assert report.failed_trial_ids == []
    assert report.backfilled_trial_ids == []
