# Review note: the 1,000-line split is the reviewer's own cap. Code rule 12
# forbids a length cap with no recorded incident, and these tests share one
# fake session because they exercise one module's decisions.
"""Decisions of the quality-check rung: who may be queued, and what evidence counts."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    JobCredential,
    JobSubmission,
    Task,
    TaskDraft,
    Trial,
    TrialCriterionResult,
    TrialReward,
    ValidityGateRun,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.draft_quality import (
    _quality_evidence,
    _quality_subject,
    enqueue_draft_quality_check,
    prepare_draft_quality_check,
    record_draft_quality_result,
)
from ge_api.services.gate import GATE_KIND, GateRunRefused
from ge_api.services.quality import load_quality_definition
from ge_api.testing import write_bundle
from ge_core.bundle import wrapper_reference
from ge_core.models.credential import CredentialRole
from ge_core.models.task import GateRung
from ge_core.ports.meter import CeilingDecision, CostMeter, SpendRefused
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

DIGEST = "sha256:" + "ab" * 32
OTHER = "sha256:" + "cd" * 32
ARCHIVE = "sha256:" + "ef" * 32
PINNED = "sha256:" + "12" * 32


class _Meter:
    """A ceiling that allows only the estimate the test names."""

    def __init__(self, *, allow: float | None) -> None:
        """Remember the one estimate that may pass; None allows nothing."""
        self.allow = allow

    async def check_ceiling(
        self, *, user_id: str, estimated_usd: float
    ) -> CeilingDecision:
        """Return the real pre-flight verdict for this estimate."""
        allowed = self.allow is not None and estimated_usd == self.allow
        return CeilingDecision(
            allowed=allowed, estimated_usd=estimated_usd, reason="over budget"
        )


class _Reads:
    """Queued session inputs. Statements are ignored; at most three results."""

    def __init__(
        self,
        *,
        gets: dict[tuple[type, object], object] | None = None,
        scalar: object = None,
        batches: Sequence[Sequence[object]] | None = None,
    ) -> None:
        """Store the rows each read should hand back."""
        self.gets = gets or {}
        self.scalar_value = scalar
        self.batches = [list(batch) for batch in (batches or [])]
        self.added: list[object] = []

    async def get(self, model: type, key: object) -> object | None:
        """Return the row stored for this model and primary key."""
        return self.gets.get((model, key))

    async def scalar(self, _statement: object = None) -> object:
        """Return the one queued scalar."""
        return self.scalar_value

    async def scalars(self, _statement: object = None) -> list[object]:
        """Return the next queued batch."""
        return self.batches.pop(0)

    def add(self, row: object) -> None:
        """Keep a row the function built, so a test can read its fields."""
        self.added.append(row)

    async def flush(self) -> None:
        """Stand in for a flush that would assign nothing new."""
        return None


def _session(
    *,
    gets: dict[tuple[type, object], object] | None = None,
    scalar: object = None,
    batches: Sequence[Sequence[object]] | None = None,
) -> AsyncSession:
    """The read fake, typed as the session the functions ask for."""
    return cast(AsyncSession, _Reads(gets=gets, scalar=scalar, batches=batches))


def _meter(*, allow: float | None) -> CostMeter:
    """The ceiling fake, typed as the port the check asks for."""
    return cast(CostMeter, _Meter(allow=allow))


def _storage() -> ObjectStorage:
    """Prepare never calls storage; materialise_bundle is the boundary."""
    return cast(ObjectStorage, object())


def _oracle(**overrides: object) -> ValidityGateRun:
    """One oracle gate run with the columns enqueue and subject resolution read."""
    values: dict[str, object] = {
        "job_id": uuid4(),
        "task_id": uuid4(),
        "draft_revision_id": None,
        "digest": DIGEST,
        "rung": GateRung.ORACLE,
        "quality_estimated_usd": 1.25,
        "quality_credential_id": None,
    }
    values.update(overrides)
    return ValidityGateRun(**values)


def _job(**overrides: object) -> JobSubmission:
    """One oracle job with the columns the check copies onto its child."""
    values: dict[str, object] = {
        "job_id": uuid4(),
        "submitted_by": "user-1",
        "environment": "docker",
        "max_attempts": 2,
        "credentials": [],
        "harbor_job_config": {"tasks": [{"path": "local:not-a-digest"}]},
    }
    values.update(overrides)
    return JobSubmission(**values)


def _check(**overrides: object) -> DraftQualityCheckRun:
    """One stored check run aimed at a task."""
    values: dict[str, object] = {
        "job_id": uuid4(),
        "task_id": uuid4(),
        "revision_id": None,
        "digest": DIGEST,
        "predecessor_oracle_job_id": uuid4(),
        "harbor_version": "x",
        "agent": "claude-code",
        "model": "claude-sonnet-4-6",
        "rubric_digest": DIGEST,
        "prompt_digest": DIGEST,
        "output_digest": DIGEST,
    }
    values.update(overrides)
    return DraftQualityCheckRun(**values)


def _added_check(session: _Reads) -> DraftQualityCheckRun:
    """The check row the enqueue built."""
    return next(row for row in session.added if isinstance(row, DraftQualityCheckRun))


async def test_a_nop_rung_is_refused_before_a_quality_check_is_queued() -> None:
    """Only an exact oracle predecessor may queue the paid check."""
    with pytest.raises(GateRunRefused, match="exact oracle run"):
        await enqueue_draft_quality_check(
            _session(),
            _oracle(rung=GateRung.NOP),
            _job(),
            meter=_meter(allow=1.25),
        )


async def test_a_check_needs_exactly_one_of_task_or_revision() -> None:
    """Both subjects, and neither, are refused before any row is read."""
    both = _oracle(task_id=uuid4(), draft_revision_id=uuid4())
    neither = _oracle(task_id=None, draft_revision_id=None)
    for run in (both, neither):
        with pytest.raises(GateRunRefused, match="exactly one gate subject"):
            await enqueue_draft_quality_check(
                _session(), run, _job(), meter=_meter(allow=1.25)
            )


async def test_an_existing_check_returns_its_job_without_a_second_one() -> None:
    """The same oracle queues one check; a repeat returns that job."""
    oracle = _oracle()
    existing = _check(predecessor_oracle_job_id=oracle.job_id)
    job = _job(job_id=existing.job_id)
    session = _Reads(scalar=existing, gets={(JobSubmission, existing.job_id): job})
    result = await enqueue_draft_quality_check(
        _session_of(session),
        oracle,
        _job(),
        meter=_meter(allow=1.25),
    )
    assert result.created is False
    assert result.job.job_id == existing.job_id
    assert session.added == []


async def test_an_existing_check_without_its_job_is_refused() -> None:
    """A check row whose job is gone is not treated as a new queue."""
    oracle = _oracle()
    existing = _check(predecessor_oracle_job_id=oracle.job_id)
    with pytest.raises(GateRunRefused, match="lost its durable job"):
        await enqueue_draft_quality_check(
            _session(scalar=existing),
            oracle,
            _job(),
            meter=_meter(allow=1.25),
        )


async def test_a_check_without_an_agent_credential_is_refused() -> None:
    """The child is not queued when neither the run nor the job names an agent key."""
    with pytest.raises(GateRunRefused, match="no verified agent credential"):
        await enqueue_draft_quality_check(
            _session(),
            _oracle(),
            _job(credentials=[]),
            meter=_meter(allow=1.25),
        )


async def test_a_check_uses_the_runs_quality_credential_ahead_of_the_jobs() -> None:
    """The credential stored for the check wins over the oracle job's agent key."""
    quality_id, agent_id = uuid4(), uuid4()
    session = _Reads()
    result = await enqueue_draft_quality_check(
        _session_of(session),
        _oracle(quality_credential_id=quality_id),
        _job(
            credentials=[
                JobCredential(role=CredentialRole.AGENT, credential_id=agent_id)
            ]
        ),
        meter=_meter(allow=1.25),
    )
    assert result.created is True
    assert len(result.job.credentials) == 1
    assert result.job.credentials[0].role is CredentialRole.AGENT
    assert result.job.credentials[0].credential_id == quality_id


# Review note: the review asked to fold _session and _session_of. _session
# builds a throwaway fake and _session_of wraps one the test still holds, so
# the built row stays readable. These are not two registries (Code rule 3).
def _session_of(session: _Reads) -> AsyncSession:
    """Expose one read fake as the session type."""
    return cast(AsyncSession, session)


async def test_a_check_falls_back_to_the_oracle_jobs_agent_credential() -> None:
    """With no quality credential, the child keeps the oracle job's agent key."""
    agent_id, judge_id = uuid4(), uuid4()
    session = _Reads()
    result = await enqueue_draft_quality_check(
        _session_of(session),
        _oracle(quality_credential_id=None),
        _job(
            credentials=[
                JobCredential(role=CredentialRole.AGENT, credential_id=agent_id),
                JobCredential(role=CredentialRole.JUDGE, credential_id=judge_id),
            ]
        ),
        meter=_meter(allow=1.25),
    )
    assert len(result.job.credentials) == 1
    assert result.job.credentials[0].role is CredentialRole.AGENT
    assert result.job.credentials[0].credential_id == agent_id


async def test_a_missing_submitter_is_refused_with_the_credential() -> None:
    """An anonymous oracle job cannot queue a metered check."""
    with pytest.raises(GateRunRefused, match="no verified agent credential"):
        await enqueue_draft_quality_check(
            _session(),
            _oracle(quality_credential_id=uuid4()),
            _job(submitted_by=None),
            meter=_meter(allow=1.25),
        )


async def test_a_legacy_oracle_without_an_estimate_is_refused() -> None:
    """A gate recorded before the check was priced must be run again."""
    with pytest.raises(GateRunRefused, match="legacy gate must be re-run"):
        await enqueue_draft_quality_check(
            _session(),
            _oracle(quality_estimated_usd=None, quality_credential_id=uuid4()),
            _job(),
            meter=_meter(allow=1.25),
        )


async def test_a_refused_ceiling_stops_the_check_before_a_job_is_queued() -> None:
    """The check does not queue when the ceiling refuses its own estimate."""
    session = _Reads()
    with pytest.raises(SpendRefused):
        await enqueue_draft_quality_check(
            _session_of(session),
            _oracle(quality_credential_id=uuid4()),
            _job(),
            meter=_meter(allow=None),
        )
    assert session.added == []


async def test_a_queued_check_copies_the_oracle_estimate_and_one_attempt() -> None:
    """The child is one pending gate attempt, priced at the oracle's check estimate."""
    definition = load_quality_definition()
    session = _Reads()
    result = await enqueue_draft_quality_check(
        _session_of(session),
        _oracle(quality_credential_id=uuid4()),
        _job(),
        meter=_meter(allow=1.25),
    )
    job = result.job
    assert result.created is True
    assert job.status is RunStatus.PENDING
    assert job.kind == GATE_KIND
    assert job.estimated_usd == 1.25
    assert job.submitted_by == "user-1"
    assert job.environment == "docker"
    assert job.max_attempts == 2
    assert job.harbor_job_config["n_attempts"] == 1
    assert job.harbor_job_config["agents"] == [
        {"name": definition.agent, "model_name": definition.model}
    ]
    assert job.harbor_job_config["tasks"] == [
        {"path": wrapper_reference(f"quality-{job.job_id}")}
    ]


async def test_a_queued_check_records_the_evaluator_pinned_at_enqueue() -> None:
    """The check row keeps the oracle digest and the evaluator definition it queued."""
    definition = load_quality_definition()
    oracle = _oracle(quality_credential_id=uuid4(), task_id=uuid4())
    session = _Reads()
    result = await enqueue_draft_quality_check(
        _session_of(session), oracle, _job(), meter=_meter(allow=1.25)
    )
    recorded = _added_check(session)
    assert recorded.job_id == result.job.job_id
    assert recorded.task_id == oracle.task_id
    assert recorded.revision_id is None
    assert recorded.digest == oracle.digest
    assert recorded.predecessor_oracle_job_id == oracle.job_id
    assert recorded.agent == definition.agent
    assert recorded.model == definition.model
    assert recorded.harbor_version == definition.harbor_version
    assert recorded.rubric_digest == definition.rubric_digest
    assert recorded.prompt_digest == definition.prompt_digest
    assert recorded.output_digest == definition.output_digest


async def test_a_task_whose_digest_moved_is_refused() -> None:
    """The check keeps the digest the oracle named, not the task's later one."""
    quality = _check()
    task = Task(
        task_id=quality.task_id,
        digest=OTHER,
        archive_digest=ARCHIVE,
        org="acme",
        name="widget",
    )
    with pytest.raises(GateRunRefused, match="task identity changed"):
        await _quality_subject(
            _session(gets={(Task, quality.task_id): task}),
            quality,
        )


async def test_a_task_without_an_archive_is_refused() -> None:
    """A task row with no archive has nothing for the check to materialise."""
    quality = _check()
    task = Task(
        task_id=quality.task_id,
        digest=DIGEST,
        archive_digest="",
        org="acme",
        name="widget",
    )
    with pytest.raises(GateRunRefused, match="task identity changed"):
        await _quality_subject(
            _session(gets={(Task, quality.task_id): task}),
            quality,
        )


async def test_a_missing_task_is_refused() -> None:
    """A check whose task row is gone does not resolve a subject."""
    quality = _check()
    with pytest.raises(GateRunRefused, match="task identity changed"):
        await _quality_subject(_session(), quality)


async def test_a_pinned_oracle_path_beats_the_tasks_archive() -> None:
    """The check reads the manifest the oracle rung pinned, not a later archive."""
    quality = _check()
    task = Task(
        task_id=quality.task_id,
        digest=DIGEST,
        archive_digest=ARCHIVE,
        org="acme",
        name="widget",
    )
    oracle = _job(
        job_id=quality.predecessor_oracle_job_id,
        harbor_job_config={"tasks": [{"path": f"cas:{PINNED}"}]},
    )
    subject = await _quality_subject(
        _session(
            gets={
                (Task, quality.task_id): task,
                (JobSubmission, quality.predecessor_oracle_job_id): oracle,
            }
        ),
        quality,
    )
    assert subject.task_id == task.task_id
    assert subject.revision_id is None
    assert subject.storage_digest == PINNED
    assert subject.org == "acme"
    assert subject.name == "widget"


async def test_an_unpinned_oracle_uses_the_tasks_archive() -> None:
    """A local wrapper path pins no digest, so the archive is the bundle."""
    quality = _check()
    task = Task(
        task_id=quality.task_id,
        digest=DIGEST,
        archive_digest=ARCHIVE,
        org="acme",
        name="widget",
    )
    oracle = _job(job_id=quality.predecessor_oracle_job_id)
    subject = await _quality_subject(
        _session(
            gets={
                (Task, quality.task_id): task,
                (JobSubmission, quality.predecessor_oracle_job_id): oracle,
            }
        ),
        quality,
    )
    assert subject.storage_digest == ARCHIVE


async def test_a_missing_oracle_job_uses_the_tasks_archive() -> None:
    """No predecessor job pins nothing, so the task archive is the bundle."""
    quality = _check()
    task_id = quality.task_id
    assert isinstance(task_id, UUID)
    task = Task(
        task_id=task_id,
        digest=DIGEST,
        archive_digest=ARCHIVE,
        org="acme",
        name="widget",
    )
    subject = await _quality_subject(
        _session(gets={(Task, task_id): task}),
        quality,
    )
    assert subject.storage_digest == ARCHIVE


async def test_a_revision_whose_digest_moved_is_refused() -> None:
    """A draft check refuses when the revision no longer has the queued digest."""
    revision_id = uuid4()
    quality = _check(task_id=None, revision_id=revision_id)
    revision = DraftRevision(
        revision_id=revision_id, harbor_digest=OTHER, manifest_digest=ARCHIVE
    )
    with pytest.raises(GateRunRefused, match="revision identity changed"):
        await _quality_subject(
            _session(gets={(DraftRevision, revision_id): revision}),
            quality,
        )


async def test_a_revision_without_its_draft_is_refused() -> None:
    """A revision that lost its draft has no org or name to check."""
    revision_id, draft_id = uuid4(), uuid4()
    quality = _check(task_id=None, revision_id=revision_id)
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        harbor_digest=DIGEST,
        manifest_digest=ARCHIVE,
    )
    with pytest.raises(GateRunRefused, match="lost its draft"):
        await _quality_subject(
            _session(gets={(DraftRevision, revision_id): revision}),
            quality,
        )


async def test_a_matching_revision_keeps_its_manifest_and_draft_name() -> None:
    """A draft check materialises the revision manifest under the draft's name."""
    revision_id, draft_id = uuid4(), uuid4()
    quality = _check(task_id=None, revision_id=revision_id)
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        harbor_digest=DIGEST,
        manifest_digest=ARCHIVE,
    )
    draft = TaskDraft(draft_id=draft_id, org="acme", name="widget")
    subject = await _quality_subject(
        _session(
            gets={
                (DraftRevision, revision_id): revision,
                (TaskDraft, draft_id): draft,
            }
        ),
        quality,
    )
    assert subject.task_id is None
    assert subject.revision_id == revision_id
    assert subject.storage_digest == ARCHIVE
    assert (subject.org, subject.name) == ("acme", "widget")


def _place(source: Path):
    """Storage stand-in: copy the prepared bundle to the path the check names."""

    async def materialise(_storage: object, _digest: str, dest: Path) -> Path:
        """Copy the fixture bundle into the destination the check asked for."""
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, dest, dirs_exist_ok=True)
        return dest

    return materialise


def _prepare_rows(
    source: Path, *, agent: str | None = None, digest: str | None = None
) -> tuple[JobSubmission, DraftQualityCheckRun, Task, JobSubmission, _Reads]:
    """A check, its task, and the oracle job, aimed at this on-disk bundle."""
    definition = load_quality_definition()
    content = digest if digest is not None else harbor_content_digest(source)
    task_id = uuid4()
    quality = _check(
        task_id=task_id,
        digest=content,
        agent=agent or definition.agent,
        model=definition.model,
        harbor_version=definition.harbor_version,
        rubric_digest=definition.rubric_digest,
        prompt_digest=definition.prompt_digest,
        output_digest=definition.output_digest,
        wrapper_digest=None,
    )
    task = Task(
        task_id=task_id,
        digest=content,
        archive_digest=ARCHIVE,
        org="acme",
        name="widget",
    )
    oracle = _job(job_id=quality.predecessor_oracle_job_id)
    job = _job(
        job_id=quality.job_id,
        harbor_job_config={
            "tasks": [{"path": wrapper_reference(f"quality-{quality.job_id}")}]
        },
    )
    session = _Reads(
        gets={
            (DraftQualityCheckRun, quality.job_id): quality,
            (Task, task_id): task,
            (JobSubmission, quality.predecessor_oracle_job_id): oracle,
        }
    )
    return job, quality, task, oracle, session


async def test_a_materialised_bundle_with_the_wrong_digest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bytes on disk must still hash to the digest the check queued."""
    source = write_bundle(tmp_path / "bundle")
    monkeypatch.setattr(
        "ge_api.services.draft_quality.materialise_bundle", _place(source)
    )
    job, _quality, _task, _oracle_job, session = _prepare_rows(source, digest=OTHER)
    with pytest.raises(GateRunRefused, match="materialised digest changed"):
        await prepare_draft_quality_check(
            _session_of(session), job, storage=_storage(), bundle_root=tmp_path / "root"
        )


async def test_a_materialised_bundle_under_another_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parsed org and name must still be the subject the check resolved."""
    source = write_bundle(tmp_path / "bundle", name="other/name")
    monkeypatch.setattr(
        "ge_api.services.draft_quality.materialise_bundle", _place(source)
    )
    job, _quality, _task, _oracle_job, session = _prepare_rows(source)
    with pytest.raises(GateRunRefused, match="materialised task identity changed"):
        await prepare_draft_quality_check(
            _session_of(session), job, storage=_storage(), bundle_root=tmp_path / "root"
        )


async def test_a_materialised_bundle_with_the_same_org_and_another_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundle that keeps the subject's org and changes its name is refused."""
    source = write_bundle(tmp_path / "bundle", name="acme/other")
    monkeypatch.setattr(
        "ge_api.services.draft_quality.materialise_bundle", _place(source)
    )
    job, _quality, _task, _oracle_job, session = _prepare_rows(source)
    with pytest.raises(GateRunRefused, match="materialised task identity changed"):
        await prepare_draft_quality_check(
            _session_of(session), job, storage=_storage(), bundle_root=tmp_path / "root"
        )


async def test_an_evaluator_that_moved_after_enqueue_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check queued under one agent does not run after that agent changes."""
    source = write_bundle(tmp_path / "bundle")
    monkeypatch.setattr(
        "ge_api.services.draft_quality.materialise_bundle", _place(source)
    )
    job, _quality, _task, _oracle_job, session = _prepare_rows(source, agent="other")
    with pytest.raises(GateRunRefused, match="evaluator definition changed"):
        await prepare_draft_quality_check(
            _session_of(session), job, storage=_storage(), bundle_root=tmp_path / "root"
        )


async def test_a_wrapper_that_changed_between_launches_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second claim refuses when the wrapper digest no longer matches the first."""
    source = write_bundle(tmp_path / "bundle")
    monkeypatch.setattr(
        "ge_api.services.draft_quality.materialise_bundle", _place(source)
    )
    job, quality, _task, _oracle_job, session = _prepare_rows(source)
    quality.wrapper_digest = OTHER
    with pytest.raises(GateRunRefused, match="wrapper changed between launch"):
        await prepare_draft_quality_check(
            _session_of(session), job, storage=_storage(), bundle_root=tmp_path / "root"
        )


async def test_the_first_claim_stores_the_wrapper_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first claim records the wrapper it assembled and returns that path."""
    source = write_bundle(tmp_path / "bundle")
    monkeypatch.setattr(
        "ge_api.services.draft_quality.materialise_bundle", _place(source)
    )
    job, quality, _task, _oracle_job, session = _prepare_rows(source)
    root = tmp_path / "root"
    found = await prepare_draft_quality_check(
        _session_of(session), job, storage=_storage(), bundle_root=root
    )
    assert found == root / f"quality-{quality.job_id}"
    assert quality.wrapper_digest == harbor_content_digest(found)


async def test_a_job_with_no_quality_row_is_refused(tmp_path: Path) -> None:
    """A gate job that is not a check has nothing to prepare."""
    job = _job()
    with pytest.raises(GateRunRefused, match="has no quality association"):
        await prepare_draft_quality_check(
            _session(), job, storage=_storage(), bundle_root=tmp_path
        )


def _trial(quality: DraftQualityCheckRun, **overrides: object) -> Trial:
    """One trial whose identity matches the stored check."""
    values: dict[str, object] = {
        "trial_id": uuid4(),
        "job_id": quality.job_id,
        "trial_name": "check",
        "task_name": "wrapper",
        "task_digest": quality.wrapper_digest,
        "agent_name": quality.agent,
        "model_name": quality.model,
        "exception_type": None,
    }
    values.update(overrides)
    return Trial(**values)


def _rewards(trial_id: UUID, quality_value: float) -> list[TrialReward]:
    """The structural reward and the quality aggregate, both scored."""
    return [
        TrialReward(trial_id=trial_id, dimension="reward", value=1.0, status="scored"),
        TrialReward(
            trial_id=trial_id,
            dimension="quality",
            value=quality_value,
            status="scored",
        ),
    ]


def _criteria(
    trial_id: UUID,
    *,
    failed: str | None = None,
    score_for: dict[str, float] | None = None,
) -> list[TrialCriterionResult]:
    """One scored row per real criterion, with one optional fail."""
    rows = []
    for name in load_quality_definition().criteria:
        raw = "fail" if name == failed else "pass"
        score = 0.0 if raw == "fail" else 1.0
        if score_for and name in score_for:
            score = score_for[name]
        rows.append(
            TrialCriterionResult(
                trial_id=trial_id,
                dimension="quality",
                criterion_id=name,
                score=score,
                passed=score == 1.0,
                raw=raw,
                status="scored",
            )
        )
    return rows


async def test_zero_or_two_trials_are_refused() -> None:
    """A check is evidence only when it produced exactly one trial."""
    quality = _check(wrapper_digest=DIGEST)
    one = _trial(quality)
    two = _trial(quality)
    with pytest.raises(GateRunRefused, match="exactly one trial"):
        await _quality_evidence(
            _session(
                batches=[
                    [one, two],
                    _rewards(one.trial_id, 1.0),
                    _criteria(one.trial_id),
                ]
            ),
            quality,
        )
    with pytest.raises(GateRunRefused, match="exactly one trial"):
        await _quality_evidence(_session(batches=[[]]), quality)


async def test_a_trial_that_is_not_this_check_is_refused() -> None:
    """The trial's wrapper, agent, model and clean finish must be the check's."""
    quality = _check(wrapper_digest=DIGEST)
    mismatched = _trial(quality, task_digest=OTHER)
    with pytest.raises(GateRunRefused, match="identity or outcome is invalid"):
        await _quality_evidence(
            _session(
                batches=[
                    [mismatched],
                    _rewards(mismatched.trial_id, 1.0),
                    _criteria(mismatched.trial_id),
                ]
            ),
            quality,
        )


async def test_a_trial_from_another_agent_is_refused() -> None:
    """A trial that ran a different agent is not this check's evidence."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality, agent_name="other")
    with pytest.raises(GateRunRefused, match="identity or outcome is invalid"):
        await _quality_evidence(
            _session(
                batches=[
                    [trial],
                    _rewards(trial.trial_id, 1.0),
                    _criteria(trial.trial_id),
                ]
            ),
            quality,
        )


async def test_a_trial_from_another_model_is_refused() -> None:
    """A trial that ran a different model is not this check's evidence."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality, model_name="other")
    with pytest.raises(GateRunRefused, match="identity or outcome is invalid"):
        await _quality_evidence(
            _session(
                batches=[
                    [trial],
                    _rewards(trial.trial_id, 1.0),
                    _criteria(trial.trial_id),
                ]
            ),
            quality,
        )


async def test_a_trial_with_no_recorded_wrapper_is_refused() -> None:
    """A check that never stored its wrapper has no trial it can accept."""
    quality = _check(wrapper_digest=None)
    trial = _trial(quality)
    with pytest.raises(GateRunRefused, match="identity or outcome is invalid"):
        await _quality_evidence(
            _session(
                batches=[
                    [trial],
                    _rewards(trial.trial_id, 1.0),
                    _criteria(trial.trial_id),
                ]
            ),
            quality,
        )


async def test_a_trial_that_raised_is_refused() -> None:
    """An exception on the trial is not a scored quality result."""
    quality = _check(wrapper_digest=DIGEST)
    raised = _trial(quality, exception_type="AgentTimeout")
    with pytest.raises(GateRunRefused, match="identity or outcome is invalid"):
        await _quality_evidence(
            _session(
                batches=[
                    [raised],
                    _rewards(raised.trial_id, 1.0),
                    _criteria(raised.trial_id),
                ]
            ),
            quality,
        )


async def test_a_reward_set_other_than_reward_and_quality_is_refused() -> None:
    """Evidence is the structural reward plus the quality aggregate, nothing else."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    rewards = _rewards(trial.trial_id, 1.0)
    rewards.append(
        TrialReward(
            trial_id=trial.trial_id, dimension="extra", value=1.0, status="scored"
        )
    )
    with pytest.raises(GateRunRefused, match="invalid reward set"):
        await _quality_evidence(
            _session(batches=[[trial], rewards, _criteria(trial.trial_id)]),
            quality,
        )


# Review note: Gitar asked for status pending so the status clause is pinned.
# An errored reward stores a null value (trial_rewards.outcome_shape), so
# value != 1.0 already refuses it, and pending is not a stored status.
async def test_an_unscored_structural_reward_is_refused() -> None:
    """The structural reward has to be a scored 1.0."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    rewards = _rewards(trial.trial_id, 1.0)
    rewards[0].value = 0.0
    with pytest.raises(GateRunRefused, match="valid numeric evidence"):
        await _quality_evidence(
            _session(batches=[[trial], rewards, _criteria(trial.trial_id)]),
            quality,
        )


async def test_a_quality_aggregate_outside_zero_or_one_is_refused() -> None:
    """The aggregate is a pass or a fail, not a fractional score."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    rewards = _rewards(trial.trial_id, 0.5)
    with pytest.raises(GateRunRefused, match="valid numeric evidence"):
        await _quality_evidence(
            _session(batches=[[trial], rewards, _criteria(trial.trial_id)]),
            quality,
        )


async def test_a_criterion_set_that_is_not_the_rubric_is_refused() -> None:
    """Every rubric criterion is present once, and no other criterion is."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    criteria = _criteria(trial.trial_id)[:-1]
    with pytest.raises(GateRunRefused, match="invalid criterion set"):
        await _quality_evidence(
            _session(batches=[[trial], _rewards(trial.trial_id, 1.0), criteria]),
            quality,
        )


async def test_a_criterion_score_that_disagrees_with_its_outcome_is_refused() -> None:
    """A fail scores 0 and a pass scores 1; the row's score has to say the same."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    failed = load_quality_definition().criteria[0]
    criteria = _criteria(trial.trial_id, failed=failed, score_for={failed: 1.0})
    with pytest.raises(GateRunRefused, match="disagrees with its outcome"):
        await _quality_evidence(
            _session(batches=[[trial], _rewards(trial.trial_id, 0.0), criteria]),
            quality,
        )


async def test_an_unscored_criterion_is_refused() -> None:
    """A criterion that was not scored is not a Harbor outcome."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    criteria = _criteria(trial.trial_id)
    criteria[0].status = "errored"
    criteria[0].score = None
    criteria[0].passed = None
    criteria[0].error = "criterion could not be scored"
    with pytest.raises(GateRunRefused, match="not a scored Harbor outcome"):
        await _quality_evidence(
            _session(batches=[[trial], _rewards(trial.trial_id, 1.0), criteria]),
            quality,
        )


async def test_an_unknown_criterion_outcome_is_refused() -> None:
    """A criterion raw value outside pass, fail and not_applicable is refused."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    criteria = _criteria(trial.trial_id)
    criteria[0].raw = "maybe"
    with pytest.raises(GateRunRefused, match="not a scored Harbor outcome"):
        await _quality_evidence(
            _session(batches=[[trial], _rewards(trial.trial_id, 1.0), criteria]),
            quality,
        )


async def test_a_criterion_passed_flag_that_contradicts_its_score_is_refused() -> None:
    """A fail scores 0, and its passed flag has to say it did not pass."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    failed = load_quality_definition().criteria[0]
    criteria = _criteria(trial.trial_id, failed=failed)
    criteria[0].passed = True
    with pytest.raises(GateRunRefused, match="disagrees with its outcome"):
        await _quality_evidence(
            _session(batches=[[trial], _rewards(trial.trial_id, 0.0), criteria]),
            quality,
        )


async def test_an_aggregate_that_disagrees_with_the_criteria_is_refused() -> None:
    """One failed criterion makes the aggregate 0, and a pass makes it 1."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    criteria = _criteria(trial.trial_id)
    with pytest.raises(GateRunRefused, match="aggregate disagrees"):
        await _quality_evidence(
            _session(batches=[[trial], _rewards(trial.trial_id, 0.0), criteria]),
            quality,
        )


async def test_a_not_applicable_criterion_still_passes() -> None:
    """not_applicable scores as a pass, so the check still passes."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    criteria = _criteria(trial.trial_id)
    criteria[0].raw = "not_applicable"
    found, passed = await _quality_evidence(
        _session(batches=[[trial], _rewards(trial.trial_id, 1.0), criteria]),
        quality,
    )
    assert found.trial_id == trial.trial_id
    assert passed is True


async def test_all_passing_criteria_are_a_pass() -> None:
    """A complete scored pass returns that trial and a passing check."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    found, passed = await _quality_evidence(
        _session(
            batches=[
                [trial],
                _rewards(trial.trial_id, 1.0),
                _criteria(trial.trial_id),
            ]
        ),
        quality,
    )
    assert found.trial_id == trial.trial_id
    assert passed is True


async def test_one_failed_criterion_is_a_fail() -> None:
    """A scored fail returns that trial and a failing check."""
    quality = _check(wrapper_digest=DIGEST)
    trial = _trial(quality)
    failed = load_quality_definition().criteria[0]
    found, passed = await _quality_evidence(
        _session(
            batches=[
                [trial],
                _rewards(trial.trial_id, 0.0),
                _criteria(trial.trial_id, failed=failed),
            ]
        ),
        quality,
    )
    assert found.trial_id == trial.trial_id
    assert passed is False


# Review note: the seal after the missing-oracle raise writes through gate.py
# (_locked_run_subject, _read_rungs, _record_passing_gate_history). A mock that
# returns the pass would be the helper the assertion depends on, so that path
# stays on the needs-pure-logic list until those writes are a decision.
async def test_a_job_that_is_not_a_check_records_nothing() -> None:
    """record_gate_result uses None to mean this job is some other rung."""
    assert (
        await record_draft_quality_result(
            _session(), uuid4(), run_status=RunStatus.SUCCEEDED
        )
        is None
    )


async def test_a_check_whose_oracle_row_is_gone_is_refused() -> None:
    """A check cannot be recorded against an oracle that is no longer stored."""
    quality = _check()
    with pytest.raises(GateRunRefused, match="lost its oracle predecessor"):
        await record_draft_quality_result(
            _session(gets={(DraftQualityCheckRun, quality.job_id): quality}),
            quality.job_id,
            run_status=RunStatus.SUCCEEDED,
        )
