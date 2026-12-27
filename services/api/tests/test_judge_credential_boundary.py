"""Judge credential boundary: refuse raw judge creds on unowned unreviewed tasks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    DraftRevision,
    JobCredential,
    JobEnv,
    JobSubmission,
    RunGroup,
    RunGroupAttemptSlot,
    Task,
    TaskDraft,
    Trial,
    UserCredential,
)
from ge_api.services import (
    credentials as credentials_svc,
)
from ge_api.services import (
    gate as gate_svc,
)
from ge_api.services import (
    harbor_checks as harbor_checks_svc,
)
from ge_api.services import (
    jobs as jobs_svc,
)
from ge_api.services import (
    owner_trust,
    run_group_retries,
)
from ge_api.services.jobs import (
    DraftRunSubject,
    JobSubmissionRefused,
    retry_agent_job,
    retry_grading_job,
    submit_task_job,
)
from ge_api.services.run_group_retries import RunGroupCredentialRefused
from ge_cli_core.models.credential import CredentialKind, CredentialProvider
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.models.credential import CredentialRole
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

_DIGEST = "sha256:" + "a" * 64


def _cred(
    *,
    user_id: str = "runner",
    provider: CredentialProvider = CredentialProvider.OPENAI,
    kind: CredentialKind = CredentialKind.OAUTH_SUBSCRIPTION,
    tailnet_id: UUID | None = None,
) -> UserCredential:
    """Build a runnable UserCredential row for boundary tests."""
    return UserCredential(
        credential_id=uuid4(),
        user_id=user_id,
        provider=provider,
        kind=kind,
        label="test-judge",
        secret_ref=f"vault:{uuid4()}",
        tailnet_id=tailnet_id,
        expires_at=datetime.now(UTC) + timedelta(days=7),
        revoked_at=None,
    )


def _task(
    *,
    contributor_id: str = "author",
    state: ReviewState = ReviewState.DRAFT,
    visibility: TaskVisibility = TaskVisibility.SHARED,
) -> Task:
    """Build an in-memory Task row with ownership, state, and visibility."""
    return Task(
        task_id=uuid4(),
        org="acme",
        name="demo-task",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id=contributor_id,
        state=state,
        visibility=visibility,
    )


def _noop_session() -> SimpleNamespace:
    """Minimal mocked AsyncSession that records added rows with no database."""
    added: list[object] = []
    return SimpleNamespace(
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [], scalar_one_or_none=lambda: None
            )
        ),
        add=added.append,
        add_all=added.extend,
        flush=AsyncMock(return_value=None),
        added=added,
    )


@pytest.mark.parametrize(
    ("contributor_id", "state", "visibility", "expected"),
    [
        ("runner", ReviewState.DRAFT, TaskVisibility.PRIVATE, True),
        ("runner", ReviewState.REJECTED, TaskVisibility.SHARED, True),
        ("author", ReviewState.ACCEPTED, TaskVisibility.SHARED, True),
        ("author", ReviewState.ACCEPTED, TaskVisibility.LISTED, True),
        ("author", ReviewState.DRAFT, TaskVisibility.BENCHMARK, True),
        ("author", ReviewState.DRAFT, TaskVisibility.PRIVATE, False),
        ("author", ReviewState.DRAFT, TaskVisibility.SHARED, False),
        ("author", ReviewState.VALIDATED, TaskVisibility.COLLABORATIVE, False),
        ("author", ReviewState.SUBMITTED, TaskVisibility.SHARED, False),
        ("author", ReviewState.IN_REVIEW, TaskVisibility.SHARED, False),
        ("author", ReviewState.CHANGES_REQUESTED, TaskVisibility.SHARED, False),
        ("author", ReviewState.REJECTED, TaskVisibility.SHARED, False),
        ("author", ReviewState.DRAFT, TaskVisibility.RFQ_SUBMITTED, False),
    ],
)
def test_raw_judge_credential_admitted_predicate(
    contributor_id: str,
    state: ReviewState,
    visibility: TaskVisibility,
    expected: bool,
) -> None:
    """Only owned, ACCEPTED, or BENCHMARK subjects admit raw judge credentials."""
    assert (
        owner_trust.raw_judge_credential_admitted(
            submitted_by="runner",
            contributor_id=contributor_id,
            state=state,
            visibility=visibility,
        )
        is expected
    )


def test_raw_judge_credential_admitted_rejects_none_submitter_match() -> None:
    """A None submitter never matches a None contributor_id as owned."""
    assert (
        owner_trust.raw_judge_credential_admitted(
            submitted_by=None,
            contributor_id=None,
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.SHARED,
        )
        is False
    )


@pytest.mark.parametrize(
    ("kind", "provider", "tailnet_id", "selector", "expected_raw"),
    [
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.OPENAI,
            None,
            "codex",
            True,
        ),
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.ANTHROPIC,
            None,
            "claude-code",
            True,
        ),
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.ANTIGRAVITY,
            None,
            "agy",
            True,
        ),
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.OPENAI,
            None,
            None,
            True,
        ),
        (CredentialKind.API_KEY, CredentialProvider.OPENAI, None, "codex", True),
        (CredentialKind.API_KEY, CredentialProvider.OPENAI, None, "openai/gpt-5", True),
        (
            CredentialKind.API_KEY,
            CredentialProvider.OPENAI,
            None,
            "openai/byok/openai/gpt-5",
            False,
        ),
        (CredentialKind.API_KEY, CredentialProvider.OPENAI, None, None, False),
        (CredentialKind.API_PROXY, CredentialProvider.OPENAI, None, "codex", True),
        (
            CredentialKind.API_PROXY,
            CredentialProvider.OPENAI,
            None,
            "openai/byok/openai/gpt-5",
            True,
        ),
        (CredentialKind.API_PROXY, CredentialProvider.OPENAI, uuid4(), "codex", False),
        (CredentialKind.API_PROXY, CredentialProvider.OPENAI, uuid4(), None, False),
    ],
)
def test_is_raw_judge_credential_classification(
    kind: CredentialKind,
    provider: CredentialProvider,
    tailnet_id: UUID | None,
    selector: str | None,
    expected_raw: bool,
) -> None:
    """OAuth, non-gateway API keys, and public proxies are raw; BYOK and private
    proxies are not."""
    cred = _cred(provider=provider, kind=kind, tailnet_id=tailnet_id)
    assert credentials_svc.is_raw_judge_credential(cred, selector) is expected_raw


@pytest.mark.parametrize(
    ("kind", "provider", "tailnet_id", "env", "byok_on"),
    [
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.OPENAI,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.ANTHROPIC,
            None,
            {"REWARDKIT_JUDGE": "claude-code"},
            True,
        ),
        (
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialProvider.ANTIGRAVITY,
            None,
            {"REWARDKIT_JUDGE": "agy"},
            True,
        ),
        (
            CredentialKind.API_KEY,
            CredentialProvider.OPENAI,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
        (
            CredentialKind.API_KEY,
            CredentialProvider.OPENROUTER,
            None,
            {"REWARDKIT_JUDGE": "openrouter/openai/gpt-5"},
            False,
        ),
        (
            CredentialKind.API_PROXY,
            CredentialProvider.OPENAI,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
    ],
)
async def test_submit_task_job_refuses_raw_judge_on_unowned_unreviewed_task(
    monkeypatch: pytest.MonkeyPatch,
    kind: CredentialKind,
    provider: CredentialProvider,
    tailnet_id: UUID | None,
    env: dict[str, str],
    byok_on: bool,
) -> None:
    """submit_task_job refuses OAuth, non-gateway API key, and public proxy judges
    on unowned unreviewed tasks."""
    judge = _cred(user_id="runner", provider=provider, kind=kind, tailnet_id=tailnet_id)
    task = _task(
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.SHARED,
    )
    session = _noop_session()
    monkeypatch.setattr(
        jobs_svc,
        "select_credentials_for_job",
        AsyncMock(return_value={CredentialRole.JUDGE: judge}),
    )
    monkeypatch.setattr(jobs_svc, "admit_launch", AsyncMock(return_value=None))

    with pytest.raises(JobSubmissionRefused, match="gateway|accepted|owned"):
        await submit_task_job(
            session,  # type: ignore[arg-type]
            task,
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            model_catalogs=(),
            agents=["nop"],
            submitted_by="runner",
            judge_credential_id=judge.credential_id,
            env=env,
            cheaperinference_byok_enabled=byok_on,
            may_spend_owner_keys=False,
        )
    assert session.added == []


@pytest.mark.parametrize(
    ("subject_kind", "kind", "tailnet_id", "env", "byok_on"),
    [
        (
            "own_task",
            CredentialKind.OAUTH_SUBSCRIPTION,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
        (
            "own_draft",
            CredentialKind.OAUTH_SUBSCRIPTION,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
        (
            "benchmark",
            CredentialKind.OAUTH_SUBSCRIPTION,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
        (
            "accepted",
            CredentialKind.OAUTH_SUBSCRIPTION,
            None,
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
        (
            "unowned_unreviewed",
            CredentialKind.API_KEY,
            None,
            {"REWARDKIT_JUDGE": "openai/byok/openai/gpt-5"},
            True,
        ),
        ("unowned_unreviewed", CredentialKind.API_KEY, None, {}, True),
        (
            "unowned_unreviewed",
            CredentialKind.API_PROXY,
            uuid4(),
            {"REWARDKIT_JUDGE": "codex"},
            True,
        ),
    ],
)
async def test_submit_task_job_allows_admitted_or_proxied_judges(
    monkeypatch: pytest.MonkeyPatch,
    subject_kind: str,
    kind: CredentialKind,
    tailnet_id: UUID | None,
    env: dict[str, str],
    byok_on: bool,
) -> None:
    """submit_task_job allows raw judges on owned/draft/BENCHMARK/ACCEPTED, and
    BYOK/private proxy anywhere."""
    judge = _cred(
        user_id="runner",
        provider=CredentialProvider.OPENAI,
        kind=kind,
        tailnet_id=tailnet_id,
    )
    if subject_kind == "own_task":
        subject: Task | DraftRunSubject = _task(
            contributor_id="runner",
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
        )
    elif subject_kind == "own_draft":
        subject = DraftRunSubject(
            task_id=None,
            draft_id=uuid4(),
            draft_revision_id=uuid4(),
            archive_digest=_DIGEST,
            digest=_DIGEST,
            org="acme",
            contributor_id="runner",
        )
    elif subject_kind == "benchmark":
        subject = _task(
            contributor_id="author",
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.BENCHMARK,
        )
    elif subject_kind == "accepted":
        subject = _task(
            contributor_id="author",
            state=ReviewState.ACCEPTED,
            visibility=TaskVisibility.SHARED,
        )
    else:
        subject = _task(
            contributor_id="author",
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.SHARED,
        )
    session = _noop_session()
    monkeypatch.setattr(
        jobs_svc,
        "select_credentials_for_job",
        AsyncMock(return_value={CredentialRole.JUDGE: judge}),
    )
    monkeypatch.setattr(jobs_svc, "admit_launch", AsyncMock(return_value=None))
    monkeypatch.setattr(jobs_svc, "_lock_current_draft_revision", AsyncMock())
    monkeypatch.setattr(jobs_svc, "_active_subject_job", AsyncMock(return_value=None))

    job = await submit_task_job(
        session,  # type: ignore[arg-type]
        subject,
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
        model_catalogs=(),
        agents=["nop"],
        submitted_by="runner",
        judge_credential_id=judge.credential_id,
        env=env,
        cheaperinference_byok_enabled=byok_on,
        may_spend_owner_keys=False,
    )
    assert job.credential_for(CredentialRole.JUDGE) == judge.credential_id


async def test_submit_task_job_refuses_unowned_draft_even_on_benchmark_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DraftRunSubject with contributor_id != submitted_by refuses raw judges even
    if task_id is set."""
    judge = _cred(user_id="runner", kind=CredentialKind.OAUTH_SUBSCRIPTION)
    subject = DraftRunSubject(
        task_id=uuid4(),
        draft_id=uuid4(),
        draft_revision_id=uuid4(),
        archive_digest=_DIGEST,
        digest=_DIGEST,
        org="acme",
        contributor_id="author",
    )
    session = _noop_session()
    monkeypatch.setattr(
        jobs_svc,
        "select_credentials_for_job",
        AsyncMock(return_value={CredentialRole.JUDGE: judge}),
    )

    with pytest.raises(JobSubmissionRefused, match="gateway|accepted|owned"):
        await submit_task_job(
            session,  # type: ignore[arg-type]
            subject,
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            model_catalogs=(),
            agents=["nop"],
            submitted_by="runner",
            judge_credential_id=judge.credential_id,
            env={"REWARDKIT_JUDGE": "codex"},
            may_spend_owner_keys=False,
        )


async def test_retry_agent_job_refuses_raw_judge_on_unowned_unreviewed_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-job retry refuses a raw judge credential on an unowned unreviewed task,
    even for an admin."""
    judge = _cred(user_id="admin-1", kind=CredentialKind.OAUTH_SUBSCRIPTION)
    task = _task(
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    source = JobSubmission(
        job_id=uuid4(),
        kind=jobs_svc.HARBOR_RUN_KIND,
        submitted_by="admin-1",
        task_id=task.task_id,
        status=RunStatus.FAILED,
        failure_stage="agent",
        failure_retryable=True,
        environment="docker",
        harbor_job_config={
            "agents": [{"name": "nop"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
        },
        env=[JobEnv(name="REWARDKIT_JUDGE", value="codex")],
        credentials=[
            JobCredential(role=CredentialRole.JUDGE, credential_id=judge.credential_id)
        ],
    )
    scalar_results = iter([False, source, None, task])
    session = _noop_session()
    session.get = AsyncMock(return_value=None)
    session.scalar = AsyncMock(side_effect=lambda *_a, **_kw: next(scalar_results))
    monkeypatch.setattr(
        jobs_svc,
        "select_credentials_for_job",
        AsyncMock(return_value={CredentialRole.JUDGE: judge}),
    )
    admin = Principal(user_id="admin-1", role=Role.ADMIN)

    with pytest.raises(JobSubmissionRefused, match="gateway|accepted|owned"):
        await retry_agent_job(
            session,  # type: ignore[arg-type]
            source.job_id,
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            principal=admin,
            may_spend_owner_keys=False,
        )


async def test_retry_grading_job_refuses_raw_judge_on_unowned_unreviewed_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regrade and additional-grading refuse raw judge credentials on unowned
    unreviewed tasks."""
    judge = _cred(user_id="admin-1", kind=CredentialKind.OAUTH_SUBSCRIPTION)
    task = _task(
        contributor_id="author",
        state=ReviewState.VALIDATED,
        visibility=TaskVisibility.SHARED,
    )
    source_job = JobSubmission(
        job_id=uuid4(),
        kind=jobs_svc.HARBOR_RUN_KIND,
        submitted_by="author",
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={
            "agents": [{"name": "nop"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
        },
        env=[],
        credentials=[],
        sandbox_images=[],
        sandbox_gpus=[],
    )
    trial = Trial(
        trial_id=uuid4(),
        job_id=source_job.job_id,
        task_id=task.task_id,
        agent_name="nop",
        harbor_payload={"agent_result": {"ok": True}},
    )
    session = _noop_session()
    session.get = AsyncMock(
        side_effect=lambda model, key, **_kw: (
            trial if model is Trial else source_job if model is JobSubmission else None
        )
    )
    session.scalars = AsyncMock(return_value=[source_job])
    session.scalar = AsyncMock(side_effect=[trial, None])
    monkeypatch.setattr(
        jobs_svc,
        "resolve_regrade_roots",
        AsyncMock(
            return_value={
                trial.trial_id: SimpleNamespace(
                    trial=trial, cyclic=False, source_failure=None, trial_count=1
                )
            }
        ),
    )
    monkeypatch.setattr(jobs_svc, "may_grade", AsyncMock(return_value=True))
    monkeypatch.setattr(
        jobs_svc, "campaign_regrade_refusal", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(jobs_svc, "agent_outputs_recorded", lambda _p: True)
    monkeypatch.setattr(jobs_svc, "source_agent_refusal", lambda *_a: None)
    monkeypatch.setattr(jobs_svc, "source_agent_requests", lambda *_a: 1)
    monkeypatch.setattr(
        jobs_svc,
        "regrade_task_choices",
        AsyncMock(return_value=[SimpleNamespace(task=task, refusal=None)]),
    )
    monkeypatch.setattr(
        jobs_svc,
        "latest_regrade_choice",
        AsyncMock(return_value=SimpleNamespace(task=task, refusal=None)),
    )
    monkeypatch.setattr(jobs_svc, "grading_evidence_refusal", lambda *_a: None)
    monkeypatch.setattr(
        jobs_svc, "replacement_images", AsyncMock(return_value=([], {}))
    )
    monkeypatch.setattr(
        jobs_svc, "_local_regrade_evidence_digest", AsyncMock(return_value=_DIGEST)
    )
    monkeypatch.setattr(
        jobs_svc,
        "select_credentials_for_job",
        AsyncMock(return_value={CredentialRole.JUDGE: judge}),
    )
    admin = Principal(user_id="admin-1", role=Role.ADMIN)

    with pytest.raises(JobSubmissionRefused, match="gateway|accepted|owned"):
        await retry_grading_job(
            session,  # type: ignore[arg-type]
            trial.trial_id,
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            principal=admin,
            storage=MagicMock(),
            judge_credential_id=judge.credential_id,
            env={"REWARDKIT_JUDGE": "codex"},
            may_spend_owner_keys=False,
        )


async def test_enqueue_gate_run_refuses_raw_judge_on_unowned_unreviewed_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validity gate refuses raw judge credentials when the submitter does not own
    an unreviewed task."""
    judge = _cred(user_id="admin-1", kind=CredentialKind.OAUTH_SUBSCRIPTION)
    task = _task(
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    session = _noop_session()
    session.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(scalar_one_or_none=lambda: task),
            SimpleNamespace(all=lambda: []),
        ]
    )
    monkeypatch.setattr(
        gate_svc, "assert_usable_for_run", AsyncMock(return_value=judge)
    )

    with pytest.raises(gate_svc.GateRunRefused, match="gateway|accepted|owned"):
        await gate_svc.enqueue_gate_run_idempotent(
            session,  # type: ignore[arg-type]
            task,
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            submitted_by="admin-1",
            judge_credential_id=judge.credential_id,
            env={"REWARDKIT_JUDGE": "codex"},
        )
    assert session.added == []


async def test_harbor_checks_skips_raw_auto_pick_but_refuses_explicit_raw_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1-A: Harbor checks skips auto-picking raw judge on unowned unreviewed tasks
    and refuses explicit raw judge overrides."""
    raw_cred = _cred(
        user_id="admin-1",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
    )
    subject = gate_svc._GateSubject(
        task_id=uuid4(),
        draft_revision_id=None,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        org="acme",
        name="demo",
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    for name, value in {
        "_latest": AsyncMock(return_value=None),
        "_ladder_active": AsyncMock(return_value=False),
        "checker_of": lambda _pick: ("claude-code", "sonnet", raw_cred.credential_id),
        "read_credential": AsyncMock(return_value=raw_cred),
        "picked_model": lambda *_: SimpleNamespace(cli_model="sonnet", name="sonnet"),
        "picks_through_gateway": lambda *_: False,
        "select_credentials_for_job": AsyncMock(
            return_value={CredentialRole.AGENT: raw_cred}
        ),
        "assert_usable_for_run": AsyncMock(return_value=raw_cred),
        "_checker_kwargs": AsyncMock(return_value={}),
        "enforce_ceiling": AsyncMock(),
        "admit_launch": AsyncMock(return_value=None),
    }.items():
        monkeypatch.setattr(harbor_checks_svc, name, value)

    # Auto-pick: judged=True with no explicit judge skips raw judge and still queues.
    session_auto = _noop_session()
    res = await harbor_checks_svc.enqueue_harbor_checks(
        session_auto,  # type: ignore[arg-type]
        subject,
        submitted_by="admin-1",
        pressed_by="admin-1",
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
        environment="docker",
        admit=AsyncMock(return_value=({}, {})),
        pick=SimpleNamespace(picked_model=None, agent_options={}),  # type: ignore[arg-type]
        estimated_usd=1.0,
        judged=True,
    )
    assert res.created is True
    assert res.job.credential_for(CredentialRole.JUDGE) is None
    assert all(row.name != "REWARDKIT_JUDGE" for row in res.job.env)

    # Explicit judge_credential_id case: refused with HarborChecksRefused.
    session_explicit = _noop_session()
    with pytest.raises(
        harbor_checks_svc.HarborChecksRefused, match="gateway|accepted|owned"
    ):
        await harbor_checks_svc.enqueue_harbor_checks(
            session_explicit,  # type: ignore[arg-type]
            subject,
            submitted_by="admin-1",
            pressed_by="admin-1",
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            environment="docker",
            admit=AsyncMock(return_value=({}, {})),
            pick=SimpleNamespace(picked_model=None, agent_options={}),  # type: ignore[arg-type]
            estimated_usd=1.0,
            judged=True,
            judge_credential_id=raw_cred.credential_id,
            env={"REWARDKIT_JUDGE": "claude-code"},
        )
    assert session_explicit.added == []


async def test_run_group_retry_refuses_raw_judge_when_task_unowned_unreviewed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run-group slot retry refuses raw judge credentials when the task is unowned
    and unreviewed."""
    from decimal import Decimal

    now = datetime.now(UTC)
    judge = _cred(user_id="runner", kind=CredentialKind.OAUTH_SUBSCRIPTION)
    task = _task(
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.SHARED,
    )
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=uuid4(),
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    source = JobSubmission(
        job_id=uuid4(),
        kind=jobs_svc.HARBOR_RUN_KIND,
        submitted_by="runner",
        task_id=task.task_id,
        status=RunStatus.FAILED,
        environment="docker",
        harbor_job_config={
            "agents": [{"name": "nop"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
        },
        env=[JobEnv(name="REWARDKIT_JUDGE", value="codex")],
        credentials=[
            JobCredential(role=CredentialRole.JUDGE, credential_id=judge.credential_id)
        ],
        sandbox_images=[],
        sandbox_gpus=[],
    )
    group = RunGroup(
        group_id=slot.group_id,
        submitted_by="runner",
        campaign_id=None,
        retry_max_retries=1,
        retry_spend_ceiling_usd=Decimal("1"),
        cancel_requested_at=None,
    )
    current = SimpleNamespace(job_id=source.job_id, attempt_number=0)
    session = _noop_session()

    async def _get(model: type, key: UUID) -> object:
        if model is RunGroupAttemptSlot and key == slot.slot_id:
            return slot
        if model is UserCredential and key == judge.credential_id:
            return judge
        if model is Task and key == task.task_id:
            return task
        return None

    session.get = AsyncMock(side_effect=_get)
    session.scalar = AsyncMock(side_effect=[current, None, source, None, True])
    decision = SimpleNamespace(
        reason=run_group_retries.RetryScheduleReason.SCHEDULED, next_attempt_at=now
    )
    monkeypatch.setattr(
        run_group_retries, "_locked_run_group", AsyncMock(return_value=group)
    )
    monkeypatch.setattr(run_group_retries, "can_read_run_group", lambda *_: True)
    monkeypatch.setattr(
        run_group_retries, "_replaceable_execution", lambda *a, **kw: True
    )
    monkeypatch.setattr(run_group_retries, "retired_lane_refusal", lambda *_: None)
    monkeypatch.setattr(
        run_group_retries, "_retained_retry_classification", lambda *_: object()
    )
    monkeypatch.setattr(run_group_retries, "_is_grading_replacement", lambda *_: False)
    monkeypatch.setattr(run_group_retries, "_is_grader_regrade", lambda *_: False)
    monkeypatch.setattr(
        run_group_retries, "_retained_group_spend", AsyncMock(return_value=Decimal("0"))
    )
    monkeypatch.setattr(
        run_group_retries, "_estimated_slot_spend", lambda *_: Decimal("0")
    )
    monkeypatch.setattr(
        run_group_retries, "decide_retry_schedule", lambda *a, **kw: decision
    )
    monkeypatch.setattr(
        run_group_retries, "_retry_request_digest", lambda **kw: "digest"
    )
    monkeypatch.setattr(run_group_retries, "_runnable_retry_task", lambda *_: True)
    monkeypatch.setattr(
        run_group_retries,
        "reresolve_for_retry",
        AsyncMock(return_value=[(CredentialRole.JUDGE, judge.credential_id)]),
    )
    monkeypatch.setattr(
        run_group_retries, "replacement_images", AsyncMock(return_value=([], {}))
    )
    monkeypatch.setattr(
        run_group_retries, "retry_organization", AsyncMock(return_value=None)
    )

    with pytest.raises(RunGroupCredentialRefused, match="gateway|accepted|owned"):
        await run_group_retries._create_run_group_attempt_replacement(
            session,  # type: ignore[arg-type]
            slot.slot_id,
            Principal(user_id="runner", role=Role.CONTRIBUTOR),
            idempotency_key="retry-key",
            policy=run_group_retries.AttemptRetryPolicy(
                max_retries=1, spend_ceiling_usd=Decimal("1")
            ),
            now=now,
            operator_request_id=None,
            acquire_idempotency_lock=False,
        )


async def test_raw_judge_credential_admitted_for_job_checks_draft_before_task() -> None:
    """DraftRevisionRun takes precedence over a BENCHMARK/ACCEPTED base task_id."""
    job_id = uuid4()
    revision_id = uuid4()
    draft_id = uuid4()
    task_id = uuid4()
    benchmark_task = _task(
        contributor_id="author",
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.BENCHMARK,
    )
    benchmark_task.task_id = task_id
    draft_run = SimpleNamespace(job_id=job_id, revision_id=revision_id)
    revision = DraftRevision(revision_id=revision_id, draft_id=draft_id)
    other_draft = TaskDraft(draft_id=draft_id, contributor_id="author")
    own_draft = TaskDraft(draft_id=draft_id, contributor_id="runner")

    def _make_session(draft: TaskDraft) -> SimpleNamespace:
        async def _get(model: type, key: UUID) -> object:
            if model is Task and key == task_id:
                return benchmark_task
            if model is DraftRevision and key == revision_id:
                return revision
            if model is TaskDraft and key == draft_id:
                return draft
            if model.__name__ == "DraftRevisionRun" and key == job_id:
                return draft_run
            return None

        return SimpleNamespace(get=AsyncMock(side_effect=_get))

    assert (
        await owner_trust.raw_judge_credential_admitted_for_job(
            _make_session(other_draft),  # type: ignore[arg-type]
            submitted_by="runner",
            kind=jobs_svc.HARBOR_RUN_KIND,
            job_id=job_id,
            task_id=task_id,
        )
        is False
    )
    assert (
        await owner_trust.raw_judge_credential_admitted_for_job(
            _make_session(own_draft),  # type: ignore[arg-type]
            submitted_by="runner",
            kind=jobs_svc.HARBOR_RUN_KIND,
            job_id=job_id,
            task_id=task_id,
        )
        is True
    )


@pytest.mark.parametrize(
    ("chain_rows", "expected"),
    [
        # 1-hop fork of an attacker's unreviewed public_fork -> refused.
        (
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="attacker",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PUBLIC_FORK.value,
                    parent_digest="sha256:" + "c" * 64,
                )
            ],
            False,
        ),
        # 2-hop fork (victim -> victim -> attacker public_fork) -> refused.
        (
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="runner",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PRIVATE.value,
                    parent_digest="sha256:" + "c" * 64,
                ),
                SimpleNamespace(
                    digest="sha256:" + "c" * 64,
                    contributor_id="attacker",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PUBLIC_FORK.value,
                    parent_digest=None,
                ),
            ],
            False,
        ),
        # Missing parent row (e.g. deleted) -> fail closed.
        ([], False),
        # Cycle among unreviewed owned rows with no trusted root -> fail closed.
        (
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="runner",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PRIVATE.value,
                    parent_digest="sha256:" + "b" * 64,
                )
            ],
            False,
        ),
        # Fork of a curated BENCHMARK (or ACCEPTED) ancestor -> admitted.
        (
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="author",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.BENCHMARK.value,
                    parent_digest=None,
                )
            ],
            True,
        ),
        (
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="runner",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PRIVATE.value,
                    parent_digest="sha256:" + "c" * 64,
                ),
                SimpleNamespace(
                    digest="sha256:" + "c" * 64,
                    contributor_id="author",
                    state=ReviewState.ACCEPTED.value,
                    visibility=TaskVisibility.PUBLIC_FORK.value,
                    parent_digest=None,
                ),
            ],
            True,
        ),
        # Fork of the submitter's own un-forked task -> admitted.
        (
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="runner",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PRIVATE.value,
                    parent_digest=None,
                )
            ],
            True,
        ),
    ],
)
async def test_raw_judge_credential_refuses_unreviewed_foreign_fork_lineage(
    chain_rows: list[SimpleNamespace], expected: bool
) -> None:
    """Forking an unreviewed foreign task cannot launder raw judge admission."""
    forked_task = _task(
        contributor_id="runner",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    forked_task.forked_from_digest = "sha256:" + "b" * 64
    session = SimpleNamespace(
        get=AsyncMock(return_value=forked_task),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: chain_rows)),
    )

    assert (
        await owner_trust.raw_judge_credential_admitted_for_job(
            session,  # type: ignore[arg-type]
            submitted_by="runner",
            kind=jobs_svc.HARBOR_RUN_KIND,
            task_id=forked_task.task_id,
        )
        is expected
    )


async def test_raw_judge_credential_refuses_fork_draft_from_public_fork() -> None:
    """A fork draft of an unreviewed foreign public_fork refuses raw judges."""
    job_id = uuid4()
    revision_id = uuid4()
    draft_id = uuid4()
    parent_digest = "sha256:" + "b" * 64
    draft_run = SimpleNamespace(job_id=job_id, revision_id=revision_id)
    revision = DraftRevision(revision_id=revision_id, draft_id=draft_id)
    fork_draft = TaskDraft(
        draft_id=draft_id,
        contributor_id="runner",
        forked_from_digest=parent_digest,
    )

    async def _get(model: type, key: UUID) -> object:
        if model is DraftRevision and key == revision_id:
            return revision
        if model is TaskDraft and key == draft_id:
            return fork_draft
        if model.__name__ == "DraftRevisionRun" and key == job_id:
            return draft_run
        return None

    attacker_row = SimpleNamespace(
        digest=parent_digest,
        contributor_id="attacker",
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    session = SimpleNamespace(
        get=AsyncMock(side_effect=_get),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [attacker_row])),
    )

    assert (
        await owner_trust.raw_judge_credential_admitted_for_job(
            session,  # type: ignore[arg-type]
            submitted_by="runner",
            kind=jobs_svc.HARBOR_RUN_KIND,
            job_id=job_id,
        )
        is False
    )


async def test_contributor_authored_lineage_checks_both_base_task_and_fork_digest() -> (
    None
):
    """When both base_task_id and forked_from_digest are present, both are checked."""
    base_task_id = uuid4()
    foreign_digest = "sha256:" + "d" * 64
    accepted_base = _task(
        contributor_id="runner",
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.PRIVATE,
    )
    accepted_base.task_id = base_task_id
    attacker_row = SimpleNamespace(
        digest=foreign_digest,
        contributor_id="attacker",
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=accepted_base),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [attacker_row])),
    )
    assert (
        await owner_trust.contributor_authored_lineage(
            session,  # type: ignore[arg-type]
            user_id="runner",
            contributor_id="runner",
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
            base_task_id=base_task_id,
            forked_from_digest=foreign_digest,
        )
        is False
    )
