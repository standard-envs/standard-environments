"""The runner's one hard requirement: survive our own restart (SPEC 8.7).

`harbor_bin` is pointed at a stand-in shell command so these exercise the
durability machinery -- handle file, exit code, resume -- without needing
Harbor, Docker, or a model key. What is under test is our plumbing; what
happens inside a real run is Harbor's business (D11).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.ports.runner import JobRunner, JobSpec, RunStatus


def _spec(**overrides) -> JobSpec:
    base = {
        "job_id": uuid4(),
        "harbor_job_config": {
            "agents": [{"name": "claude-code"}],
            "n_attempts": 2,
        },
    }
    return JobSpec(**(base | overrides))


async def _await_terminal(runner: LocalHarborRunner, handle, *, timeout: float = 10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        handle = await runner.status(handle)
        if handle.status in (RunStatus.SUCCEEDED, RunStatus.FAILED):
            return handle
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never finished; last status {handle.status}")


def test_satisfies_the_port(tmp_path: Path) -> None:
    assert isinstance(LocalHarborRunner(tmp_path), JobRunner)


async def test_submit_writes_a_config_harbor_can_read(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()

    handle = await runner.submit(spec)
    config = yaml.safe_load((runner.job_dir(spec.job_id) / "job.yaml").read_text())

    # job_name and jobs_dir are pinned by us: Harbor defaults job_name to a
    # timestamp, which two jobs in the same second would collide on.
    assert config["job_name"] == str(spec.job_id)
    assert config["jobs_dir"] == "jobs"
    assert config["n_attempts"] == 2  # our fields pass through untouched
    assert handle.status is RunStatus.RUNNING


async def test_the_run_is_non_interactive(tmp_path: Path) -> None:
    """A queued job has nobody to answer Harbor's env-access prompt.

    Any task declaring `[verifier.env]` -- every apex task, since that is how
    the judge's credentials reach the grader -- makes `harbor run` list the
    variables and ask "Proceed? (Y/n)". The child's stdin is /dev/null, so
    without `--yes` the read hits EOF and the job dies as `harbor exited 1`
    with nothing in our log naming a prompt. Cost ticket 015 its first gate
    rung; this is what stops it costing the next one.
    """
    recorder = tmp_path / "argv"
    stub = tmp_path / "harbor-stub"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {recorder}\n')
    stub.chmod(0o755)
    runner = LocalHarborRunner(tmp_path, harbor_bin=str(stub))
    spec = _spec()

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.SUCCEEDED
    assert "--yes" in recorder.read_text().splitlines()


async def test_a_successful_run_reaches_succeeded(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.SUCCEEDED
    assert handle.finished_at is not None


async def test_a_failing_run_reports_the_exit_code(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="false")

    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.FAILED
    assert "exited 1" in (handle.error or "")


async def test_status_survives_a_restart(tmp_path: Path) -> None:
    """The point of the handle file.

    A second runner instance -- standing in for the process that comes back
    after a deploy -- must be able to report on a job it never launched.
    """
    original = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()
    handle = await original.submit(spec)
    await _await_terminal(original, handle)

    restarted = LocalHarborRunner(tmp_path, harbor_bin="true")
    recovered = restarted.read_handle(spec.job_id)

    assert recovered is not None
    assert (await restarted.status(recovered)).status is RunStatus.SUCCEEDED


async def test_collect_returns_harbors_result_verbatim(tmp_path: Path) -> None:
    """Category A: the payload is stored whole, not shredded (SPEC 7.1)."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()
    handle = await _await_terminal(runner, await runner.submit(spec))

    result = {
        "id": str(uuid4()),
        "n_total_trials": 3,
        "stats": {"n_completed_trials": 3, "cost_usd": 1.25},
        "a_field_we_never_modelled": True,
    }
    assert handle.output_dir is not None
    handle.output_dir.mkdir(parents=True, exist_ok=True)
    (handle.output_dir / "result.json").write_text(json.dumps(result))

    assert await runner.collect(handle) == result


async def test_collect_before_the_result_exists_raises(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    handle = await runner.submit(_spec())

    with pytest.raises(FileNotFoundError):
        await runner.collect(handle)


async def test_cancel_marks_the_job_cancelled(tmp_path: Path) -> None:
    slow = tmp_path / "slow-harbor"
    slow.write_text("#!/bin/sh\nsleep 30\n")
    slow.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(slow))
    handle = await runner.submit(_spec())

    cancelled = await runner.cancel(handle)

    assert cancelled.status is RunStatus.CANCELLED
    assert runner.read_handle(handle.job_id).status is RunStatus.CANCELLED
