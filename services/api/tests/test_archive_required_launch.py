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
from ge_api.services import skill_refinement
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
        organization_id=None,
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
            by_api_key=False,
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
    with pytest.raises(HTTPException) as refused, groups_router.http_refusals():
        await groups_router._resolve_sandboxes(
            session=AsyncMock(),
            principal=Mock(is_admin=False),
            services=Mock(),
            image_publisher=None,
            image_liveness=None,
            run=Mock(sandbox=None, gateway="platform"),
            prepared=prepared,
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == REFUSED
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


def _stored_task() -> Task:
    """A stored task version whose archive was written at ingest."""
    return Task(
        task_id=uuid4(),
        digest=DIGEST,
        archive_digest=DIGEST,
        org="acme",
        name="gadget",
        version=1,
    )


class _Run:
    """The fields of a comparison arm's run request that the route reads."""

    def __init__(self, label: str) -> None:
        """Name the arm, and give it the fields the route checks before resolving."""
        self.label = label
        self.targets = None
        self.agents = ["claude-code"]
        self.harness_versions: dict[str, str] = {}
        self.gateway = None
        self.credential_id = None
        self.judge_credential_id = None
        self.sandbox = Mock(model_dump_json=Mock(return_value='{"lane": "docker"}'))

    def model_dump(self, *, mode: str, exclude: set[str]) -> dict[str, str]:
        """Dump the arm's identity, which the route compares across arms."""
        return {"label": self.label}

    def model_copy(self, *, update: dict[str, object]) -> "_Run":
        """Return the arm itself, since the route only reads its gateway."""
        return self


async def test_a_run_group_refuses_a_later_archive_less_member_before_any_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group whose first member is stored is refused when a later one is not."""

    async def reached(*args: object, **kwargs: object) -> None:
        """Fail the test: the group resolved a sandbox before the later refusal."""
        raise AssertionError("resolve_run_group_sandboxes ran before the refusal")

    resolve = AsyncMock(side_effect=reached)
    monkeypatch.setattr(groups_router, "resolve_run_group_sandboxes", resolve)
    prepared = SimpleNamespace(
        tasks=[
            SimpleNamespace(ran=_stored_task()),
            SimpleNamespace(ran=_no_archive_task()),
        ]
    )
    with pytest.raises(HTTPException) as refused, groups_router.http_refusals():
        await groups_router._resolve_sandboxes(
            session=AsyncMock(),
            principal=Mock(is_admin=False),
            services=Mock(),
            image_publisher=None,
            image_liveness=None,
            run=Mock(sandbox=None, gateway="platform"),
            prepared=prepared,
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == REFUSED
    resolve.assert_not_awaited()


async def test_comparison_refuses_a_later_arm_before_an_earlier_one_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A comparison whose second arm has no archive answers 409 and resolves nothing."""

    async def reached(*args: object, **kwargs: object) -> None:
        """Fail the test: an earlier arm resolved a sandbox before the refusal."""
        raise AssertionError("resolve_run_group_sandboxes ran before the refusal")

    stored, bare = _stored_task(), _no_archive_task()
    siblings = [SimpleNamespace(run=_Run("first")), SimpleNamespace(run=_Run("second"))]
    entries = [
        SimpleNamespace(
            replayed=False,
            group_id=uuid4(),
            tasks=[SimpleNamespace(task=task, draft=None, ran=task)],
        )
        for task in (stored, bare)
    ]
    resolve = AsyncMock(side_effect=reached)
    monkeypatch.setattr(groups_router, "_comparison_siblings", lambda body: siblings)
    monkeypatch.setattr(
        groups_router, "prepare_run_group", AsyncMock(side_effect=entries)
    )
    monkeypatch.setattr(
        skill_refinement,
        "benchmark_skill_default",
        AsyncMock(side_effect=lambda session, principal, sibling: sibling),
    )
    # The newest-versions call, then one call per arm; distinct arms must differ.
    monkeypatch.setattr(
        groups_router,
        "freeze_launch_versions",
        AsyncMock(side_effect=[{}, {"claude-code": "1"}, {"claude-code": "2"}]),
    )
    monkeypatch.setattr(groups_router, "_check_launch", AsyncMock(return_value=None))
    monkeypatch.setattr(
        groups_router,
        "with_task_drafts",
        AsyncMock(
            side_effect=lambda session, storage, principal, run, prepared: prepared
        ),
    )
    monkeypatch.setattr(groups_router, "_preflight_lane", AsyncMock(return_value=None))
    monkeypatch.setattr(groups_router, "CredentialPreflight", _Preflight)
    monkeypatch.setattr(groups_router, "_cover_longest_run", AsyncMock(return_value=[]))
    monkeypatch.setattr(groups_router, "resolve_run_group_sandboxes", resolve)
    with pytest.raises(HTTPException) as refused, groups_router.http_refusals():
        await groups_router.submit_comparison(
            principal=Mock(is_admin=False, user_id="user-1"),
            session=AsyncMock(),
            services=Mock(),
            settings=Mock(),
            catalogs=Mock(),
            harness_registry=Mock(),
            body=Mock(),
            image_publisher=None,
            image_liveness=None,
            model_admission=_Admission(),
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == REFUSED
    resolve.assert_not_awaited()
