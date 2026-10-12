"""Continue-until-budget at launch: the task's default, each agent's kwargs, and the
record a job keeps of both (2026-10-02)."""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ge_api.services.task_storage import task_storage_reachable
from ge_core.bundle import LegacyTarballBundle, read_bundle_files
from ge_core.harbor.continuation import (
    TaskContinuation,
    continuation_kwargs,
    task_continuation,
)
from ge_core.ports.storage import ObjectStorage

__all__ = [
    "CONTINUATION_CONFIG_KEY",
    "ContinuationPlan",
    "plan_continuation",
    "read_task_continuation",
    "read_task_continuations",
    "workspace_continuation_default",
]

#: The GE-owned `harbor_job_config` key recording the decision; Harbor ignores it.
CONTINUATION_CONFIG_KEY = "continuation"
#: Concurrent task.toml reads per run-group submit, as sandbox admission reads.
_TASK_TOML_READS = 16
_NO_FACTS = TaskContinuation(default=False)


async def read_task_continuation(
    storage: ObjectStorage, archive_digest: str | None
) -> TaskContinuation:
    """The stored task.toml's facts; a missing or unreadable bundle has no default
    (its run fails at launch anyway). A non-boolean declared choice is a ValueError."""
    if archive_digest is None:
        return _NO_FACTS
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, archive_digest, ("task.toml",))
        raw = tomllib.loads(files["task.toml"].decode("utf-8"))
    except (
        FileNotFoundError,
        LegacyTarballBundle,
        KeyError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ):
        return _NO_FACTS
    return task_continuation(raw)


async def read_task_continuations(
    storage: ObjectStorage, archive_digests: Iterable[str | None]
) -> dict[str | None, TaskContinuation]:
    """`read_task_continuation` for many bundles, a bounded number at a time."""
    gate = asyncio.Semaphore(_TASK_TOML_READS)

    async def one(digest: str | None) -> tuple[str | None, TaskContinuation]:
        """One bundle's facts under the shared read gate."""
        async with gate:
            return digest, await read_task_continuation(storage, digest)

    return dict(await asyncio.gather(*(one(d) for d in dict.fromkeys(archive_digests))))


def workspace_continuation_default(task_toml: str) -> bool | None:
    """The launch toggle's default, or None when the task.toml is invalid."""
    try:
        return task_continuation(tomllib.loads(task_toml)).default
    except (tomllib.TOMLDecodeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class ContinuationPlan:
    """Whether a launch continues, and which harnesses get kwargs or cannot."""

    requested: bool
    kwargs: Mapping[str, Mapping[str, int | str]] = field(default_factory=dict)
    unsupported: tuple[str, ...] = ()

    def record(self) -> dict[str, Any] | None:
        """The job config's record; absent means the run is single-turn."""
        if not self.requested:
            return None
        return {
            "requested": True,
            "applied": sorted(self.kwargs),
            "unsupported": list(self.unsupported),
        }


def plan_continuation(
    task: TaskContinuation | None, requested: bool | None, harnesses: Iterable[str]
) -> ContinuationPlan:
    """An explicit choice wins over the task's default; each harness then gets its
    row's kwargs, or is recorded unsupported and launches single-turn."""
    facts = task or _NO_FACTS
    if not (facts.default if requested is None else requested):
        return ContinuationPlan(requested=False)
    kwargs: dict[str, Mapping[str, int | str]] = {}
    unsupported: list[str] = []
    for harness in dict.fromkeys(harnesses):
        mapped = continuation_kwargs(harness, facts)
        if mapped is None:
            unsupported.append(harness)
        else:
            kwargs[harness] = mapped
    return ContinuationPlan(True, kwargs, tuple(unsupported))
