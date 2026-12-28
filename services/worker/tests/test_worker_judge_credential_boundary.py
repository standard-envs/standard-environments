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
    ValidityGateRun,
)
from ge_cli_core.models.credential import CredentialKind, CredentialProvider
from ge_core.bundle import task_reference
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
    judge_cred_id: UUID | None,
    selector: str | None = "codex",
    submitted_by: str = "runner",
) -> SimpleNamespace:
    """Build a minimal claimed JobSubmission for claim_and_launch boundary checks."""
    env = [JobEnv(name="REWARDKIT_JUDGE", value=selector)] if selector else []
    bindings = (
        [JobCredential(role=CredentialRole.JUDGE, credential_id=judge_cred_id)]
        if judge_cred_id is not None
        else []
    )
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


async def test_worker_refuses_start_sh_on_unreviewed_foreign_fork_before_compose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker fails unstarted before Compose bypass or start.sh secret resolution."""
    parent_digest = "sha256:" + "b" * 64
    forked_task = Task(
        task_id=uuid4(),
        org="victim",
        name="demo-fork",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="runner",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent_digest,
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        kind=worker_service.HARBOR_RUN_KIND,
        submitted_by="runner",
        task_id=forked_task.task_id,
        environment="gcpbatch",
        attempts=1,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        workflow_run_id="wf-1",
        sandbox_graded_in_place=True,
        harbor_job_config={
            "agents": [{"name": "team-harness"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
            "start_sh": {
                "args": [],
                "env": {"KEY": {"credential": str(uuid4()), "part": "key"}},
            },
        },
        env=[],
        credentials=[],
        gateway_route=None,
        model_route=None,
        credential_for=Mock(return_value=None),
    )
    service, fail_unstarted, _ = _worker_stub(monkeypatch)
    require_compose = AsyncMock(
        side_effect=AssertionError("reached _require_job_compose")
    )
    resolve_start = AsyncMock(side_effect=AssertionError("reached resolve_start_env"))
    service._require_job_compose = require_compose  # type: ignore[method-assign]
    monkeypatch.setattr(worker_service, "resolve_start_env", resolve_start)

    attacker_parent = SimpleNamespace(
        digest=parent_digest,
        contributor_id="attacker",
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )

    async def _get(model: type, key: UUID) -> object:
        if model is Task and key == forked_task.task_id:
            return forked_task
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [attacker_parent])),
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
    assert kwargs["failure_reason"] == "environment_configuration"
    assert kwargs["failure_retryable"] is False
    assert "unreviewed task from another contributor" in kwargs["error"]
    require_compose.assert_not_awaited()
    resolve_start.assert_not_awaited()


async def test_worker_allows_start_sh_on_accepted_ancestor_and_refuses_missing_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker start_sh allows reviewed forks and fails closed on missing drafts."""
    parent_digest = "sha256:" + "b" * 64
    forked_task = Task(
        task_id=uuid4(),
        org="victim",
        name="demo-fork",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="runner",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent_digest,
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        kind=worker_service.HARBOR_RUN_KIND,
        submitted_by="runner",
        task_id=forked_task.task_id,
        environment="gcpbatch",
        attempts=1,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        workflow_run_id="wf-1",
        sandbox_graded_in_place=True,
        harbor_job_config={
            "agents": [{"name": "team-harness"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
            "start_sh": {"args": []},
        },
        env=[],
        credentials=[],
        gateway_route=None,
        model_route=None,
        credential_for=Mock(return_value=None),
    )
    service, fail_unstarted, _ = _worker_stub(monkeypatch)
    require_compose = AsyncMock(return_value=None)
    service._require_job_compose = require_compose  # type: ignore[method-assign]
    service._stopped_before_launch = AsyncMock(side_effect=[False, True, False])  # type: ignore[method-assign]
    accepted_parent = SimpleNamespace(
        digest=parent_digest,
        contributor_id="author",
        state=ReviewState.ACCEPTED.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )

    async def _get(model: type, key: UUID) -> object:
        """Return only the forked task when no draft run is bound."""
        if model is Task and key == forked_task.task_id:
            return forked_task
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [accepted_parent])),
        commit=AsyncMock(),
    )
    await service.claim_and_launch(
        session,  # type: ignore[arg-type]
        claimed_job=job,
        run_id="wf-1",
    )
    fail_unstarted.assert_not_awaited()
    require_compose.assert_awaited_once()

    draft_run = DraftRevisionRun(job_id=job.job_id, revision_id=uuid4())

    async def _get_with_missing_draft(model: type, key: UUID) -> object:
        """Return a DraftRevisionRun whose DraftRevision row is missing."""
        if model is DraftRevisionRun and key == job.job_id:
            return draft_run
        return await _get(model, key)

    draft_session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get_with_missing_draft),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [accepted_parent])),
        commit=AsyncMock(),
    )
    await service.claim_and_launch(
        draft_session,  # type: ignore[arg-type]
        claimed_job=job,
        run_id="wf-1",
    )
    fail_unstarted.assert_awaited_once()
    assert fail_unstarted.await_args.kwargs["failure_reason"] == (
        "environment_configuration"
    )


@pytest.mark.parametrize(
    ("contributor_id", "forked_from_digest", "chain_rows", "expected_error"),
    [
        # Owned plain draft -> allowed to launch.
        ("runner", None, [], None),
        # Owned draft forked from an accepted ancestor -> allowed to launch.
        (
            "runner",
            "sha256:" + "b" * 64,
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="author",
                    state=ReviewState.ACCEPTED.value,
                    visibility=TaskVisibility.PUBLIC_FORK.value,
                    parent_digest=None,
                )
            ],
            None,
        ),
        # Unowned draft refuses even if job.task_id points to an owned accepted task.
        ("other", None, [], "only the person who added"),
        # Owned draft forked from an unreviewed foreign public_fork refuses.
        (
            "runner",
            "sha256:" + "b" * 64,
            [
                SimpleNamespace(
                    digest="sha256:" + "b" * 64,
                    contributor_id="attacker",
                    state=ReviewState.DRAFT.value,
                    visibility=TaskVisibility.PUBLIC_FORK.value,
                    parent_digest=None,
                )
            ],
            "unreviewed task from another contributor",
        ),
    ],
    ids=[
        "owned-draft",
        "owned-accepted-fork-draft",
        "unowned-draft",
        "foreign-fork-draft",
    ],
)
async def test_worker_start_sh_resolves_draft_revision_lineage(
    monkeypatch: pytest.MonkeyPatch,
    contributor_id: str,
    forked_from_digest: str | None,
    chain_rows: list[SimpleNamespace],
    expected_error: str | None,
) -> None:
    """Worker start_sh allows owned drafts and refuses unowned or foreign forks."""
    revision_id = uuid4()
    draft_id = uuid4()
    owned_task = Task(
        task_id=uuid4(),
        org="runner",
        name="base-task",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="runner",
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.PRIVATE,
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        kind=worker_service.HARBOR_RUN_KIND,
        submitted_by="runner",
        task_id=owned_task.task_id if contributor_id == "other" else None,
        environment="gcpbatch",
        attempts=1,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        workflow_run_id="wf-1",
        sandbox_graded_in_place=True,
        harbor_job_config={
            "agents": [{"name": "team-harness"}],
            "tasks": [{"path": f"task:{_DIGEST}"}],
            "start_sh": {"args": []},
        },
        env=[],
        credentials=[],
        gateway_route=None,
        model_route=None,
        credential_for=Mock(return_value=None),
    )
    draft_run = DraftRevisionRun(job_id=job.job_id, revision_id=revision_id)
    revision = DraftRevision(revision_id=revision_id, draft_id=draft_id)
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=contributor_id,
        forked_from_digest=forked_from_digest,
        base_task_id=None,
    )
    service, fail_unstarted, _ = _worker_stub(monkeypatch)
    require_compose = AsyncMock(return_value=None)
    service._require_job_compose = require_compose  # type: ignore[method-assign]
    service._stopped_before_launch = AsyncMock(side_effect=[False, True])  # type: ignore[method-assign]

    async def _get(model: type, key: UUID) -> object:
        """Resolve stored draft and fallback task rows for the worker launch check."""
        if model is DraftRevisionRun and key == job.job_id:
            return draft_run
        if model is DraftRevision and key == revision_id:
            return revision
        if model is TaskDraft and key == draft_id:
            return draft
        if model is Task and key == owned_task.task_id:
            return owned_task
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=_get),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: chain_rows)),
        commit=AsyncMock(),
    )
    await service.claim_and_launch(
        session,  # type: ignore[arg-type]
        claimed_job=job,
        run_id="wf-1",
    )
    if expected_error is None:
        fail_unstarted.assert_not_awaited()
        require_compose.assert_awaited_once()
    else:
        fail_unstarted.assert_awaited_once()
        kwargs = fail_unstarted.await_args.kwargs
        assert kwargs["failure_reason"] == "environment_configuration"
        assert kwargs["failure_retryable"] is False
        assert expected_error in kwargs["error"]
        require_compose.assert_not_awaited()


@pytest.mark.parametrize(
    ("subject", "admitted"),
    [
        ("foreign-fork", False),
        ("shared-original", False),
        ("draft-in-accepted-slot", False),
        ("gate", False),
        ("owner", True),
        ("accepted", True),
        ("benchmark", True),
        ("accepted-parent", True),
        ("accepted-gate", True),
    ],
)
async def test_worker_checks_registry_lineage_before_reading_the_vault(
    monkeypatch: pytest.MonkeyPatch, subject: str, admitted: bool
) -> None:
    """An unreviewed foreign copy cannot read saved task tokens even without a judge."""
    parent = SimpleNamespace(
        digest="sha256:" + "b" * 64,
        contributor_id="other",
        state="accepted" if subject == "accepted-parent" else "draft",
        visibility="public_fork",
        parent_digest="sha256:" + "c" * 64,
    )
    task = Task(
        task_id=uuid4(),
        org="acme",
        name="demo",
        version=1,
        digest=_DIGEST,
        archive_digest=_DIGEST,
        contributor_id="runner",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent.digest,
    )
    job = _queued_job(task_id=task.task_id, judge_cred_id=None, selector=None)
    job.environment = "gcpbatch"
    job.harbor_job_config["tasks"] = [{"path": task_reference(_DIGEST)}]
    service, fail, _ = _worker_stub(monkeypatch)
    monkeypatch.setattr(service, "_require_job_compose", AsyncMock())
    monkeypatch.setattr(worker_service, "prepare_gate_run", AsyncMock())
    files = {"task.toml": b'[environment.env]\nTOKEN = "${HF_TOKEN}"\n'}
    monkeypatch.setattr(
        worker_service, "read_bundle_files", AsyncMock(return_value=files)
    )
    resolve = AsyncMock(side_effect=worker_service.TaskSecretMissing("no saved token"))
    monkeypatch.setattr(worker_service, "resolve_task_secrets", resolve)

    rows: dict[tuple[type, UUID], object] = {(Task, task.task_id): task}
    if subject in {"owner", "shared-original", "benchmark"}:
        task.forked_from_digest = None
        if subject != "owner":
            task.contributor_id = "other"
            task.visibility = (
                TaskVisibility.BENCHMARK
                if subject == "benchmark"
                else TaskVisibility.SHARED
            )
    if subject in {"accepted", "accepted-gate", "draft-in-accepted-slot"}:
        task.state = ReviewState.ACCEPTED
    if subject in {"gate", "accepted-gate"}:
        job.kind = worker_service.GATE_KIND
        job.task_id = None
        rows[ValidityGateRun, job.job_id] = ValidityGateRun(
            job_id=job.job_id, task_id=task.task_id, digest=task.digest
        )
    if subject == "draft-in-accepted-slot":
        draft_id, revision_id = uuid4(), uuid4()
        rows[DraftRevisionRun, job.job_id] = DraftRevisionRun(
            job_id=job.job_id, revision_id=revision_id
        )
        rows[DraftRevision, revision_id] = DraftRevision(
            revision_id=revision_id, draft_id=draft_id, manifest_digest=_DIGEST
        )
        rows[TaskDraft, draft_id] = TaskDraft(
            draft_id=draft_id, contributor_id="runner", forked_from_digest=parent.digest
        )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=lambda model, key: rows.get((model, key))),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [parent])),
        commit=AsyncMock(),
    )
    await service.claim_and_launch(session, claimed_job=job, run_id="wf-1")  # type: ignore[arg-type]

    fail.assert_awaited_once()
    assert fail.await_args is not None
    failure = fail.await_args.kwargs
    assert failure["failure_retryable"] is False
    if admitted:
        assert failure["failure_reason"] == "task_secret_missing"
        assert resolve.await_args is not None
        assert resolve.await_args.kwargs["names"] == {"HF_TOKEN"}
    else:
        assert failure["failure_reason"] == "credential_unusable"
        resolve.assert_not_awaited()
