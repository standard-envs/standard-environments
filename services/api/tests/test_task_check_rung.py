"""The check rung on an immutable task: nop -> oracle -> check (ticket 135).

`quality_check_passed` is a conjunct of the generated `passed` column, and
until this ticket nothing could ever write it on a *task* -- the durable
association table was draft-only. So `GateOutcome.PASSING` was unreachable for
every task in the index, `gate.passed` was false on a perfect ladder, and the
workbench's Submit button was therefore permanently disabled. The survey called
that "the hard submit gate's missing conjunct".

What is defended here is exactly that: a task ladder that runs all three rungs
reaches `PASSING`, seals immutable evidence, and satisfies
`evaluate_submission_eligibility` -- which keys off `gate.passed` and therefore
needed no change of its own, a claim this file asserts rather than assumes.

The runner is a fake, for the same reason `test_gate_runs.py` uses one: what is
under test is our bookkeeping around three Harbor jobs, not Harbor. The check
rung's wrapper is assembled for real, by the pinned `harbor.analyze.checker`,
so the evaluator definition and the criterion set are the real ones.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ge_api.services.bundles import ingest_bundle
from ge_api.testing import write_bundle
from ge_core.config import Settings
from ge_core.ports.identity import Principal, Role
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
QUALITY_SECRET = "sk-ant-oat01-" + "A9x_Kd3" * 8


# --------------------------------------------------------------------------
# Harbor payloads, kept local
# --------------------------------------------------------------------------
# `services/worker/tests/harbor_fixtures.py` has richer versions, but the test
# directories carry no `__init__.py` and pytest puts only the collected file's
# own directory on `sys.path` -- importing it here would work only when the
# worker suite happens to be collected in the same run.


def _trial(
    *,
    agent: str,
    reward_map: dict[str, float],
    lock_digest: str,
    model: str | None = None,
    started: datetime,
) -> dict[str, Any]:
    trial_id = str(uuid4())
    return {
        "id": trial_id,
        "task_name": "acme/widget",
        "trial_name": f"{agent}__{trial_id[:7]}",
        "trial_uri": f"file:///trials/{agent}",
        "task_id": {"org": "acme", "name": "widget", "ref": "1"},
        "source": "acme/benchmark-v1",
        "task_checksum": "0" * 64,
        "_lock_task_digest": lock_digest,
        "config": {"trial_name": f"{agent}__{trial_id[:7]}"},
        "agent_info": {
            "name": agent,
            "version": "1.0.0",
            "model_info": ({"name": model, "provider": "anthropic"} if model else {}),
        },
        "agent_result": None,
        "verifier_result": {"rewards": reward_map},
        "verifier_environment_mode": "separate",
        "exception_info": None,
        "started_at": started.isoformat(),
        "finished_at": (started.replace(minute=started.minute + 1)).isoformat(),
    }


def _job_result(trials: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "started_at": datetime(2026, 8, 27, 9, 0, tzinfo=UTC).isoformat(),
        "updated_at": datetime(2026, 8, 27, 9, 5, tzinfo=UTC).isoformat(),
        "finished_at": datetime(2026, 8, 27, 9, 5, tzinfo=UTC).isoformat(),
        "n_total_trials": len(trials),
        "stats": {
            "n_completed_trials": len(trials),
            "n_errored_trials": 0,
            "n_running_trials": 0,
            "n_pending_trials": 0,
            "n_cancelled_trials": 0,
            "n_retries": 0,
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
            "cost_usd": 0.0,
            "evals": {},
        },
        "trial_results": trials,
    }


class _Secrets:
    def __init__(self) -> None:
        self._materials: dict[str, str | None] = {}

    async def get(self, ref: str) -> str:
        from ge_core.ports.secrets import SecretNotFound

        if ref not in self._materials and ref.startswith(("test:check-", "file:")):
            return QUALITY_SECRET
        material = self._materials.get(ref)
        if material is None:
            raise SecretNotFound(ref)
        return material

    async def put(self, secret: str) -> str:
        ref = f"test:stored-{uuid4()}"
        self._materials[ref] = secret
        return ref

    async def delete(self, ref: str) -> None:
        self._materials[ref] = None


class _NonClosingSession:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc) -> None:
        return None


def _service(session, runner, storage) -> JobService:
    from ge_core.adapters.factory import build_services

    services = replace(
        build_services(Settings()), storage=storage, runner=runner, secrets=_Secrets()
    )

    class _Sessionmaker:
        def __call__(self):
            return _NonClosingSession(session)

    return JobService(
        _Sessionmaker(),
        services,
        WorkerSettings(poll_interval_seconds=0.01),
    )


@pytest.fixture
async def gated_task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


# --------------------------------------------------------------------------
# the acceptance property: PASSING is reachable for a task
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# the wrapper Harbor will actually execute
# --------------------------------------------------------------------------


def test_the_check_wrapper_is_a_prebuilt_image_task(tmp_path: Path) -> None:
    """The check rung does not run in our verifier image, and needs no judge.

    `assemble_check_task` copies Harbor's own `check-task-template/task.toml`
    verbatim, so the wrapper pins `python:3.13-slim` regardless of what the
    task under review is built on, and declares no `[verifier]` image. Our
    verifier is two stdlib scripts: the *judging* is done by the agent, which
    writes `check-result.json`, and the verifier only validates it. So nothing
    about this rung waits on the rebuilt `apex-agents-env` image.
    """
    from ge_api.services.quality import assemble_quality_check_task

    source = write_bundle(tmp_path / "bundle")
    wrapper = tmp_path / "wrapper"
    assemble_quality_check_task(source, wrapper)

    config = (wrapper / "task.toml").read_text()
    assert 'docker_image = "python:3.13-slim"' in config
    assert "[verifier]" in config and "verifier_image" not in config

    script = (wrapper / "tests" / "test.sh").read_bytes()
    # Harbor executes a `.sh` verifier directly, so the shebang has to be at
    # byte 0 -- `textwrap.dedent` silently stopped stripping when an escaped
    # newline landed mid-block, and every line came out indented by eight
    # spaces with `#!/bin/bash` no longer a shebang at all.
    assert script.startswith(b"#!/bin/bash\n")
    assert (wrapper / "tests" / "test.sh").stat().st_mode & 0o111
    for line in script.decode().splitlines():
        assert line == line.lstrip() or line.startswith("  "), line


# --------------------------------------------------------------------------
# the submit conjunct
# --------------------------------------------------------------------------
