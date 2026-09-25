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
    phase: Phase
    not_before: datetime | None = None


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
class DispatcherInput:
    #: Fallback pass interval when no `wake` arrives.
    pass_seconds: float = 30.0
    heartbeat_seconds: float = 120.0


__all__ = ["DispatcherInput", "JobInput", "JobState", "JobStep", "Phase"]
