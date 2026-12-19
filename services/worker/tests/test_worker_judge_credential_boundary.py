"""Worker launch defense-in-depth for raw judge creds on unowned unreviewed tasks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

import ge_worker.service as worker_service
from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobCredential,
    JobEnv,
    Task,
    TaskDraft,
    UserCredential,
)
from ge_cli_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.credential import CredentialRole
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_worker import store
from ge_worker.service import JobService

_DIGEST = "sha256:" + "a" * 64


def _cred(
    *,
    kind: CredentialKind = CredentialKind.OAUTH_SUBSCRIPTION,
    provider: CredentialProvider = CredentialProvider.OPENAI,
    tailnet_id: UUID | None = None,
) -> UserCredential:
    """Build a runnable UserCredential row for worker launch tests."""
    return UserCredential(
        credential_id=uuid4(),
        user_id="runner",
        provider=provider,
        kind=kind,
        label="judge-key",
        secret_ref=f"vault:{uuid4()}",
        tailnet_id=tailnet_id,
        expires_at=datetime.now(UTC) + timedelta(days=7),
        revoked_at=None,
    )


def _queued_job(
    *,
    task_id: UUID,
    judge_cred_id: UUID,
    selector: str | None = "codex",
    submitted_by: str = "runner",
) -> SimpleNamespace:
    """Build a minimal claimed JobSubmission for claim_and_launch boundary checks."""
    env = [JobEnv(name="REWARDKIT_JUDGE", value=selector)] if selector else []
    bindings = [JobCredential(role=CredentialRole.JUDGE, credential_id=judge_cred_id)]
    return SimpleNamespace(
        job_id=uuid4(),
        kind=worker_service.HARBOR_RUN_KIND,
        submitted_by=submitted_by,
        task_id=task_id,
        environment="docker",
        attempts=1,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        workflow_run_id="wf-1",
        harbor_job_config={
            "agents": [{"name": "nop"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
        },
        env=env,
        credentials=bindings,
        gateway_route=None,
        model_route=None,
        credential_for=Mock(
            side_effect=lambda role: (
                judge_cred_id if role is CredentialRole.JUDGE else None
            )
        ),
    )


def _worker_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[JobService, AsyncMock, AsyncMock]:
    """Build a JobService stub and mocks for fail_unstarted_launch and
    resolve_job_credentials."""
    service: JobService = object.__new__(JobService)
    service._services = SimpleNamespace(
        storage=None,
        secrets=SimpleNamespace(),
        gateway_route_lifecycle=None,
        settings=SimpleNamespace(bundle_root=None),
    )
    service._settings = SimpleNamespace(gateway_release_escalation_attempts=3)
    service._stopped_before_launch = AsyncMock(return_value=False)  # type: ignore[method-assign]
    service._owner_suspended = AsyncMock(return_value=False)  # type: ignore[method-assign]
    service._prepare_pledge_quote = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._capture_log_redaction_context = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._bound_bundle_cache = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._release_queued_proxy = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._discard_grading_retry_wrapper = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._refresh_bound_sign_ins = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._nack = AsyncMock(return_value=None)  # type: ignore[method-assign]
    fail_unstarted = AsyncMock(return_value=None)
    resolve_creds = AsyncMock(
        side_effect=store.StaleRun("reached resolve_job_credentials")
    )
    monkeypatch.setattr(store, "fail_unstarted_launch", fail_unstarted)
    monkeypatch.setattr(worker_service, "resolve_job_credentials", resolve_creds)
    monkeypatch.setattr(
        worker_service, "_bind_queued_proxy", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(worker_service, "prepare_task_job", AsyncMock())
    monkeypatch.setattr(worker_service, "prepare_grading_retry", AsyncMock())
    return service, fail_unstarted, resolve_creds


@pytest.mark.parametrize(
    ("kind", "tailnet_id", "selector"),
    [
        (CredentialKind.OAUTH_SUBSCRIPTION, None, "codex"),
        (CredentialKind.API_KEY, None, "codex"),
        (CredentialKind.API_PROXY, None, "codex"),
    ],
)
async def test_worker_refuses_queued_raw_judge_when_task_unowned_unreviewed(
    monkeypatch: pytest.MonkeyPatch,
    kind: CredentialKind,
    tailnet_id: UUID | None,
    selector: str,
) -> None:
    """Worker fails unstarted with credential_unusable before resolving raw judge
    credentials."""
    judge = _cred(kind=kind, tailnet_id=tailnet_id)
    task = Task(
        task_id=uuid4(),
        org="acme",
        name="demo",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.SHARED,
    )
    job = _queued_job(
        task_id=task.task_id, judge_cred_id=judge.credential_id, selector=selector
    )
    service, fail_unstarted, resolve_creds = _worker_stub(monkeypatch)

    async def _get(model: type, key: UUID) -> object:
        if model is UserCredential and key == judge.credential_id:
            return judge
        if model is Task and key == task.task_id:
            return task
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get),
        commit=AsyncMock(),
    )

    result = await service.claim_and_launch(
        session,  # type: ignore[arg-type]
        claimed_job=job,
        run_id="wf-1",
    )

    assert result is job
    fail_unstarted.assert_awaited_once()
    kwargs = fail_unstarted.await_args.kwargs
    assert kwargs["failure_reason"] == "credential_unusable"
    assert kwargs["failure_retryable"] is False
    resolve_creds.assert_not_awaited()


async def test_worker_refuses_draft_run_even_when_base_task_is_benchmark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DraftRevisionRun overrides base task_id so an unowned draft cannot inherit
    BENCHMARK trust."""
    judge = _cred(kind=CredentialKind.OAUTH_SUBSCRIPTION)
    task = Task(
        task_id=uuid4(),
        org="acme",
        name="demo",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="author",
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.BENCHMARK,
    )
    job = _queued_job(
        task_id=task.task_id, judge_cred_id=judge.credential_id, selector="codex"
    )
    revision_id = uuid4()
    draft_id = uuid4()
    draft_run = DraftRevisionRun(job_id=job.job_id, revision_id=revision_id)
    revision = DraftRevision(revision_id=revision_id, draft_id=draft_id)
    draft = TaskDraft(draft_id=draft_id, contributor_id="author")
    service, fail_unstarted, resolve_creds = _worker_stub(monkeypatch)

    async def _get(model: type, key: UUID) -> object:
        if model is UserCredential and key == judge.credential_id:
            return judge
        if model is DraftRevisionRun and key == job.job_id:
            return draft_run
        if model is DraftRevision and key == revision_id:
            return revision
        if model is TaskDraft and key == draft_id:
            return draft
        if model is Task and key == task.task_id:
            return task
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get),
        commit=AsyncMock(),
    )

    await service.claim_and_launch(
        session,  # type: ignore[arg-type]
        claimed_job=job,
        run_id="wf-1",
    )

    fail_unstarted.assert_awaited_once()
    assert fail_unstarted.await_args.kwargs["failure_reason"] == "credential_unusable"
    resolve_creds.assert_not_awaited()


async def test_worker_allows_private_api_proxy_on_unowned_unreviewed_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private Tailscale API_PROXY passes the worker boundary and reaches
    resolve_job_credentials."""
    judge = _cred(kind=CredentialKind.API_PROXY, tailnet_id=uuid4())
    task = Task(
        task_id=uuid4(),
        org="acme",
        name="demo",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="author",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.SHARED,
    )
    job = _queued_job(
        task_id=task.task_id, judge_cred_id=judge.credential_id, selector="codex"
    )
    service, fail_unstarted, resolve_creds = _worker_stub(monkeypatch)

    async def _get(model: type, key: UUID) -> object:
        if model is UserCredential and key == judge.credential_id:
            return judge
        if model is Task and key == task.task_id:
            return task
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get),
        commit=AsyncMock(),
    )

    with pytest.raises(store.StaleRun, match="reached resolve_job_credentials"):
        await service.claim_and_launch(
            session,  # type: ignore[arg-type]
            claimed_job=job,
            run_id="wf-1",
        )

    fail_unstarted.assert_not_awaited()
    resolve_creds.assert_awaited_once()
