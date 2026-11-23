"""Workflow payloads: identities and non-secret facts, never credential material."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class Phase(StrEnum):
    #: Terminal status recorded; only post-terminal cleanup remains.
    DONE = "done"
    CANCEL = "cancel"
    #: Harbor finished; collect, ingest and gate remain.
    TERMINALIZE = "terminalize"
    POLL = "poll"
    #: A RUNNING reservation with no handle: launch it, or recover it.
    LAUNCH = "launch"
    #: PENDING until `not_before` (a retry backoff or a scheduled replacement).
    WAIT = "wait"
    #: PENDING behind an image publish or a registry preflight.
    PREPARE = "prepare"
    #: PENDING, waiting for the dispatcher to admit it.
    ADMIT = "admit"


@dataclass(frozen=True)
class JobState:
    """What `job_state` read from the row: the phase to run next and when."""

    phase: Phase
    not_before: datetime | None = None
    #: Where `job_terminalize` runs; None keeps it on the workflow's queue.
    finish_queue: str | None = None


@dataclass(frozen=True)
class JobInput:
    job_id: str
    #: Pause between retries of a step that made no progress.
    retry_seconds: float = 30.0
    #: The phase before a continue-as-new, so an admission is not forgotten.
    last_phase: Phase | None = None
    #: Long steps unheard this long are retried on another worker.
    heartbeat_seconds: float = 120.0


@dataclass(frozen=True)
class JobStep:
    job_id: str
    #: The chain's first run id: every row write is fenced on it.
    run_id: str


@dataclass(frozen=True)
class JobLook:
    """The owner's next due time for its row: its `available_at`, a delay, or none."""

    job_id: str
    run_id: str
    after_seconds: float | None = None
    #: Due at the row's own `available_at` (a backoff), read when the look is armed.
    until_available: bool = False


@dataclass(frozen=True)
class AwaiterOutcome:
    """How one build run ended: "ready" with its digest, "restart" or "failed" with
    the attempt's error."""

    verdict: str
    detail: str | None = None


@dataclass(frozen=True)
class AwaiterInput:
    """The shared build an awaiter waits on, and the run it waits for."""

    workflow_id: str
    kind: str
    run_id: str | None = None
    heartbeat_seconds: float = 120.0
    outcome: AwaiterOutcome | None = None


@dataclass(frozen=True)
class DispatcherInput:
    #: Fallback pass interval of a run from before `reconcile-wake-v1`.
    pass_seconds: float = 30.0
    heartbeat_seconds: float = 120.0


@dataclass(frozen=True)
class ReconcileRow:
    """One registry row: its id, how many ticks apart it runs, and its method."""

    row_id: str
    every_ticks: int
    method: str


@dataclass(frozen=True)
class ReconcileInput:
    """What a deployment's one reconcile loop runs on: its tick, registry and state."""

    tick_seconds: float
    deployment: str
    rows: list[ReconcileRow]
    heartbeat_seconds: float = 120.0
    #: The dispatcher a due tick signals with `wake`, every `wake_every_ticks`.
    dispatcher_id: str = ""
    wake_every_ticks: int = 3
    #: 2026-11-20: a reconcile run deadlocked at event 1577, so one run is 40
    #: ticks. A running loop adopts a lower count on its next tick.
    #: Ticks one run loops before it continues as new, which bounds its history.
    # Review finding shown invalid: the date stays beside this cap. The rule that
    # a limit names its incident wants this 2026-11-20 TMPRL1101 history and the
    # 2026-11-23 cut from 180. The architecture note keeps the 560-event tradeoff.
    #: Lowered from 180 on 2026-11-23, after the 2026-11-20 TMPRL1101 history incident.
    iterations_per_run: int = 40
    #: When the last tick ran; carried over a continue-as-new so no period is skipped.
    last_at: datetime | None = None


__all__ = [
    "AwaiterInput",
    "AwaiterOutcome",
    "DispatcherInput",
    "JobInput",
    "JobLook",
    "JobState",
    "JobStep",
    "Phase",
    "ReconcileInput",
    "ReconcileRow",
]
