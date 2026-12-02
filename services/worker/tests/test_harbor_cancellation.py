"""R9: cancelled Harbor trial scopes never contribute relational evidence."""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor.job import Job
from harbor.models.job.config import RetryConfig
from harbor.models.job.lock import TrialLock
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.models.verifier.result import VerifierResult
from harbor.trial.hooks import TrialEvent, TrialHookEvent
from harbor.trial.queue import TrialQueue

import ge_core.harbor_plugin_shim as shim
from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import (
    _TrialEvidence,
    ingest_job_result,
    ingest_trial_result,
)
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_worker import store

FIXTURE_TRIAL = (
    Path(__file__).parent
    / "data/harbor_criterion_judged_v1/recovery/task-recovery__Lp7bgke"
)
CANCELLED_AUTHORITY = "absent"
CANCELLED_REASON = "trial_cancelled"


class _HookJob:
    """Use Harbor 0.21's real registration and retry classification methods."""

    add_hook = Job.add_hook
    on_verification_started = Job.on_verification_started
    on_trial_ended = Job.on_trial_ended
    on_trial_cancelled = Job.on_trial_cancelled

    def __init__(self) -> None:
        retry = RetryConfig(max_retries=1)
        self.config = SimpleNamespace(retry=retry)
        self._trial_queue = TrialQueue(n_concurrent=1, retry_config=retry)

    def callbacks(self, event: TrialEvent) -> list[Any]:
        return list(self._trial_queue._hooks[event])

    def would_retry(self, exception_type: str) -> bool:
        return self._trial_queue._should_retry_exception(exception_type)


def _private_plugin_state(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    private_state = path / "hmac.key"
    private_state.write_bytes(bytes(range(32)))
    private_state.chmod(0o600)


def _event(
    output: Path, *, trial_id: UUID, trial_name: str, reward: float
) -> TrialHookEvent:
    config = TrialConfig.model_validate_json(
        (FIXTURE_TRIAL / "config.json").read_text()
    ).model_copy(update={"trials_dir": output, "trial_name": trial_name})
    lock = TrialLock.model_validate_json((FIXTURE_TRIAL / "lock.json").read_text())
    result = TrialResult.model_validate_json(
        (FIXTURE_TRIAL / "result.json").read_text()
    ).model_copy(
        update={
            "id": trial_id,
            "trial_name": trial_name,
            "verifier_result": VerifierResult(rewards={"quality": reward}),
            "exception_info": None,
            "finished_at": None,
        }
    )
    verifier = output / trial_name / "verifier"
    verifier.mkdir(parents=True)
    (verifier / "agent-mounted-marker").write_text("untrusted pre-verifier bytes")
    return TrialHookEvent(
        event=TrialEvent.START,
        task_name=result.task_name,
        config=config,
        result=result,
        lock=lock,
    )


def _event_as(event: TrialHookEvent, kind: TrialEvent) -> TrialHookEvent:
    return TrialHookEvent(
        event=kind,
        task_name=event.task_name,
        config=event.config,
        result=event.result,
        lock=event.lock,
    )


async def _invoke(job: _HookJob, event: TrialHookEvent) -> BaseException | None:
    try:
        for callback in job.callbacks(event.event):
            await callback(event)
    except BaseException as exc:  # the assertion needs the exact retry behavior
        return exc
    return None


def _write_result(event: TrialHookEvent) -> None:
    trial_dir = Path(event.config.trials_dir) / event.config.trial_name
    (trial_dir / "result.json").write_text(event.result.model_dump_json())
    (trial_dir / "lock.json").write_text(event.lock.model_dump_json())


def _write_cancelled_sidecars(event: TrialHookEvent, phase: str) -> None:
    verifier = Path(event.config.trials_dir) / event.config.trial_name / "verifier"
    verifier.mkdir(parents=True, exist_ok=True)
    if phase == "before-verifier":
        (verifier / "reward-details.json").write_text(
            json.dumps(
                {
                    "quality": [
                        {
                            "criteria": [
                                {
                                    "id": "post-cancel-forged",
                                    "value": 0.0,
                                    "weight": 1.0,
                                }
                            ]
                        }
                    ]
                }
            )
        )
    elif phase == "partial-sidecar":
        (verifier / "reward-details.json").write_bytes(b'{"quality":')
        (verifier / "reward-errors.json").write_bytes(b'{"judge":')
    else:
        (verifier / "reward-details.json").write_text(
            json.dumps(
                {
                    "quality": [
                        {
                            "criteria": [
                                {
                                    "id": "complete-before-cancel",
                                    "value": 0.0,
                                    "weight": 1.0,
                                }
                            ]
                        }
                    ]
                }
            )
        )
        (verifier / "reward-errors.json").write_text(
            json.dumps(
                {
                    "cancelled-judge": {
                        "status": "errored",
                        "kind": "llm",
                        "error": "must never reach relational evidence",
                    }
                }
            )
        )


def _seed_details() -> dict[str, object]:
    return {
        "quality": [
            {
                "criteria": [
                    {
                        "id": "stale-before-cancellation",
                        "value": 0.0,
                        "weight": 1.0,
                    }
                ]
            }
        ]
    }




async def test_r9_cancellation_journal_failure_never_requests_ordinary_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "output"
    output.mkdir()
    state = tmp_path / "platform-state"
    _private_plugin_state(state)
    event = _event(
        output,
        trial_id=UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"),
        trial_name="cancelled",
        reward=0.0,
    )
    plugin = shim.PlatformEvidencePlugin(state_path=str(state.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)

    def fail_write(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise OSError(errno.ENOSPC, "scripted cancellation journal failure")

    monkeypatch.setattr(plugin._rotation._ops, "write_status", fail_write)  # noqa: SLF001
    error = await _invoke(job, _event_as(event, TrialEvent.CANCEL))
    await plugin.on_job_end(None)

    assert {
        "error": error,
        "hook_count": len(job.callbacks(TrialEvent.CANCEL)),
        "ordinary_retry_requested": (
            job.would_retry(type(error).__name__) if error is not None else False
        ),
    } == {
        "error": None,
        "hook_count": 1,
        "ordinary_retry_requested": False,
    }
