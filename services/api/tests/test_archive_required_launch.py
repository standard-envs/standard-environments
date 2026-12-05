"""A task version with no stored archive is refused before any launch work starts."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api import cli
from ge_api.db.tables import Task
from ge_api.routers import jobs as jobs_router
from ge_api.routers import run_groups as groups_router
from ge_api.services.jobs import (
    DraftRunSubject,
    JobSubmissionRefused,
    require_stored_archive,
    submit_task_job,
)

DIGEST = "sha256:" + "ab" * 32
REFUSAL = "This task version has no stored archive, so it cannot be launched."
REFUSED = f"{REFUSAL} Task: acme/widget, version 3."


def _no_archive_task() -> Task:
    """A stored task version whose archive was never written."""
    return Task(
        task_id=uuid4(),
        digest=DIGEST,
        archive_digest=None,
        org="acme",
        name="widget",
        version=3,
    )


class _Admission:
    """A ModelAdmission that primes nothing, so the subject check is what runs."""

    async def prime(self, *args: object, **kwargs: object) -> None:
        """Accept the runs without pricing them."""
        return None


class _Preflight:
    """A credential preflight that probes nothing, so the route moves on."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Accept the session and secrets the route passes, and ignore them."""

    async def __call__(self, credential_ids: list[object]) -> None:
        """Pass every credential without a live probe."""
        return None


async def test_submit_refuses_a_version_with_no_archive_before_any_read() -> None:
    """submit_task_job refuses a NULL archive first, so the session is never used."""
    session = AsyncMock()
    with pytest.raises(JobSubmissionRefused) as refused:
        await submit_task_job(
            session,
            _no_archive_task(),
            meter=Mock(),
            model_catalogs=[],
            agents=["claude-code"],
            may_spend_owner_keys=False,
        )
    assert str(refused.value) == REFUSED
    assert session.mock_calls == []


async def test_create_job_returns_409_before_resolve_sandbox_starts_a_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route answers 409 with the refusal before an image publish can start.

    Where the route reaches resolve_sandbox, the stub fails with a message naming
    the ordering, so a route without the check fails for that reason.
    """

    async def reached(*args: object, **kwargs: object) -> None:
        """Fail the test: the sandbox step ran before the archive refusal."""
        raise AssertionError("resolve_sandbox ran before the archive refusal")

    resolve = AsyncMock(side_effect=reached)
    monkeypatch.setattr(jobs_router, "ModelAdmission", _Admission)
    monkeypatch.setattr(
        jobs_router, "_submitted_subject", AsyncMock(return_value=_no_archive_task())
    )
    monkeypatch.setattr(
        jobs_router, "launch_overlay_record", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(jobs_router, "CredentialPreflight", _Preflight)
    monkeypatch.setattr(
        jobs_router, "freeze_launch_versions", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(jobs_router, "resolve_sandbox", resolve)
    body = SimpleNamespace(
        gateway="platform",
        skill_overlay_id=None,
        credential_id=None,
        judge_credential_id=None,
        targets=None,
        agents=["claude-code"],
        harness_versions=None,
        sandbox=None,
    )
    with pytest.raises(HTTPException) as refused:
        await jobs_router.create_job(
            principal=Mock(),
            session=AsyncMock(),
            services=Mock(),
            settings=Mock(),
            catalogs=Mock(),
            harness_registry=Mock(),
            body=body,
            image_publisher=Mock(),
            image_liveness=Mock(),
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == REFUSED
    resolve.assert_not_awaited()


async def test_a_run_group_refuses_before_any_sandbox_is_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run group that holds an archive-less version is refused before a publish."""

    async def reached(*args: object, **kwargs: object) -> None:
        """Fail the test: the group resolved sandboxes before the archive refusal."""
        raise AssertionError("resolve_run_group_sandboxes ran before the refusal")

    resolve = AsyncMock(side_effect=reached)
    monkeypatch.setattr(groups_router, "resolve_run_group_sandboxes", resolve)
    prepared = SimpleNamespace(tasks=[SimpleNamespace(ran=_no_archive_task())])
    with pytest.raises(JobSubmissionRefused) as refused:
        await groups_router._resolve_sandboxes(
            session=AsyncMock(),
            principal=Mock(is_admin=False),
            services=Mock(),
            image_publisher=None,
            image_liveness=None,
            run=Mock(sandbox=None, gateway="platform"),
            prepared=prepared,
        )
    assert str(refused.value) == REFUSED
    resolve.assert_not_awaited()


async def test_cli_job_submit_refuses_before_resolve_sandbox_starts_a_publish(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`job submit` prints the refusal and exits 2 before an image publish can start."""

    async def reached(*args: object, **kwargs: object) -> None:
        """Fail the test: the CLI resolved a sandbox before the archive refusal."""
        raise AssertionError("resolve_sandbox ran before the archive refusal")

    session = AsyncMock()
    session.get = AsyncMock(return_value=_no_archive_task())

    @asynccontextmanager
    async def scope():
        """Hand the test's session to the command, as the real scope does."""
        yield session

    resolve = AsyncMock(side_effect=reached)
    monkeypatch.setattr(cli, "get_settings", Mock())
    monkeypatch.setattr(cli, "get_api_settings", Mock())
    monkeypatch.setattr(cli, "build_secret_store", Mock())
    monkeypatch.setattr(cli, "build_object_storage", Mock())
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli, "_ensure_user", AsyncMock(return_value=Mock(user_id="user-1"))
    )
    monkeypatch.setattr(cli, "resolve_sandbox", resolve)
    args = SimpleNamespace(
        targets=None,
        agents=None,
        models=None,
        as_user=None,
        task_id=str(uuid4()),
        sandbox="docker",
        project=None,
        region=None,
        machine_type=None,
    )
    assert await cli._run_job_submit(args) == 2
    assert capsys.readouterr().err == f"error: {REFUSED}\n"
    resolve.assert_not_awaited()
    session.rollback.assert_awaited()


def test_a_draft_revision_refusal_names_the_revision() -> None:
    """A draft has no name or version, so its refusal names the revision and org."""
    revision = uuid4()
    draft = DraftRunSubject(
        task_id=None,
        draft_id=uuid4(),
        draft_revision_id=revision,
        archive_digest="",
        digest=DIGEST,
        org="acme",
    )
    with pytest.raises(JobSubmissionRefused) as refused:
        require_stored_archive(draft)
    assert str(refused.value) == (f"{REFUSAL} Draft revision: {revision} of acme.")
