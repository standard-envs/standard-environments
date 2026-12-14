"""Unit tests for validity gate enqueue, preparation, and result reading."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    JobCredential,
    JobEnv,
    JobSubmission,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
    UserCredential,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services import gate as gate_svc
from ge_api.services.authoring import AuthoringConflict
from ge_api.services.credentials import CredentialUnusable
from ge_core.bundle import CorruptBundleObject
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.market import CredentialSource
from ge_core.models.task import GateError, GateRung
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, CostMeter, SpendRefused
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
ARCHIVE_DIGEST = "sha256:" + "c" * 64
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class _ExecuteResult:
    """Minimal synchronous SQLAlchemy Result stub for mocked session calls."""

    def __init__(self, *, rows: list | None = None, single: object = None) -> None:
        """Store stub query rows or a single scalar/tuple result."""
        self._rows = rows if rows is not None else []
        self._single = single

    def all(self) -> list:
        """Return all rows."""
        return self._rows

    def scalars(self) -> list:
        """Return scalar rows."""
        return self._rows

    def one_or_none(self) -> object:
        """Return one row or None."""
        return self._single

    def scalar_one_or_none(self) -> object:
        """Return one scalar or None."""
        return self._single


class _FakeMeter:
    """Stub CostMeter returning a fixed CeilingDecision."""

    def __init__(self, *, allowed: bool = True, reason: str | None = None) -> None:
        """Configure the fixed ceiling decision returned by check_ceiling."""
        self._allowed = allowed
        self._reason = reason

    async def check_ceiling(
        self, *, user_id: str, estimated_usd: float
    ) -> CeilingDecision:
        """Return a deterministic ceiling check decision."""
        return CeilingDecision(
            allowed=self._allowed,
            estimated_usd=estimated_usd,
            remaining_usd=10.0 if self._allowed else 0.0,
            reason=self._reason,
        )


def _session(mapping: dict[tuple[type, object], object] | None = None) -> AsyncMock:
    """Build an AsyncSession mock with sync add() and keyed get()."""
    session = AsyncMock()
    rows = mapping or {}
    session.get.side_effect = lambda model, key: rows.get((model, key))
    session.get_one.side_effect = lambda model, key: rows[(model, key)]
    added: list[object] = []

    def _add(obj: object) -> None:
        """Record added rows and assign JobSubmission IDs on insert."""
        if isinstance(obj, JobSubmission) and obj.job_id is None:
            obj.job_id = uuid4()
        added.append(obj)

    session.add = MagicMock(side_effect=_add)
    session.added = added
    return session


def _meter(*, allowed: bool = True, reason: str | None = None) -> CostMeter:
    """Return a _FakeMeter typed as CostMeter."""
    return cast(CostMeter, _FakeMeter(allowed=allowed, reason=reason))


def _storage() -> ObjectStorage:
    """Return a dummy ObjectStorage placeholder."""
    return cast(ObjectStorage, object())


def _subject(
    *,
    task_id: UUID | None = None,
    draft_revision_id: UUID | None = None,
    archive_digest: str = ARCHIVE_DIGEST,
) -> gate_svc._GateSubject:
    """Construct a _GateSubject."""
    return gate_svc._GateSubject(
        task_id=task_id,
        draft_revision_id=draft_revision_id,
        digest=DIGEST,
        archive_digest=archive_digest,
        org="acme",
        name="widget",
    )


def _task(
    *,
    task_id: UUID | None = None,
    digest: str = DIGEST,
    archive_digest: str | None = ARCHIVE_DIGEST,
) -> Task:
    """Construct a real Task row."""
    return Task(
        task_id=task_id or uuid4(),
        org="acme",
        name="widget",
        version=1,
        digest=digest,
        archive_digest=archive_digest,
        contributor_id="user-1",
    )


def _draft(*, draft_id: UUID | None = None, rev_id: UUID | None = None) -> TaskDraft:
    """Construct a real TaskDraft row."""
    return TaskDraft(
        draft_id=draft_id or uuid4(),
        contributor_id="user-1",
        org="acme",
        name="widget",
        current_revision_id=rev_id or uuid4(),
    )


def _revision(
    draft_id: UUID,
    *,
    revision_id: UUID | None = None,
    harbor_digest: str = DIGEST,
    manifest_digest: str = ARCHIVE_DIGEST,
) -> DraftRevision:
    """Construct a real DraftRevision row."""
    return DraftRevision(
        revision_id=revision_id or uuid4(),
        draft_id=draft_id,
        sequence=1,
        manifest_digest=manifest_digest,
        harbor_digest=harbor_digest,
        created_by="user-1",
    )


def _credential(
    *, user_id: str = "user-1", credential_id: UUID | None = None
) -> UserCredential:
    """Construct a real UserCredential row."""
    return UserCredential(
        credential_id=credential_id or uuid4(),
        user_id=user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-sub",
        secret_ref="file:abc",
        fingerprint="fp-1",
        hint="sk-ant-...1234",
    )


def _job(
    *,
    job_id: UUID | None = None,
    submitted_by: str | None = "user-1",
    environment: str = "docker",
    estimated_usd: float | None = 0.0,
    max_attempts: int = 3,
    status: RunStatus = RunStatus.PENDING,
    env: list[JobEnv] | None = None,
    credentials: list[JobCredential] | None = None,
) -> JobSubmission:
    """Construct a real JobSubmission row."""
    return JobSubmission(
        job_id=job_id or uuid4(),
        kind=gate_svc.GATE_KIND,
        submitted_by=submitted_by,
        status=status,
        environment=environment,
        estimated_usd=estimated_usd,
        max_attempts=max_attempts,
        env=env or [],
        credentials=credentials or [],
        harbor_job_config=gate_svc.gate_job_config(
            f"cas:{ARCHIVE_DIGEST}", GateRung.NOP
        ),
    )


def _gate_run(
    *,
    job_id: UUID | None = None,
    task_id: UUID | None = None,
    draft_revision_id: UUID | None = None,
    digest: str = DIGEST,
    rung: GateRung | None = GateRung.NOP,
    oracle_authorized: bool = True,
    predecessor_job_id: UUID | None = None,
    quality_estimated_usd: float | None = None,
    quality_credential_id: UUID | None = None,
    result_recorded_at: datetime | None = None,
) -> ValidityGateRun:
    """Construct a real ValidityGateRun row."""
    return ValidityGateRun(
        job_id=job_id or uuid4(),
        task_id=task_id,
        draft_revision_id=draft_revision_id,
        digest=digest,
        rung=rung,
        oracle_authorized=oracle_authorized,
        predecessor_job_id=predecessor_job_id,
        quality_estimated_usd=quality_estimated_usd,
        quality_credential_id=quality_credential_id,
        result_recorded_at=result_recorded_at,
    )


def _trial(
    *,
    job_id: UUID,
    agent_name: str = "nop",
    exception_type: str | None = None,
    started_at: datetime = T0,
    finished_at: datetime | None = None,
    harbor_payload: dict | None = None,
) -> Trial:
    """Construct a real Trial row."""
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=f"{agent_name}__1",
        task_name="acme/widget",
        agent_name=agent_name,
        exception_type=exception_type,
        started_at=started_at,
        finished_at=finished_at,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload=harbor_payload or {},
    )


def _reward(
    trial_id: UUID,
    *,
    dimension: str = "reward",
    value: float | None = 1.0,
    status: str = RewardStatus.SCORED.value,
    error: str | None = None,
    kind: str | None = None,
    attempts: int | None = None,
) -> TrialReward:
    """Construct a real TrialReward row."""
    return TrialReward(
        trial_id=trial_id,
        dimension=dimension,
        value=value,
        status=status,
        error=error,
        kind=kind,
        attempts=attempts,
    )


def _quality_check(
    *, job_id: UUID, rev_id: UUID | None = None, oracle_job_id: UUID
) -> DraftQualityCheckRun:
    """Construct a real DraftQualityCheckRun row."""
    return DraftQualityCheckRun(
        job_id=job_id,
        task_id=uuid4() if rev_id is None else None,
        revision_id=rev_id,
        digest=DIGEST,
        predecessor_oracle_job_id=oracle_job_id,
        harbor_version="0.21.0",
        agent="claude-code",
        model="anthropic/claude-sonnet-5-5",
        rubric_digest=DIGEST,
        prompt_digest=DIGEST,
        output_digest=DIGEST,
    )


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def test_gate_job_config_sets_single_agent_single_attempt() -> None:
    """Gate job config pins n_attempts=1 and one agent matching the rung."""
    assert gate_svc.gate_job_config("cas:sha256:abc", GateRung.ORACLE) == {
        "n_attempts": 1,
        "agents": [{"name": "oracle"}],
        "tasks": [{"path": "cas:sha256:abc"}],
    }


@pytest.mark.parametrize(
    ("run_task_id", "run_rev_id", "run_digest", "expected"),
    [
        (UUID(int=1), None, DIGEST, True),
        (UUID(int=2), None, DIGEST, False),
        (UUID(int=1), UUID(int=9), DIGEST, False),
        (UUID(int=1), None, OTHER_DIGEST, False),
    ],
)
def test_run_matches_subject_checks_all_identity_fields(
    run_task_id: UUID | None,
    run_rev_id: UUID | None,
    run_digest: str,
    expected: bool,
) -> None:
    """Subject match requires task_id, draft_revision_id, and digest equality."""
    run = _gate_run(
        task_id=run_task_id, draft_revision_id=run_rev_id, digest=run_digest
    )
    assert gate_svc._run_matches_subject(run, _subject(task_id=UUID(int=1))) is expected


def test_check_draft_identity_skips_when_draft_is_none(monkeypatch) -> None:
    """Non-draft task runs return without hashing or parsing."""
    monkeypatch.setattr(
        gate_svc,
        "harbor_content_digest",
        lambda _r: (_ for _ in ()).throw(AssertionError("unexpected hash")),
    )
    gate_svc._check_draft_identity(Path("/tmp/x"), _gate_run(), None)


def test_check_draft_identity_refuses_digest_and_name_mismatch(monkeypatch) -> None:
    """Draft identity refuses either digest drift or task name/org drift."""
    draft = _draft()
    run = _gate_run(draft_revision_id=uuid4(), digest=DIGEST)

    monkeypatch.setattr(gate_svc, "harbor_content_digest", lambda _r: OTHER_DIGEST)
    with pytest.raises(gate_svc.GateRunRefused, match="materialised digest"):
        gate_svc._check_draft_identity(Path("/tmp/x"), run, draft)

    monkeypatch.setattr(gate_svc, "harbor_content_digest", lambda _r: DIGEST)
    monkeypatch.setattr(
        gate_svc,
        "parse_bundle",
        lambda _r: SimpleNamespace(org="other", name="widget"),
    )
    with pytest.raises(gate_svc.GateRunRefused, match="identity changed"):
        gate_svc._check_draft_identity(Path("/tmp/x"), run, draft)

    monkeypatch.setattr(
        gate_svc,
        "parse_bundle",
        lambda _r: SimpleNamespace(org="acme", name="gadget"),
    )
    with pytest.raises(gate_svc.GateRunRefused, match="identity changed"):
        gate_svc._check_draft_identity(Path("/tmp/x"), run, draft)

    monkeypatch.setattr(
        gate_svc,
        "parse_bundle",
        lambda _r: SimpleNamespace(org="acme", name="widget"),
    )
    gate_svc._check_draft_identity(Path("/tmp/x"), run, draft)


@pytest.mark.parametrize(
    ("rung", "nop_reward", "nop_exc", "gate_error", "expected"),
    [
        (GateRung.NOP, 0.0, 0, None, True),
        (GateRung.ORACLE, 0.0, 0, None, False),
        (GateRung.NOP, 0.0, 0, GateError.HARNESS_ERROR, False),
        (GateRung.NOP, 0.0, 1, None, False),
        (GateRung.NOP, 1.0, 0, None, False),
    ],
)
def test_should_climb_requires_clean_zero_nop(
    rung: GateRung | None,
    nop_reward: float | None,
    nop_exc: int | None,
    gate_error: GateError | None,
    expected: bool,
) -> None:
    """Only an error-free nop scoring 0.0 climbs to oracle."""
    rungs = {"nop": gate_svc.RungResult(reward=nop_reward, exceptions=nop_exc)}
    assert gate_svc._should_climb(rung, rungs, gate_error) is expected


@pytest.mark.parametrize(
    (
        "rung",
        "task_id",
        "quality_usd",
        "oracle_reward",
        "oracle_exc",
        "gate_error",
        "expected",
    ),
    [
        (GateRung.ORACLE, UUID(int=1), 0.5, 1.0, 0, None, True),
        (GateRung.ORACLE, None, None, 1.0, 0, None, True),
        (GateRung.NOP, UUID(int=1), 0.5, 1.0, 0, None, False),
        (GateRung.ORACLE, UUID(int=1), 0.5, 1.0, 0, GateError.HARNESS_ERROR, False),
        (GateRung.ORACLE, UUID(int=1), None, 1.0, 0, None, False),
        (GateRung.ORACLE, UUID(int=1), 0.5, 1.0, 1, None, False),
        (GateRung.ORACLE, UUID(int=1), 0.5, 0.5, 0, None, False),
    ],
)
def test_should_check_requires_budgeted_clean_oracle_for_tasks(
    rung: GateRung,
    task_id: UUID | None,
    quality_usd: float | None,
    oracle_reward: float | None,
    oracle_exc: int | None,
    gate_error: GateError | None,
    expected: bool,
) -> None:
    """Only a clean 1.0 oracle chains check, and tasks require quality_estimated_usd."""
    run = _gate_run(
        task_id=task_id,
        draft_revision_id=None if task_id else UUID(int=2),
        rung=rung,
        quality_estimated_usd=quality_usd,
    )
    rungs = {"oracle": gate_svc.RungResult(reward=oracle_reward, exceptions=oracle_exc)}
    assert gate_svc._should_check(run, rungs, gate_error) is expected


def test_classify_formats_trial_name_and_exception() -> None:
    """_classify delegates exception classification and formats trial detail."""
    trial = _trial(job_id=uuid4(), agent_name="nop")
    code, detail = gate_svc._classify("DockerPullError", trial)
    assert code is GateError.IMAGE_UNRESOLVABLE
    assert detail == f"{trial.trial_name}: DockerPullError"


@pytest.mark.parametrize(
    ("rungs", "run_status", "run_error", "expected_code", "expected_detail"),
    [
        (
            {"nop": gate_svc.RungResult(reward=0.0, exceptions=0)},
            RunStatus.SUCCEEDED,
            None,
            None,
            None,
        ),
        (
            {
                "nop": gate_svc.RungResult(
                    exceptions=1, error=GateError.VERIFIER_FAILED, detail="boom"
                ),
                "oracle": gate_svc.RungResult(
                    exceptions=1, error=GateError.JUDGE_UNAVAILABLE, detail="later"
                ),
            },
            RunStatus.FAILED,
            None,
            GateError.VERIFIER_FAILED,
            "boom",
        ),
        (
            {"nop": gate_svc.RungResult()},
            RunStatus.FAILED,
            None,
            GateError.HARNESS_ERROR,
            "no nop trial; harbor run finished failed",
        ),
        (
            {"nop": gate_svc.RungResult()},
            RunStatus.CANCELLED,
            "x" * 2100,
            GateError.HARNESS_ERROR,
            "x" * 2000,
        ),
    ],
)
def test_rung_failure_selects_first_error_or_harness_fallback(
    rungs: dict[str, gate_svc.RungResult],
    run_status: RunStatus,
    run_error: str | None,
    expected_code: GateError | None,
    expected_detail: str | None,
) -> None:
    """_rung_failure picks the first non-answering rung or truncates run_error."""
    ran = [GateRung[k.upper()] for k in rungs]
    assert gate_svc._rung_failure(rungs, ran, run_status, run_error) == (
        expected_code,
        expected_detail,
    )


# --------------------------------------------------------------------------
# Credential, projection, lock, and trial reading
# --------------------------------------------------------------------------


async def test_quality_check_credential_id_returns_or_refuses(monkeypatch) -> None:
    """quality_check_credential_id requires an AGENT credential for QUALITY_AGENT."""
    cred = _credential()
    session = _session()

    monkeypatch.setattr(
        gate_svc, "select_credentials_for_job", AsyncMock(return_value={})
    )
    with pytest.raises(CredentialUnusable, match="claude-code"):
        await gate_svc.quality_check_credential_id(
            session, user_id="user-1", credential_id=None, judge_credential_id=None
        )

    monkeypatch.setattr(
        gate_svc,
        "select_credentials_for_job",
        AsyncMock(return_value={CredentialRole.AGENT: cred}),
    )
    got = await gate_svc.quality_check_credential_id(
        session,
        user_id="user-1",
        credential_id=cred.credential_id,
        judge_credential_id=None,
    )
    assert got == cred.credential_id


async def test_gate_projection_dispatches_on_subject_type() -> None:
    """_gate_projection fetches task or draft gate projection by subject kind."""
    task_id, rev_id = uuid4(), uuid4()
    task_gate = ValidityGateResult(
        task_id=task_id,
        digest=DIGEST,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        checked_at=T0,
        passed=True,
    )
    draft_gate = DraftRevisionGateResult(
        revision_id=rev_id,
        digest=DIGEST,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        checked_at=T0,
        passed=True,
    )
    session = _session(
        {
            (ValidityGateResult, task_id): task_gate,
            (DraftRevisionGateResult, rev_id): draft_gate,
        }
    )

    assert (
        await gate_svc._gate_projection(session, _subject(task_id=task_id)) is task_gate
    )
    assert (
        await gate_svc._gate_projection(session, _subject(draft_revision_id=rev_id))
        is draft_gate
    )


async def test_locked_run_subject_validates_task_and_draft_subjects() -> None:
    """_locked_run_subject checks existence and digest for task and draft runs."""
    task = _task()
    task_run = _gate_run(task_id=task.task_id, digest=task.digest)

    session = _session()
    session.scalar.return_value = None
    with pytest.raises(gate_svc.GateRunRefused, match="task with no bundle"):
        await gate_svc._locked_run_subject(session, task_run)

    session.scalar.return_value = _task(task_id=task.task_id, digest=OTHER_DIGEST)
    with pytest.raises(gate_svc.GateRunRefused, match="now reads"):
        await gate_svc._locked_run_subject(session, task_run)

    session.scalar.return_value = task
    subject = await gate_svc._locked_run_subject(session, task_run)
    assert subject.task_id == task.task_id and subject.archive_digest == ARCHIVE_DIGEST

    draft = _draft()
    rev = _revision(draft.draft_id)
    draft_run = _gate_run(draft_revision_id=rev.revision_id, digest=rev.harbor_digest)

    session = _session()
    session.scalar.return_value = None
    with pytest.raises(gate_svc.GateRunRefused, match="missing draft revision"):
        await gate_svc._locked_run_subject(session, draft_run)

    session.scalar.return_value = rev
    with pytest.raises(gate_svc.GateRunRefused, match="no draft"):
        await gate_svc._locked_run_subject(session, draft_run)

    session = _session({(TaskDraft, draft.draft_id): draft})
    session.scalar.return_value = rev
    draft_subject = await gate_svc._locked_run_subject(session, draft_run)
    assert draft_subject.draft_revision_id == rev.revision_id


async def test_read_rung_exception_trial_short_circuits_rewards() -> None:
    """Trials with exception_type return classified error without reading rewards."""
    exc_trial = _trial(job_id=uuid4(), exception_type="DockerPullError")
    res = await gate_svc._read_rung(_session(), exc_trial)
    assert res.exceptions == 1 and res.error is GateError.IMAGE_UNRESOLVABLE


@pytest.mark.parametrize(
    ("kinds_and_dims", "expected_error", "expected_fragment"),
    [
        (
            [
                ("accuracy", "llm", "judge timeout", 2),
                ("reward", "verifier", "test crash", 1),
            ],
            GateError.VERIFIER_FAILED,
            "dimension reward errored after 1 attempt(s): test crash",
        ),
        (
            [("rubric", "llm", "rate limit", 3)],
            GateError.JUDGE_UNAVAILABLE,
            "dimension rubric errored after 3 attempt(s): rate limit",
        ),
    ],
)
async def test_read_rung_errored_rewards_prioritize_verifier_over_judge(
    kinds_and_dims: list[tuple[str, str, str, int]],
    expected_error: GateError,
    expected_fragment: str,
) -> None:
    """Errored rewards prefer verifier over judge and prefer 'reward' dimension."""
    trial = _trial(job_id=uuid4())
    session = _session()
    session.execute.return_value = _ExecuteResult(
        rows=[
            _reward(
                trial.trial_id,
                dimension=dim,
                value=None,
                status=RewardStatus.ERRORED.value,
                error=err,
                kind=kind,
                attempts=attempts,
            )
            for dim, kind, err, attempts in kinds_and_dims
        ]
    )
    res = await gate_svc._read_rung(session, trial)
    assert res.error is expected_error
    assert expected_fragment in (res.detail or "")


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        ({"verifier_result": {}}, GateError.VERIFIER_FAILED),
        ({}, GateError.REWARD_FILE_MISSING),
    ],
)
async def test_read_rung_empty_rewards_distinguish_verifier_from_missing_file(
    payload: dict, expected_error: GateError
) -> None:
    """Empty rewards check verifier_result presence before reporting missing file."""
    trial = _trial(job_id=uuid4(), harbor_payload=payload)
    session = _session()
    session.execute.return_value = _ExecuteResult(rows=[])
    res = await gate_svc._read_rung(session, trial)
    assert res.exceptions == 1 and res.error is expected_error


async def test_read_rung_scores_single_reward_and_refuses_multi_dimension() -> None:
    """_read_rung scores single rewards and voids multi-dimensional scores."""
    trial = _trial(job_id=uuid4())
    session = _session()
    session.execute.return_value = _ExecuteResult(
        rows=[_reward(trial.trial_id, dimension="reward", value=1.0)]
    )
    ok = await gate_svc._read_rung(session, trial)
    assert ok.reward == 1.0 and ok.exceptions == 0

    session.execute.return_value = _ExecuteResult(
        rows=[
            _reward(trial.trial_id, dimension="a", value=1.0),
            _reward(trial.trial_id, dimension="b", value=0.0),
        ]
    )
    bad = await gate_svc._read_rung(session, trial)
    assert bad.exceptions == 1 and bad.error is GateError.VERIFIER_FAILED


async def test_read_rungs_uses_last_retry_and_leaves_unrun_null() -> None:
    """_read_rungs keeps the latest trial per agent and leaves missing rungs NULL."""
    job_id = uuid4()
    first = _trial(job_id=job_id, agent_name="nop", started_at=T0, finished_at=T0)
    retry = _trial(
        job_id=job_id,
        agent_name="nop",
        started_at=T0 + timedelta(minutes=1),
        finished_at=T0 + timedelta(minutes=2),
    )
    other = _trial(job_id=job_id, agent_name="codex", started_at=T0, finished_at=T0)
    session = _session()
    session.execute.side_effect = [
        _ExecuteResult(rows=[first, retry, other]),
        _ExecuteResult(rows=[_reward(retry.trial_id, dimension="reward", value=0.0)]),
    ]

    rungs, finished_at = await gate_svc._read_rungs(session, job_id)
    assert rungs["nop"].reward == 0.0 and rungs["nop"].trial_id == retry.trial_id
    assert rungs["oracle"].reward is None and rungs["oracle"].exceptions is None
    assert finished_at == T0 + timedelta(minutes=2)


# --------------------------------------------------------------------------
# prepare_gate_run
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("remote_quality", "local lane"),
        ("missing_run", "no gate subject"),
        ("missing_task", "no bundle"),
        ("missing_revision", "missing draft revision"),
        ("missing_draft", "no draft"),
    ],
)
async def test_prepare_gate_run_refuses_invalid_subjects(
    case: str, match: str, tmp_path: Path
) -> None:
    """prepare_gate_run refuses remote quality checks and missing gate subjects."""
    job = _job(environment="gcpbatch" if case == "remote_quality" else "docker")
    mapping: dict[tuple[type, object], object] = {}
    if case == "remote_quality":
        mapping[(DraftQualityCheckRun, job.job_id)] = _quality_check(
            job_id=job.job_id, oracle_job_id=uuid4()
        )
    elif case == "missing_task":
        mapping[(ValidityGateRun, job.job_id)] = _gate_run(
            job_id=job.job_id, task_id=uuid4()
        )
    elif case == "missing_revision":
        mapping[(ValidityGateRun, job.job_id)] = _gate_run(
            job_id=job.job_id, draft_revision_id=uuid4()
        )
    elif case == "missing_draft":
        rev = _revision(uuid4())
        mapping[(ValidityGateRun, job.job_id)] = _gate_run(
            job_id=job.job_id, draft_revision_id=rev.revision_id
        )
        mapping[(DraftRevision, rev.revision_id)] = rev

    with pytest.raises(gate_svc.GateRunRefused, match=match):
        await gate_svc.prepare_gate_run(
            _session(mapping),
            job,
            storage=_storage(),
            bundle_root=tmp_path,
        )


async def test_prepare_gate_run_remote_task_and_local_draft(
    monkeypatch, tmp_path: Path
) -> None:
    """prepare_gate_run verifies remote manifests and local draft bundles."""
    task = _task()
    remote_job = _job(environment="gcpbatch")
    task_run = _gate_run(job_id=remote_job.job_id, task_id=task.task_id)
    session_remote = _session(
        {(ValidityGateRun, remote_job.job_id): task_run, (Task, task.task_id): task}
    )

    @asynccontextmanager
    async def _bad_view(_storage, _digest):
        """Raise CorruptBundleObject when opening the remote manifest."""
        raise CorruptBundleObject("task.toml", DIGEST)
        yield  # pragma: no cover

    monkeypatch.setattr(gate_svc, "parse_view", _bad_view)
    with pytest.raises(gate_svc.GateRunRefused, match="does not match its digest"):
        await gate_svc.prepare_gate_run(
            session_remote,
            remote_job,
            storage=_storage(),
            bundle_root=tmp_path,
        )

    @asynccontextmanager
    async def _ok_view(_storage, _digest):
        """Yield a fake opened bundle root."""
        yield SimpleNamespace(root=tmp_path)

    monkeypatch.setattr(gate_svc, "parse_view", _ok_view)
    target = await gate_svc.prepare_gate_run(
        session_remote,
        remote_job,
        storage=_storage(),
        bundle_root=tmp_path,
    )
    assert target == tmp_path / ARCHIVE_DIGEST.replace(":", "-")

    draft = _draft()
    rev = _revision(draft.draft_id)
    draft_job = _job(environment="docker")
    draft_run = _gate_run(
        job_id=draft_job.job_id,
        draft_revision_id=rev.revision_id,
        digest=rev.harbor_digest,
    )
    monkeypatch.setattr(
        gate_svc, "materialise_bundle", AsyncMock(return_value=tmp_path / "mat")
    )
    monkeypatch.setattr(gate_svc, "harbor_content_digest", lambda _r: rev.harbor_digest)
    monkeypatch.setattr(
        gate_svc, "parse_bundle", lambda _r: SimpleNamespace(org="acme", name="widget")
    )
    session_draft = _session(
        {
            (ValidityGateRun, draft_job.job_id): draft_run,
            (DraftRevision, rev.revision_id): rev,
            (TaskDraft, draft.draft_id): draft,
        }
    )
    got = await gate_svc.prepare_gate_run(
        session_draft,
        draft_job,
        storage=_storage(),
        bundle_root=tmp_path,
    )
    assert got == tmp_path / "mat"


# --------------------------------------------------------------------------
# enqueue_gate_run_idempotent, _enqueue_oracle_rung, enqueue_draft_gate_run_idempotent
# --------------------------------------------------------------------------


async def test_enqueue_gate_run_idempotent_refuses_invalid_inputs() -> None:
    """enqueue_gate_run_idempotent guards task, digest, predecessor, env, and user."""
    task = _task()
    meter = _meter(allowed=True)

    missing_session = _session()
    missing_session.execute.return_value = _ExecuteResult(single=None)
    with pytest.raises(gate_svc.GateRunRefused, match="no longer exists"):
        await gate_svc.enqueue_gate_run_idempotent(missing_session, task, meter=meter)

    with pytest.raises(gate_svc.GateRunRefused, match="no storage digest"):
        await gate_svc.enqueue_gate_run_idempotent(
            _session(), _subject(task_id=uuid4(), archive_digest=""), meter=meter
        )

    subj = _subject(task_id=task.task_id)
    with pytest.raises(gate_svc.GateRunRefused, match="oracle rung may name"):
        await gate_svc.enqueue_gate_run_idempotent(
            _session(), subj, meter=meter, predecessor_job_id=uuid4()
        )

    session_empty = _session()
    session_empty.execute.return_value = _ExecuteResult(rows=[])
    with pytest.raises(
        gate_svc.GateRunRefused, match="not a supported non-secret job selector"
    ):
        await gate_svc.enqueue_gate_run_idempotent(
            session_empty, subj, meter=meter, env={"BAD_VAR": "1"}
        )

    with pytest.raises(gate_svc.GateRunRefused, match="must name a submitter"):
        await gate_svc.enqueue_gate_run_idempotent(
            session_empty,
            subj,
            meter=meter,
            submitted_by=None,
            judge_credential_id=uuid4(),
        )

    with pytest.raises(gate_svc.GateRunRefused, match="recorded nop rung"):
        await gate_svc.enqueue_gate_run_idempotent(
            _session(),
            subj,
            meter=meter,
            rung=GateRung.ORACLE,
            predecessor_job_id=uuid4(),
        )


async def test_enqueue_gate_run_idempotent_enforces_ceiling_and_creates_job(
    monkeypatch,
) -> None:
    """enqueue_gate_run_idempotent enforces ceiling and binds only JUDGE credential."""
    task = _task()
    judge_cred = _credential()
    agent_cred = _credential()
    monkeypatch.setattr(
        gate_svc, "assert_usable_for_run", AsyncMock(return_value=judge_cred)
    )
    monkeypatch.setattr(
        gate_svc,
        "quality_check_credential_id",
        AsyncMock(return_value=uuid4()),
    )

    refused_session = _session()
    refused_session.execute.return_value = _ExecuteResult(rows=[])
    with pytest.raises(SpendRefused):
        await gate_svc.enqueue_gate_run_idempotent(
            refused_session,
            _subject(task_id=task.task_id),
            meter=_meter(allowed=False, reason="budget exhausted"),
            submitted_by="user-1",
            credential_id=agent_cred.credential_id,
        )

    ok_session = _session()
    ok_session.execute.side_effect = [
        _ExecuteResult(single=task),
        _ExecuteResult(rows=[]),
    ]
    result = await gate_svc.enqueue_gate_run_idempotent(
        ok_session,
        task,
        meter=_meter(allowed=True),
        submitted_by="user-1",
        estimated_usd=2.5,
        quality_estimated_usd=0.5,
        quality_credential_id=uuid4(),
        credential_id=agent_cred.credential_id,
        judge_credential_id=judge_cred.credential_id,
    )
    assert result.created is True
    assert result.job.kind == gate_svc.GATE_KIND
    assert result.job.status is RunStatus.PENDING
    assert [(c.role, c.credential_id) for c in result.job.credentials] == [
        (CredentialRole.JUDGE, judge_cred.credential_id)
    ]


async def test_only_a_first_rung_reads_the_prepaid_balance(monkeypatch) -> None:
    """A spent organization refuses a new gate run, not the oracle chained behind it."""
    refused = SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))
    gate = AsyncMock(side_effect=refused)
    monkeypatch.setattr(gate_svc, "require_prepaid_launch_balance", gate)
    task_id = uuid4()
    first = _session()
    first.execute.return_value = _ExecuteResult(rows=[])
    with pytest.raises(SpendRefused):
        await gate_svc.enqueue_gate_run_idempotent(
            first, _subject(task_id=task_id), meter=_meter(), submitted_by="user-1"
        )
    gate.assert_awaited_once_with(first, user_id="user-1")
    assert first.added == []

    pred_id = uuid4()
    nop = _gate_run(job_id=pred_id, task_id=task_id, rung=GateRung.NOP)
    nop_job = SimpleNamespace(job_id=pred_id, organization_id=None)
    chained = _session(
        {(ValidityGateRun, pred_id): nop, (JobSubmission, pred_id): nop_job}
    )
    chained.execute.side_effect = [_ExecuteResult(), _ExecuteResult(rows=[])]
    result = await gate_svc.enqueue_gate_run_idempotent(
        chained,
        _subject(task_id=task_id),
        meter=_meter(),
        submitted_by="user-1",
        rung=GateRung.ORACLE,
        predecessor_job_id=pred_id,
    )
    assert result.created is True
    gate.assert_awaited_once()


async def test_a_first_rung_is_filed_under_the_organization_it_read(
    monkeypatch,
) -> None:
    """A new gate run gets the organization the gate read; its oracle, not gated, gets
    the nop's, so switching organizations between rungs cannot move the bill."""
    checked, switched_to = uuid4(), uuid4()
    monkeypatch.setattr(
        gate_svc, "require_prepaid_launch_balance", AsyncMock(return_value=checked)
    )
    task_id = uuid4()
    first = _session()
    first.execute.return_value = _ExecuteResult(rows=[])
    result = await gate_svc.enqueue_gate_run_idempotent(
        first, _subject(task_id=task_id), meter=_meter(), submitted_by="user-1"
    )
    assert result.job.organization_id == checked

    pred_id = uuid4()
    nop = _gate_run(job_id=pred_id, task_id=task_id, rung=GateRung.NOP)
    nop_job = SimpleNamespace(job_id=pred_id, organization_id=checked)
    chained = _session(
        {(ValidityGateRun, pred_id): nop, (JobSubmission, pred_id): nop_job}
    )
    chained.execute.side_effect = [_ExecuteResult(), _ExecuteResult(rows=[])]
    # The submitter has switched organizations since the nop was admitted.
    monkeypatch.setattr(
        gate_svc, "require_prepaid_launch_balance", AsyncMock(return_value=switched_to)
    )
    result = await gate_svc.enqueue_gate_run_idempotent(
        chained,
        _subject(task_id=task_id),
        meter=_meter(),
        submitted_by="user-1",
        rung=GateRung.ORACLE,
        predecessor_job_id=pred_id,
    )
    assert result.job.organization_id == checked


async def test_enqueue_gate_run_idempotent_replays_active_and_predecessor() -> None:
    """Matching active jobs (or recovering oracle) and predecessor replays reuse job."""
    task_id = uuid4()
    subj = _subject(task_id=task_id)
    meter = _meter(allowed=True)

    active_job = _job(submitted_by="user-1", environment="docker", estimated_usd=1.0)
    active_run = _gate_run(
        job_id=active_job.job_id,
        task_id=task_id,
        rung=GateRung.ORACLE,
        oracle_authorized=True,
        predecessor_job_id=uuid4(),
    )
    session = _session()
    session.execute.return_value = _ExecuteResult(rows=[(active_job, active_run)])
    replayed = await gate_svc.enqueue_gate_run_idempotent(
        session,
        subj,
        meter=meter,
        submitted_by="user-1",
        estimated_usd=1.0,
        rung=GateRung.NOP,
        oracle_authorized=False,
    )
    assert replayed.created is False and replayed.job is active_job

    pred_id = uuid4()
    pred_run = _gate_run(job_id=pred_id, task_id=task_id, rung=GateRung.NOP)
    replay_job = _job(submitted_by="user-1", estimated_usd=1.0)
    replay_run = _gate_run(
        job_id=replay_job.job_id,
        task_id=task_id,
        rung=GateRung.ORACLE,
        predecessor_job_id=pred_id,
    )
    replay_session = _session({(ValidityGateRun, pred_id): pred_run})
    replay_session.execute.side_effect = [
        _ExecuteResult(single=(replay_job, replay_run)),
        _ExecuteResult(rows=[]),
    ]
    replayed_oracle = await gate_svc.enqueue_gate_run_idempotent(
        replay_session,
        subj,
        meter=meter,
        submitted_by="user-1",
        estimated_usd=1.0,
        rung=GateRung.ORACLE,
        predecessor_job_id=pred_id,
    )
    assert replayed_oracle.created is False and replayed_oracle.job is replay_job


@pytest.mark.parametrize(
    ("override", "expected_diff"),
    [
        ({"rung": GateRung.ORACLE}, "rung"),
        ({"oracle_authorized": False}, "oracle_authorized"),
        ({"submitted_by": "other"}, "submitted_by"),
        ({"environment": "gcpbatch"}, "environment"),
        ({"estimated_usd": 9.0}, "estimated_usd"),
        ({"quality_estimated_usd": 2.0}, "quality_estimated_usd"),
        ({"quality_credential_id": uuid4()}, "quality_credential_id"),
        ({"max_attempts": 1}, "max_attempts"),
        (
            {"predecessor_job_id": uuid4(), "rung": GateRung.ORACLE},
            "rung, predecessor_job_id",
        ),
        ({"judge_credential_id": uuid4()}, "credential_ids"),
        ({"env": {"REWARDKIT_JUDGE": "codex"}}, "env"),
    ],
)
async def test_enqueue_gate_run_idempotent_refuses_every_intent_mismatch(
    monkeypatch, override: dict[str, object], expected_diff: str
) -> None:
    """Every differing intent field produces GateRunRefused naming that difference."""
    task_id = uuid4()
    subj = _subject(task_id=task_id)
    active_job = _job(submitted_by="user-1", environment="docker", estimated_usd=1.0)
    active_run = _gate_run(
        job_id=active_job.job_id,
        task_id=task_id,
        rung=GateRung.NOP,
        oracle_authorized=True,
    )
    pred_id = override.get("predecessor_job_id")
    mapping: dict[tuple[type, object], object] = {}
    exec_side: list[_ExecuteResult] = []
    if isinstance(pred_id, UUID):
        mapping[(ValidityGateRun, pred_id)] = _gate_run(
            job_id=pred_id, task_id=task_id, rung=GateRung.NOP
        )
        exec_side.append(_ExecuteResult(single=None))
    exec_side.append(_ExecuteResult(rows=[(active_job, active_run)]))

    session = _session(mapping)
    session.execute.side_effect = exec_side
    monkeypatch.setattr(
        gate_svc,
        "assert_usable_for_run",
        AsyncMock(
            side_effect=lambda _s, credential_id, **_kw: _credential(
                credential_id=credential_id
            )
        ),
    )
    monkeypatch.setattr(
        gate_svc,
        "quality_check_credential_id",
        AsyncMock(side_effect=lambda _s, credential_id, **_kw: credential_id),
    )
    kwargs: dict[str, object] = {
        "meter": _meter(allowed=True),
        "submitted_by": "user-1",
        "estimated_usd": 1.0,
        **override,
    }
    with pytest.raises(
        gate_svc.GateRunRefused, match=rf"incompatible intent: {expected_diff}$"
    ):
        await gate_svc.enqueue_gate_run_idempotent(session, subj, **kwargs)  # type: ignore[arg-type]


async def test_enqueue_gate_run_idempotent_refuses_legacy_agent_cred_mismatch() -> None:
    """Legacy AGENT credential on active job conflicts with quality_credential_id."""
    task_id = uuid4()
    active_job = _job(
        submitted_by=None,
        credentials=[JobCredential(role=CredentialRole.AGENT, credential_id=uuid4())],
    )
    active_run = _gate_run(
        job_id=active_job.job_id, task_id=task_id, quality_credential_id=None
    )
    session = _session()
    session.execute.return_value = _ExecuteResult(rows=[(active_job, active_run)])
    with pytest.raises(gate_svc.GateRunRefused, match="legacy_quality_credential_id"):
        await gate_svc.enqueue_gate_run_idempotent(
            session,
            _subject(task_id=task_id),
            meter=_meter(allowed=True),
            submitted_by=None,
        )


async def test_enqueue_oracle_rung_carries_nop_submitter_env_and_judge(
    monkeypatch,
) -> None:
    """_enqueue_oracle_rung chains ORACLE behind nop with identical env and judge."""
    task_id = uuid4()
    judge_id = uuid4()
    nop_job = _job(
        submitted_by="user-1",
        environment="gcpbatch",
        estimated_usd=3.0,
        max_attempts=2,
        env=[JobEnv(name="REWARDKIT_JUDGE", value="codex")],
        credentials=[JobCredential(role=CredentialRole.JUDGE, credential_id=judge_id)],
    )
    nop_run = _gate_run(
        job_id=nop_job.job_id,
        task_id=task_id,
        rung=GateRung.NOP,
        quality_estimated_usd=0.5,
    )
    monkeypatch.setattr(
        gate_svc,
        "assert_usable_for_run",
        AsyncMock(return_value=_credential(credential_id=judge_id)),
    )
    session = _session(
        {
            (ValidityGateRun, nop_job.job_id): nop_run,
            (JobSubmission, nop_job.job_id): nop_job,
        }
    )
    session.execute.side_effect = [
        _ExecuteResult(single=None),
        _ExecuteResult(rows=[]),
    ]
    res = await gate_svc._enqueue_oracle_rung(
        session, nop_run, _subject(task_id=task_id), nop_job, meter=_meter()
    )
    assert res.created is True
    assert res.job.harbor_job_config["agents"] == [{"name": "oracle"}]
    assert res.job.credential_for(CredentialRole.JUDGE) == judge_id
    assert {row.name: row.value for row in res.job.env} == {"REWARDKIT_JUDGE": "codex"}


async def test_enqueue_draft_gate_run_idempotent_guards_replay_and_create(
    monkeypatch,
) -> None:
    """Draft gate enqueue checks currency, seal, active quality replay, and create."""
    draft = _draft()
    rev = _revision(draft.draft_id, revision_id=draft.current_revision_id)
    principal = Principal(user_id="user-1", role=Role.CONTRIBUTOR)
    meter = _meter(allowed=True)

    monkeypatch.setattr(
        "ge_api.services.authoring.get_draft", AsyncMock(return_value=draft)
    )
    monkeypatch.setattr(
        "ge_api.services.authoring.revision_sealed", AsyncMock(return_value=False)
    )

    with pytest.raises(AuthoringConflict):
        await gate_svc.enqueue_draft_gate_run_idempotent(
            _session(),
            draft.draft_id,
            expected_revision_id=uuid4(),
            principal=principal,
            meter=meter,
        )

    with pytest.raises(gate_svc.GateRunRefused, match="no valid current revision"):
        await gate_svc.enqueue_draft_gate_run_idempotent(
            _session(),
            draft.draft_id,
            expected_revision_id=rev.revision_id,
            principal=principal,
            meter=meter,
        )

    monkeypatch.setattr(
        "ge_api.services.authoring.revision_sealed", AsyncMock(return_value=True)
    )
    session_rev = _session({(DraftRevision, rev.revision_id): rev})
    with pytest.raises(gate_svc.GateRunRefused, match="sealed"):
        await gate_svc.enqueue_draft_gate_run_idempotent(
            session_rev,
            draft.draft_id,
            expected_revision_id=rev.revision_id,
            principal=principal,
            meter=meter,
        )

    monkeypatch.setattr(
        "ge_api.services.authoring.revision_sealed", AsyncMock(return_value=False)
    )
    with pytest.raises(gate_svc.GateRunRefused, match="submitter must match"):
        await gate_svc.enqueue_draft_gate_run_idempotent(
            session_rev,
            draft.draft_id,
            expected_revision_id=rev.revision_id,
            principal=principal,
            submitted_by="other-user",
            meter=meter,
        )

    qual_cred_id = uuid4()
    monkeypatch.setattr(
        gate_svc, "quality_check_credential_id", AsyncMock(return_value=qual_cred_id)
    )
    oracle_job = _job(submitted_by="user-1", estimated_usd=0.0)
    oracle_run = _gate_run(
        job_id=oracle_job.job_id,
        draft_revision_id=rev.revision_id,
        rung=GateRung.ORACLE,
        quality_estimated_usd=0.0,
        quality_credential_id=qual_cred_id,
    )
    quality_job = _job(submitted_by="user-1")
    active_quality = _quality_check(
        job_id=quality_job.job_id,
        rev_id=rev.revision_id,
        oracle_job_id=oracle_job.job_id,
    )

    session_lost = _session({(DraftRevision, rev.revision_id): rev})
    session_lost.scalar.return_value = active_quality
    with pytest.raises(gate_svc.GateRunRefused, match="lost its gate jobs"):
        await gate_svc.enqueue_draft_gate_run_idempotent(
            session_lost,
            draft.draft_id,
            expected_revision_id=rev.revision_id,
            principal=principal,
            meter=meter,
        )

    session_active = _session(
        {
            (DraftRevision, rev.revision_id): rev,
            (JobSubmission, quality_job.job_id): quality_job,
            (JobSubmission, oracle_job.job_id): oracle_job,
            (ValidityGateRun, oracle_job.job_id): oracle_run,
        }
    )
    session_active.scalar.return_value = active_quality
    replayed = await gate_svc.enqueue_draft_gate_run_idempotent(
        session_active,
        draft.draft_id,
        expected_revision_id=rev.revision_id,
        principal=principal,
        judge_credential_id=None,
        meter=meter,
    )
    assert replayed.created is False and replayed.job is quality_job

    with pytest.raises(gate_svc.GateRunRefused, match="incompatible intent"):
        await gate_svc.enqueue_draft_gate_run_idempotent(
            session_active,
            draft.draft_id,
            expected_revision_id=rev.revision_id,
            principal=principal,
            judge_credential_id=uuid4(),
            meter=meter,
        )

    session_new = _session({(DraftRevision, rev.revision_id): rev})
    session_new.scalar.return_value = None
    session_new.execute.side_effect = [
        _ExecuteResult(),
        _ExecuteResult(rows=[]),
    ]
    created = await gate_svc.enqueue_draft_gate_run_idempotent(
        session_new,
        draft.draft_id,
        expected_revision_id=rev.revision_id,
        principal=principal,
        credential_id=uuid4(),
        meter=meter,
    )
    assert created.created is True
    assert created.job.credentials == []
    added_run = next(
        item for item in session_new.added if isinstance(item, ValidityGateRun)
    )
    assert added_run.quality_credential_id == qual_cred_id
    assert added_run.draft_revision_id == rev.revision_id


# --------------------------------------------------------------------------
# record_gate_result and _record_passing_gate_history early-return guards
# --------------------------------------------------------------------------


async def test_record_gate_result_short_circuits_and_replay_guards(
    monkeypatch,
) -> None:
    """record_gate_result honors quality delegation, missing run, and replay."""
    task = _task()
    proj = ValidityGateResult(
        task_id=task.task_id,
        digest=task.digest,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        checked_at=T0,
        passed=True,
    )

    monkeypatch.setattr(
        "ge_api.services.draft_quality.record_draft_quality_result",
        AsyncMock(return_value=proj),
    )
    bad_session = AsyncMock()
    bad_session.get.side_effect = AssertionError("must not read ValidityGateRun")
    assert (
        await gate_svc.record_gate_result(
            bad_session, uuid4(), run_status=RunStatus.SUCCEEDED
        )
        is proj
    )

    monkeypatch.setattr(
        "ge_api.services.draft_quality.record_draft_quality_result",
        AsyncMock(return_value=None),
    )
    assert (
        await gate_svc.record_gate_result(
            _session(), uuid4(), run_status=RunStatus.SUCCEEDED
        )
        is None
    )

    recorded_run = _gate_run(
        task_id=task.task_id, digest=task.digest, result_recorded_at=T0
    )
    job = _job(job_id=recorded_run.job_id)
    session_recorded = _session(
        {
            (ValidityGateRun, recorded_run.job_id): recorded_run,
            (JobSubmission, recorded_run.job_id): job,
            (ValidityGateResult, task.task_id): proj,
        }
    )
    session_recorded.scalar.return_value = task
    assert (
        await gate_svc.record_gate_result(
            session_recorded, recorded_run.job_id, run_status=RunStatus.SUCCEEDED
        )
        is proj
    )

    history_run = _gate_run(
        task_id=task.task_id, digest=task.digest, result_recorded_at=None
    )
    history_job = _job(job_id=history_run.job_id)
    session_history = _session(
        {
            (ValidityGateRun, history_run.job_id): history_run,
            (JobSubmission, history_run.job_id): history_job,
            (ValidityGateResult, task.task_id): proj,
        }
    )
    session_history.scalar.side_effect = [task, uuid4()]
    got = await gate_svc.record_gate_result(
        session_history, history_run.job_id, run_status=RunStatus.SUCCEEDED
    )
    assert got is proj
    assert history_run.result_recorded_at is not None


async def test_record_passing_gate_history_guards_nonpassing_and_bad_predecessor() -> (
    None
):
    """History recording skips non-passing gates and refuses bad predecessors."""
    task_id = uuid4()
    not_passed = ValidityGateResult(
        task_id=task_id,
        digest=DIGEST,
        canary_present=True,
        schema_valid=True,
        checked_at=T0,
        passed=False,
    )
    pred_id = uuid4()
    oracle_run = _gate_run(
        task_id=task_id, rung=GateRung.ORACLE, predecessor_job_id=pred_id
    )
    assert (
        await gate_svc._record_passing_gate_history(
            _session(), not_passed, oracle_run, {}
        )
        is None
    )

    run_nop = _gate_run(task_id=task_id, rung=GateRung.NOP)
    passed = ValidityGateResult(
        task_id=task_id,
        digest=DIGEST,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        checked_at=T0,
        passed=True,
    )
    assert (
        await gate_svc._record_passing_gate_history(_session(), passed, run_nop, {})
        is None
    )

    bad_pred = _gate_run(job_id=pred_id, task_id=task_id, rung=GateRung.ORACLE)
    session_bad_pred = _session({(ValidityGateRun, pred_id): bad_pred})
    with pytest.raises(gate_svc.GateRunRefused, match="exact nop predecessor"):
        await gate_svc._record_passing_gate_history(
            session_bad_pred, passed, oracle_run, {}
        )
