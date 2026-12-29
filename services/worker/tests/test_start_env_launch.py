"""What a launch puts in `task_secrets` for a start.sh run and for every other job."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import ge_worker.service as worker_service
from ge_api.db.tables import Task
from ge_api.services.api_proxy import ProxyUse
from ge_api.services.credentials import TaskSecretMissing
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import JobSpec
from ge_worker.service import JobService

TASK_KEY, LOGIN = uuid4(), uuid4()
PICK = {"credential": str(LOGIN), "part": "key"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("package_source", "expected"),
    [
        (CredentialSource.UNKNOWN, CredentialSource.BYO_API_KEY),
        (CredentialSource.BYO_OAUTH, CredentialSource.BYO_OAUTH),
    ],
)
async def test_activated_launcher_seat_replaces_only_unknown_funding(
    monkeypatch: pytest.MonkeyPatch,
    package_source: CredentialSource,
    expected: CredentialSource,
) -> None:
    """The committed handoff uses activated BYO funding when its spec is unknown."""
    origin = "https://launcher.example"
    runtime = GatewayRuntime(key="fixture", base_url=origin)
    monkeypatch.setattr(worker_service, "launcher_gateway_origin", lambda _: origin)
    service = SimpleNamespace(
        _services=SimpleNamespace(settings=None),
        _require_launch_owner=AsyncMock(),
        _stopped_before_launch=AsyncMock(return_value=False),
        _team_gateway_activation=lambda *_: nullcontext({"lead": (None, runtime)}),
    )
    job = _job({"start_sh": {}})
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        package_credential_source=package_source,
    )
    session = AsyncMock()
    assert await JobService._commit_launcher_seats(
        cast(JobService, service), session, job, "run-1", spec, []
    )
    assert job.credential_source is expected


def _job(config: dict[str, Any], submitted_by: str | None = "owner") -> Any:
    """A claimed job with this Harbor config."""
    return SimpleNamespace(
        job_id=uuid4(),
        task_id=uuid4(),
        kind=worker_service.HARBOR_RUN_KIND,
        harbor_job_config=config,
        submitted_by=submitted_by,
        workflow_run_id="run-1",
    )


@pytest.fixture
def resolvers(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, AsyncMock]:
    """The two vault reads, each answering for the names it is asked."""
    task = AsyncMock(
        side_effect=lambda *_, names, **__: (
            {name: "task-token" for name in names},
            {TASK_KEY} if names else set(),
        )
    )
    start = AsyncMock(
        side_effect=lambda *_, env, **__: (
            {name: "picked" for name, entry in env.items() if "credential" in entry},
            {LOGIN} if env else set(),
        )
    )
    monkeypatch.setattr(worker_service, "resolve_task_secrets", task)
    monkeypatch.setattr(worker_service, "resolve_start_env", start)
    return task, start


async def _secrets(job: Any, names: set[str]) -> tuple[dict[str, str], set[Any]]:
    """The launch's own step on a service holding only its vault."""
    service = SimpleNamespace(_services=SimpleNamespace(secrets=None))
    task = Task(
        task_id=job.task_id,
        contributor_id="owner",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    session = SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, key: task if model is Task else None)
    )
    return await JobService._task_secrets(service, session, job, names)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_a_start_sh_run_gets_its_picked_logins_beside_the_tasks_own_secret(
    resolvers: tuple[AsyncMock, AsyncMock],
) -> None:
    """Both kinds reach the machine and both logins the redaction capture; the proxy key
    is for this job's run, and a name the run fills is not asked of the task's vault."""
    env = {"KEY": PICK, "HF_TOKEN": PICK, "JUDGE": {"value": "claude-code"}}
    job = _job({"start_sh": {"args": [], "env": env}})

    values, used = await _secrets(job, {"HF_TOKEN", "OTHER"})

    assert values == {"KEY": "picked", "HF_TOKEN": "picked", "OTHER": "task-token"}
    assert used == {TASK_KEY, LOGIN}
    task_call, pick_call = (resolver.await_args for resolver in resolvers)
    assert task_call is not None and pick_call is not None
    assert task_call.kwargs["names"] == {"OTHER"}
    use = pick_call.kwargs["use"]
    assert use == ProxyUse("start_sh", str(job.job_id), (), "run-1")


@pytest.mark.anyio
async def test_every_other_job_reads_what_it_read_before(
    resolvers: tuple[AsyncMock, AsyncMock],
) -> None:
    """Without the key a job gets its task's secrets alone, or reads no vault at all."""
    assert await _secrets(_job({}), {"HF_TOKEN"}) == (
        {"HF_TOKEN": "task-token"},
        {TASK_KEY},
    )
    for resolver in resolvers:
        resolver.reset_mock()
    assert await _secrets(_job({"start_sh": {"args": ["--yes"]}}), set()) == ({}, set())
    assert not any(resolver.await_count for resolver in resolvers)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("env", "names"),
    [
        ({"KEY": PICK}, set()),
        ({"JUDGE": {"value": "claude-code"}, "KEY": PICK}, set()),
        ({"JUDGE": {"value": "claude-code"}}, {"HF_TOKEN"}),
    ],
    ids=["pick", "pick-beside-text", "task-secret"],
)
async def test_what_a_vault_holds_needs_a_submitter(
    env: dict[str, Any], names: set[str]
) -> None:
    """A job whose submitter was deleted has no vault to read a value from."""
    with pytest.raises(TaskSecretMissing, match="no submitter"):
        await _secrets(_job({"start_sh": {"env": env}}, None), names)


@pytest.mark.anyio
async def test_plain_values_alone_need_no_submitter(
    resolvers: tuple[AsyncMock, AsyncMock],
) -> None:
    """Text stored with the run is read from no vault, one that fills the task's own
    secret name included, so a deleted submitter does not stop it here."""
    env = {"JUDGE": {"value": "claude-code"}, "HF_TOKEN": {"value": "typed"}}

    assert await _secrets(_job({"start_sh": {"env": env}}, None), {"HF_TOKEN"}) == (
        {},
        set(),
    )
    assert not any(resolver.await_count for resolver in resolvers)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("config", "masked"),
    [({"start_sh": {"args": []}}, True), ({}, False)],
    ids=["start-sh", "ordinary"],
)
async def test_what_a_start_sh_run_prints_is_masked_by_its_logins_exact_text(
    config: dict[str, Any], masked: bool
) -> None:
    """No role names a start.sh run's logins, so both the live preview and the ingest
    read the vault for it; a job with no login still reads none and masks by shape."""
    login = "made-up-login-of-no-known-shape"
    vault = AsyncMock(return_value=[login])
    service: Any = SimpleNamespace(_run_redaction_secrets=vault)
    job = _job(config)
    job.credential_for = lambda role: None
    job.gateway_route = job.credential_source = None

    preview = await JobService._live_preview_scrubber(service, None, job)  # type: ignore[arg-type]
    _, ingest, _ = await JobService._credential_provenance(service, None, job)  # type: ignore[arg-type]

    assert preview is not None
    for scrub in (preview, ingest):
        assert (login not in scrub(f"proxy key: {login}")) is masked
    assert vault.await_count == (2 if masked else 0)
