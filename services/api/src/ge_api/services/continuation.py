"""Continue-until-budget at launch: the task's default, each agent's kwargs, and the
record a job keeps of both (2026-10-02)."""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ge_api.services.task_storage import task_storage_reachable
from ge_core.bundle import (
    CorruptBundleObject,
    LegacyTarballBundle,
    read_bundle_files,
)
from ge_core.harbor.continuation import (
    TaskContinuation,
    continuation_kwargs,
    task_continuation,
)
from ge_core.layer_manifest import LayerManifestError
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge
from ge_core.task_judge import task_requires_judge

__all__ = [
    "CONTINUATION_CONFIG_KEY",
    "ContinuationPlan",
    "plan_continuation",
    "read_task_continuation",
    "read_task_continuations",
    "read_task_requires_judge",
]

#: The GE-owned `harbor_job_config` key recording the decision; Harbor ignores it.
CONTINUATION_CONFIG_KEY = "continuation"
#: Concurrent task.toml reads per run-group submit, as sandbox admission reads.
_TASK_TOML_READS = 16
_NO_FACTS = TaskContinuation(default=False)


async def _read_task_toml(
    storage: ObjectStorage, archive_digest: str | None
) -> dict[str, Any] | None:
    """Read and parse `task.toml`, returning None on missing/corrupt/oversized bundles
    and raising only `TaskStorageUnreachable` on transient storage outages."""
    if archive_digest is None:
        return None
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, archive_digest, ("task.toml",))
        return tomllib.loads(files["task.toml"].decode("utf-8"))
    except (
        FileNotFoundError,
        LegacyTarballBundle,
        CorruptBundleObject,
        LayerManifestError,
        TooLarge,
        KeyError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ):
        return None


async def read_task_continuation(
    storage: ObjectStorage, archive_digest: str | None
) -> TaskContinuation:
    """The stored task.toml's facts; a missing or unreadable bundle has no default
    (its run fails at launch anyway). A non-boolean declared choice is a ValueError."""
    raw = await _read_task_toml(storage, archive_digest)
    return task_continuation(raw) if raw is not None else _NO_FACTS


async def read_task_requires_judge(
    storage: ObjectStorage, archive_digest: str | None
) -> bool:
    """Whether the stored `task.toml` requires a launch judge, ignoring other keys."""
    raw = await _read_task_toml(storage, archive_digest)
    return task_requires_judge(raw) if raw is not None else False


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
    task: TaskContinuation | None, harnesses: Iterable[str]
) -> ContinuationPlan:
    """The task's own default decides, never the launch; each harness then gets its
    row's kwargs, or is recorded unsupported and launches single-turn."""
    # Review finding declined (2026-11-12): a payer cannot switch continuation off.
    # The owner's rule is that no launch sets it either way; the task's own agent
    # timeout bounds the run, as it bounds a single-turn one.
    facts = task or _NO_FACTS
    if not facts.default:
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
