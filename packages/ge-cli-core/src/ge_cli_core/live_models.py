"""Live step models the worker, the API and `se` share. No `fcntl`: `se` also runs on
Windows, where `ge_core.live_trajectory`, their old home, does not load."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_serializer


class LiveTier(StrEnum):
    """How much structure a harness's live stream carries (414)."""

    INCREMENTAL = "incremental"
    SNAPSHOT = "snapshot"
    RAW = "raw"


class LiveStreamState(StrEnum):
    """A live stream's state, and a projection's."""

    SUPPORTED = "supported"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNSUPPORTED = "unsupported"
    DEGRADED = "degraded"


class LiveTailCursor(BaseModel):
    """Where a tail stopped in its native log."""

    model_config = ConfigDict(extra="forbid")

    source: str
    device: int
    inode: int
    offset: int
    checkpoint_sha256: str
    event_count: int
    generation: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)


class LiveStepBatch(BaseModel):
    """One recoverable preview publication and its native source checkpoint."""

    model_config = ConfigDict(extra="forbid")

    stream_ref: str | None = None
    cursor: LiveTailCursor
    steps: list[dict[str, Any]]
    last_step_id: int
    model_name: str | None = None
    agent_version: str | None = None
    agent_extra: dict[str, str] = Field(default_factory=dict)
    estimated_cost_usd: float | None = None
    total_tokens: int | None = None
    evidence_digests: dict[str, str] = Field(default_factory=dict)
    #: 450: a relay-only boundary marker, never written locally -- no steps of
    #: its own, standing in for a retry that pushed no first batch.
    restart: bool = False

    @model_serializer(mode="wrap")
    def _without_a_false_restart(self, handler: Any) -> Any:
        """Only the boundary carries the key: a reader one release behind
        forbids extra keys and must still stream every ordinary batch (414)."""
        data = handler(self)
        if isinstance(data, dict) and not data.get("restart"):
            data.pop("restart", None)
        return data
