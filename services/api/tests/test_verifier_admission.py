"""Launch admission uses exact version approval across the sandbox lanes."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.schemas import SandboxSelection
from ge_api.services import sandbox
from ge_api.services.jobs import JobSubmissionRefused
from ge_core.config import RunnerEnvironment, RunnerSettings, Settings
from ge_core.harbor.compose_networks import VerifierApprovalRequired
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize(
    ("provider", "group", "configured"),
    [
        ("docker", False, "docker"),
        ("docker", True, "docker"),
        ("gcpbatch", False, "docker"),
        ("gcpbatch", True, "docker"),
        (None, False, "docker"),
        (None, False, "gke"),
        (None, False, "gcpbatch"),
    ],
)
@pytest.mark.parametrize(
    "refusal",
    [
        VerifierApprovalRequired("requires reviewer approval or owner trust"),
        ValueError("invalid Compose structure"),
    ],
)
async def test_compose_refusal_precedes_image_resolution(
    monkeypatch, tmp_path, provider, group, configured, refusal
):
    """Every launch selection checks approval even when source builds are trusted."""
    task_id = uuid4()
    (tmp_path / "task.toml").write_text("")
    task = SimpleNamespace(
        task_id=task_id,
        archive_digest="archive",
        state=ReviewState.DRAFT,
        org="fixture",
    )

    @asynccontextmanager
    async def view(_storage, _digest):
        """Open a bounded view without storage."""
        yield tmp_path

    def validate(_root, **_kwargs):
        """Represent a refusal from the Compose policy without a runnable bundle."""
        raise refusal

    monkeypatch.setattr(sandbox, "admission_view", view)
    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    inspect_sources = Mock(return_value=None)
    monkeypatch.setattr(sandbox, "_admission_sources", inspect_sources)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        sandbox, "_require_generated_validation", AsyncMock(return_value={task_id})
    )
    kwargs = {
        "settings": Settings(runner={"environment": configured}),
        "storage": object(),
        "session": AsyncMock(**{"scalar.return_value": None}),
    }
    selection = SandboxSelection(provider=provider) if provider else None

    with pytest.raises(JobSubmissionRefused, match=str(refusal)):
        if group:
            await sandbox.resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
        else:
            await sandbox.resolve_sandbox(selection, task=task, **kwargs)
    inspect_sources.assert_not_called()


async def test_batch_group_serializes_privileged_approval_on_the_shared_session(
    monkeypatch, tmp_path
):
    """Both group members request approval before either lookup can finish."""
    tasks = [
        SimpleNamespace(
            task_id=uuid4(),
            archive_digest="sha256:" + character * 64,
            state=ReviewState.ACCEPTED,
            org="fixture",
        )
        for character in ("a", "b")
    ]
    both_entered = asyncio.Event()
    entrants = 0
    active_queries = 0
    peak_queries = 0
    approved = []

    @asynccontextmanager
    async def view(_storage, _digest):
        """Open a bounded archive view within the test directory."""
        yield tmp_path

    async def validate(_root, _lane, *, approve_verifier, approve_environment):
        """Enter the Compose check and require exact-version approval."""
        nonlocal entrants
        entrants += 1
        if entrants == 2:
            both_entered.set()
        assert await approve_verifier()
        assert await approve_environment()

    async def lookup(query):
        """Record approval queries while both task checks are in flight."""
        nonlocal active_queries, peak_queries
        active_queries += 1
        peak_queries = max(peak_queries, active_queries)
        await both_entered.wait()
        await asyncio.sleep(0)
        active_queries -= 1
        params = query.compile().params.values()
        [task] = [task for task in tasks if task.task_id in params]
        assert task.archive_digest in params
        approved.append(task.task_id)
        return task

    def stop_after_approval(*_args):
        """End inspection after approval without performing image work."""
        raise RuntimeError("approval checked")

    monkeypatch.setattr(sandbox, "admission_view", view)
    monkeypatch.setattr(sandbox, "require_task_compose", validate)
    monkeypatch.setattr(sandbox, "_admission_images", stop_after_approval)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        sandbox, "_require_generated_validation", AsyncMock(return_value=set())
    )
    session = AsyncMock(scalar=AsyncMock(side_effect=lookup))
    with pytest.raises(RuntimeError, match="approval checked"):
        await asyncio.wait_for(
            sandbox.resolve_run_group_sandboxes(
                SandboxSelection(provider="gcpbatch"),
                tasks=tasks,
                settings=Settings(_env_file=None),
                storage=object(),
                session=session,
            ),
            timeout=5,
        )
    assert set(approved) == {task.task_id for task in tasks}
    assert peak_queries == 1


@pytest.mark.parametrize("draft", [False, True])
async def test_an_approved_bundle_cannot_grant_its_draft_slot_verifier_authority(
    monkeypatch, tmp_path, draft
):
    """A catalog approval only permits launch when the actual subject is committed."""
    task_id = uuid4()
    task = SimpleNamespace(
        task_id=task_id,
        archive_digest="sha256:" + "a" * 64,
        draft_revision_id=uuid4() if draft else None,
    )
    approved_row = SimpleNamespace(
        task_id=task_id,
        contributor_id="author",
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=None,
    )
    session = AsyncMock(**{"scalar.return_value": approved_row})
    validated = []

    def validate(root, *, allow_privileged_verifier=False):
        """A restricted verifier completes structural validation after approval."""
        if not allow_privileged_verifier:
            raise VerifierApprovalRequired("requires reviewer approval or owner trust")
        validated.append(root)

    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    authorize = partial(sandbox._approve_subject_verifier, session, task)
    if draft:
        with pytest.raises(JobSubmissionRefused, match="requires reviewer approval"):
            await sandbox.require_task_compose(
                tmp_path, "docker", approve_verifier=authorize
            )
        session.scalar.assert_not_awaited()
        assert not validated
        return

    await sandbox.require_task_compose(tmp_path, "docker", approve_verifier=authorize)
    assert validated == [tmp_path]
    query = session.scalar.await_args.args[0].compile()
    assert task.archive_digest in query.params.values()
    assert ReviewState.ACCEPTED in query.params.values()
    sql = str(query)
    assert "task_owner_trusts.digest = tasks.digest" in sql
    assert "task_owner_trusts.trusted_by = tasks.contributor_id" in sql


async def test_privileged_verifier_refuses_owner_trust_on_unreviewed_foreign_fork() -> (
    None
):
    """TaskOwnerTrust cannot authorize privileged verifiers on an unreviewed foreign
    fork."""
    from ge_api.services.owner_trust import privileged_verifier_approved

    parent_digest = "sha256:" + "b" * 64
    forked_task = SimpleNamespace(
        task_id=uuid4(),
        contributor_id="victim",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent_digest,
    )
    attacker_parent = SimpleNamespace(
        digest=parent_digest,
        contributor_id="attacker",
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    session = AsyncMock()
    session.scalar.return_value = forked_task
    session.execute.return_value = SimpleNamespace(all=lambda: [attacker_parent])

    assert (
        await privileged_verifier_approved(
            session, forked_task.task_id, "sha256:" + "a" * 64
        )
        is False
    )
    accepted_parent = SimpleNamespace(
        digest=parent_digest,
        contributor_id="attacker",
        state=ReviewState.ACCEPTED.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    session.execute.return_value = SimpleNamespace(all=lambda: [accepted_parent])
    assert (
        await privileged_verifier_approved(
            session, forked_task.task_id, "sha256:" + "a" * 64
        )
        is True
    )


@pytest.mark.parametrize(
    ("setting", "foreign", "allowed"),
    [
        ("privileged: true", True, False),
        ("privileged: true", False, True),
        ("privileged: false", True, True),
        ("runtime: sysbox-runc", True, True),
    ],
)
async def test_agent_privilege_checks_lineage_at_admission(
    tmp_path, monkeypatch, setting, foreign, allowed
):
    """Only host privilege on a foreign copy needs review, even with an opt-in."""
    from ge_core.adapters.local_storage import LocalFileStorage

    source = tmp_path / "task"
    (source / "environment").mkdir(parents=True)
    (source / "task.toml").write_text("[metadata.ge]\nprivileged_environment = true\n")
    (source / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    {setting}\n"
    )
    storage = LocalFileStorage(tmp_path / "store")
    archive = await storage.put_dir_layered(source)
    parent = SimpleNamespace(
        digest="sha256:" + "a" * 64,
        state="draft",
        visibility="public_fork",
        contributor_id="other",
        parent_digest="sha256:" + "b" * 64,
    )
    task = SimpleNamespace(
        task_id=uuid4(),
        archive_digest=archive.digest,
        org="acme",
        contributor_id="writer",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent.digest if foreign else None,
    )
    monkeypatch.setattr(
        sandbox, "_require_generated_validation", AsyncMock(return_value=set())
    )
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(all=lambda: [parent])
    admission = sandbox.resolve_sandbox(
        None,
        task=task,
        storage=storage,
        session=session,
        settings=Settings(runner=RunnerSettings(environment=RunnerEnvironment.GKE)),
    )
    if allowed:
        assert await admission == ("gke", {})
    else:
        with pytest.raises(sandbox.TaskComposeRunRefused, match="privileged"):
            await admission
