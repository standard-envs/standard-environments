"""Fakes the trial-stream test files share: a session answering by column, and the
job, trial and tree builders."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services import trial_stream
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    LOCAL_SHIP_LANES,
)
from ge_api.services.trial_stream import (
    ResolvedTrialStream,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    AttemptFailure,
)
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    make_stream_ref,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

VIEWER = Principal(user_id="viewer", role=Role.CONTRIBUTOR)


TRIAL = "widget__abc1234"


#: The reads of an access check that stop nothing: no unreadable trial, no draft run.
CLEAR = {
    "trials.trial_id": None,
    "validity_gate_runs.draft_revision_id": None,
    "draft_quality_check_runs.revision_id": None,
}


def _job(*, owner: str = "owner", private: bool = False) -> JobSubmission:
    """A job submitted by *owner*, owner-only when *private*."""
    return JobSubmission(
        job_id=uuid4(),
        submitted_by=owner,
        task_id=uuid4(),
        harbor_job_config={"owner_only": True} if private else {},
    )


def _meta(job_id: UUID | None = None) -> LiveStreamMeta:
    """The meta a running agent VM pushed for `TRIAL`."""
    return LiveStreamMeta(
        stream_ref=make_stream_ref(job_id or uuid4(), TRIAL),
        trial_name=TRIAL,
        agent_name="codex",
        state=LiveStreamState.RUNNING,
    )


def _resolved(job_id: UUID | None = None, **fields: Any) -> ResolvedTrialStream:
    """A resolved stream of one job, `fields` overriding the defaults."""
    job_id = job_id or uuid4()
    return ResolvedTrialStream(
        **{
            "trial_dir": None,
            "meta": _meta(job_id),
            "job_id": job_id,
            "draft_id": None,
            "task_id": None,
            **fields,
        }
    )


REMOTE_LANE = min(REMOTE_PHASE_LANES)


LOCAL_LANE = min(LOCAL_SHIP_LANES)


#: What each finished job status streams as, once nothing live is left.
FINISHES = [
    (RunStatus.SUCCEEDED, LiveStreamState.COMPLETE),
    (RunStatus.FAILED, LiveStreamState.FAILED),
    (RunStatus.CANCELLED, LiveStreamState.CANCELLED),
]


def _trial(**fields: Any) -> Trial:
    """A trial named `TRIAL`, `fields` overriding the defaults."""
    return Trial(
        **{
            "trial_id": uuid4(),
            "trial_name": TRIAL,
            "submitted_by": "owner",
            "agent_name": "codex",
            **fields,
        }
    )


def _attempt(
    owner: str = "owner", outcome: str = "failed", failure: Any = None
) -> Trial:
    """A trial whose harbor payload records an attempt *outcome* and *failure*."""
    payload: dict[str, Any] = {ATTEMPT_OUTCOME_KEY: outcome}
    if failure is not None:
        payload[ATTEMPT_FAILURE_KEY] = failure
    return _trial(submitted_by=owner, harbor_payload=payload)


def _failure(code: str = "oom", message: str | None = "disk") -> dict[str, Any]:
    """A stored agent failure as production writes it: `AttemptFailure.projection()`."""
    return AttemptFailure("agent", code, message, False).projection()


#: What a viewer who does not own the trial sees of `_failure()`: all but the message.
UNOWNED_FAILURE = {"phase": "agent", "code": "oom", "retryable": False}


def _stored_job(
    *, status: RunStatus = RunStatus.RUNNING, lane: str = REMOTE_LANE
) -> JobSubmission:
    """The viewer's job on *lane*, with an output folder."""
    job = _job(owner=VIEWER.user_id)
    job.status, job.environment, job.output_dir = status, lane, "out"
    return job


def _store() -> Any:
    """A bucket client that can only be closed."""
    return SimpleNamespace(close=AsyncMock())


def _opener(store: Any) -> Any:
    """A relay-store opener that has a bucket only for the live relay phase."""

    async def opener(job: Any, phase: str) -> Any:
        """The *store* for the live phase, else no bucket."""
        return store if phase == LIVE_RELAY_PHASE else None

    return opener


def _reader_answering(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    """Make relay readers answer `meta` with *answer*, raising it if it is an error."""
    raised = answer if isinstance(answer, BaseException) else None
    reader = SimpleNamespace(meta=AsyncMock(return_value=answer, side_effect=raised))

    def reader_for(store: Any, *, job_id: Any, phase: str) -> Any:
        """The reader, only for the live relay phase."""
        assert phase == LIVE_RELAY_PHASE
        return reader

    monkeypatch.setattr(trial_stream, "LiveRelayReader", reader_for)


def _stored_tree(
    monkeypatch: pytest.MonkeyPatch,
    *,
    meta: LiveStreamMeta | bytes | None,
    steps: bytes | None = None,
    opens_for: tuple[UUID, str, str],
) -> Any:
    """A stored tree that opens only for the trial id, name and agent in *opens_for*."""
    artifacts = SimpleNamespace(aclose=AsyncMock(), opens=0)
    controls = {
        "meta.json": meta.model_dump_json().encode()
        if isinstance(meta, LiveStreamMeta)
        else meta,
        "steps.jsonl": steps,
    }

    async def opened(
        located: Any,
        *,
        trial_id: UUID,
        trial_name: str,
        agent_name: str,
        before_io: Any,
    ) -> Any:
        """The artifacts, only for the trial the stream names."""
        if (trial_id, trial_name, agent_name) != opens_for or before_io is None:
            return None
        artifacts.opens += 1
        return artifacts

    monkeypatch.setattr(trial_stream, "open_job_trial", opened)
    monkeypatch.setattr(
        trial_stream, "read_live_control", lambda _, name: controls[name]
    )
    return artifacts


LOCATED: Any = SimpleNamespace(local=None)


STEPS = b'{"step_id":1,"text":"a"}\n{"step_id":2,"text":"b"}\n'
