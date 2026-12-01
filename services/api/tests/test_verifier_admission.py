"""Launch admission uses exact version approval across the sandbox lanes."""

from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.schemas import SandboxSelection
from ge_api.services import sandbox
from ge_api.services.jobs import JobSubmissionRefused
from ge_core.config import Settings
from ge_core.harbor.compose_networks import VerifierApprovalRequired
from ge_core.models.review import ReviewState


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
    session = AsyncMock(**{"scalar.return_value": task_id})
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
