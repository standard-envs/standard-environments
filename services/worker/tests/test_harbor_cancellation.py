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


@pytest.mark.parametrize(
    "phase", ["before-verifier", "partial-sidecar", "complete-before-end"]
)
async def test_r9_cancellation_wins_at_every_sidecar_phase(
    session, users, tmp_path: Path, phase: str
) -> None:
    """CANCEL outranks rotation and bytes written before trial END."""
    output = tmp_path / "output"
    output.mkdir()
    state = tmp_path / "platform-state"
    _private_plugin_state(state)
    earlier_id = UUID("11111111-2222-4333-8444-555555555555")
    cancelled_id = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    earlier = _event(
        output, trial_id=earlier_id, trial_name="completed-earlier", reward=0.75
    )
    cancelled = _event(
        output, trial_id=cancelled_id, trial_name="cancelled-later", reward=0.0
    )
    plugin = shim.PlatformEvidencePlugin(state_path=str(state.resolve()))
    job = _HookJob()
    ended: list[UUID] = []

    async def record_end(event: TrialHookEvent) -> None:
        ended.append(event.trial_id)

    job.on_trial_ended(record_end)
    await plugin.on_job_start(job)
    await plugin.on_job_start(job)

    verification_error = await _invoke(
        job, _event_as(earlier, TrialEvent.VERIFICATION_START)
    )
    _write_result(earlier)
    end_error = await _invoke(job, _event_as(earlier, TrialEvent.END))

    cancelled_verification_error = None
    if phase != "before-verifier":
        cancelled_verification_error = await _invoke(
            job, _event_as(cancelled, TrialEvent.VERIFICATION_START)
        )
        status_name = f"isolation-status-{cancelled_id}.json"
        plugin._rotation._record_invalid(  # noqa: SLF001 - private fault matrix seam
            status_name, "verifier_isolation_unproven"
        )
    _write_cancelled_sidecars(cancelled, phase)
    cancel_error = await _invoke(job, _event_as(cancelled, TrialEvent.CANCEL))
    _write_result(cancelled)

    cancellation_state = state / f"cancellation-status-{cancelled_id}.json"

    harbor_result = {
        "id": str(uuid4()),
        "n_total_trials": 2,
        "trial_results": [],
    }
    submission = await store.enqueue(
        session,
        harbor_job_config={"jobs": []},
        submitted_by="dev-contributor",
        environment="docker",
    )
    await ingest_job_result(
        session,
        submission.job_id,
        harbor_result,
        _trial_candidates=[],
    )
    cancelled_result = json.loads(
        (output / cancelled.config.trial_name / "result.json").read_text()
    )
    await ingest_trial_result(
        session,
        cancelled_result,
        job_id=submission.job_id,
        _evidence=_TrialEvidence(
            reward_details=_seed_details(),
            reward_details_present=True,
            reward_errors={
                "stale-error": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "stale before cancellation",
                }
            },
        ),
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .where(TrialReward.trial_id == cancelled_id)
        )
        == 2
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialCriterionResult)
            .where(TrialCriterionResult.trial_id == cancelled_id)
        )
        == 1
    )

    summary = await ingest_job_result(
        session,
        submission.job_id,
        harbor_result,
        output_dir=output,
    )
    await plugin.on_job_end(None)

    cancelled_trial = await session.get(Trial, cancelled_id)
    earlier_trial = await session.get(Trial, earlier_id)
    cancelled_rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == cancelled_id)
        )
    )
    cancelled_criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == cancelled_id
            )
        )
    )
    earlier_rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == earlier_id)
        )
    )
    state_is_private = False
    if cancellation_state.exists():
        metadata = cancellation_state.lstat()
        state_is_private = (
            stat.S_ISREG(metadata.st_mode)
            and metadata.st_uid == os.geteuid()
            and metadata.st_nlink == 1
            and stat.S_IMODE(metadata.st_mode) == 0o600
        )
    observed = {
        "verification_hooks": len(job.callbacks(TrialEvent.VERIFICATION_START)),
        "cancellation_hooks": len(job.callbacks(TrialEvent.CANCEL)),
        "end_hooks": len(job.callbacks(TrialEvent.END)),
        "verification_error": verification_error,
        "cancelled_verification_error": cancelled_verification_error,
        "end_error": end_error,
        "cancel_error": cancel_error,
        "cancel_would_retry": (
            job.would_retry(type(cancel_error).__name__) if cancel_error else False
        ),
        "ended": ended,
        "cancellation_state": (
            cancellation_state.read_bytes() if cancellation_state.exists() else None
        ),
        "state_is_private": state_is_private,
        "n_trials": summary.n_trials,
        "quarantined": summary.quarantined,
        "cancelled_authority": (
            {
                key: value
                for key, value in cancelled_trial.harbor_payload.items()
                # Ingest stamps each record's Harbor commit; the rest is authority.
                if key.startswith("_ge_") and key != HARBOR_COMMIT_KEY
            }
            if cancelled_trial is not None
            else None
        ),
        "cancelled_rewards": [
            (row.dimension, row.status, row.value) for row in cancelled_rewards
        ],
        "cancelled_criteria": [row.criterion_id for row in cancelled_criteria],
        "earlier_present": earlier_trial is not None,
        "earlier_authority": (
            {
                key: value
                for key, value in earlier_trial.harbor_payload.items()
                # Ingest stamps each record's Harbor commit; the rest is authority.
                if key.startswith("_ge_") and key != HARBOR_COMMIT_KEY
            }
            if earlier_trial is not None
            else None
        ),
        "earlier_rewards": [(row.dimension, row.value) for row in earlier_rewards],
    }
    assert observed == {
        "verification_hooks": 1,
        "cancellation_hooks": 1,
        "end_hooks": 1,
        "verification_error": None,
        "cancelled_verification_error": None,
        "end_error": None,
        "cancel_error": None,
        "cancel_would_retry": False,
        "ended": [earlier_id],
        "cancellation_state": (b'{"authority":"absent","reason":"trial_cancelled"}\n'),
        "state_is_private": True,
        "n_trials": 2,
        "quarantined": (),
        "cancelled_authority": {
            "_ge_evidence_authority": CANCELLED_AUTHORITY,
            "_ge_evidence_reason": CANCELLED_REASON,
        },
        "cancelled_rewards": [],
        "cancelled_criteria": [],
        "earlier_present": True,
        "earlier_authority": {
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
        "earlier_rewards": [("quality", 0.75)],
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
