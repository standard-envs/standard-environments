"""What a launch puts in `task_secrets` for a start.sh run and for every other job."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import ge_worker.service as worker_service
from ge_api.services.api_proxy import ProxyUse
from ge_api.services.credentials import TaskSecretMissing
from ge_worker.service import JobService

TASK_KEY, LOGIN = uuid4(), uuid4()
PICK = {"credential": str(LOGIN), "part": "key"}


def _job(config: dict[str, Any], submitted_by: str | None = "owner") -> Any:
    """A claimed job with this Harbor config."""
    return SimpleNamespace(
        job_id=uuid4(),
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
    return await JobService._task_secrets(service, None, job, names)  # type: ignore[arg-type]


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
    assert resolvers[0].await_args.kwargs["names"] == {"OTHER"}
    use = resolvers[1].await_args.kwargs["use"]
    assert use == ProxyUse("job", str(job.job_id), (), "run-1")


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
async def test_picked_logins_need_a_submitter() -> None:
    """A job nobody submitted has no vault to read a pick from."""
    with pytest.raises(TaskSecretMissing, match="no submitter"):
        await _secrets(_job({"start_sh": {"env": {"KEY": PICK}}}, None), set())
