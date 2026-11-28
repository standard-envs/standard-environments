"""Compact image-admission facts and bounded group accounting."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain
from typing import Any

from ge_api.services.jobs import JobSubmissionRefused
from ge_core.harbor.image_sources import MAX_IMAGE_REF_BYTES, ImageWorkBudget

# Code rule 12 incident, 2026-11-20: a full 51-task Multi-step SWE group needs
# 350,269 units (22.9 s of analysis).
MAX_GROUP_IMAGE_WORK = 1_048_576
MAX_GROUP_IMAGE_REFS = 32_768
MAX_GROUP_IMAGE_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ImageAdmissionLimits:
    """Limits for one run group's retained image facts."""

    work: int
    refs: int
    bytes: int


class GroupImageBudget:
    """Bound retained references and analysis work before group aggregation."""

    def __init__(self, limits: ImageAdmissionLimits) -> None:
        """Start an empty group budget."""
        self.limits = limits
        self._work = 0
        self._bytes = 0
        self.refs: set[str] = set()

    @property
    def work(self) -> int:
        """Return the total charged analysis work."""
        return self._work

    @property
    def bytes(self) -> int:
        """Return the total charged reference and candidate bytes."""
        return self._bytes

    def charge_candidates(self, count: int) -> None:
        """Charge candidate bytes before retaining task facts."""
        self._charge_bytes(count)

    def _charge_bytes(self, count: int) -> None:
        """Enforce the shared limit on all charged bytes."""
        self._bytes += count
        if self._bytes > self.limits.bytes:
            raise JobSubmissionRefused("group image reference byte budget exceeded")

    def charge(self, work: int, refs: Iterable[str]) -> None:
        """Charge work and references before retaining them."""
        self._work += work
        if self._work > self.limits.work:
            raise JobSubmissionRefused("group image analysis work budget exceeded")
        for ref in refs:
            if len(ref) > MAX_IMAGE_REF_BYTES:
                raise JobSubmissionRefused("group image reference byte budget exceeded")
            size = len(ref.encode("utf-8"))
            if size > MAX_IMAGE_REF_BYTES:
                raise JobSubmissionRefused("group image reference byte budget exceeded")
            self._charge_bytes(size)
            if ref not in self.refs and len(self.refs) >= self.limits.refs:
                raise JobSubmissionRefused(
                    "group image reference count budget exceeded"
                )
            self.refs.add(ref)

    def charge_task(
        self,
        budget: ImageWorkBudget,
        *,
        previous_work: int = 0,
        previous_bytes: int = 0,
        refs: Iterable[str] = (),
    ) -> None:
        """Charge only a task's newly consumed work and candidate bytes."""
        self.charge_candidates(budget.candidate_bytes - previous_bytes)
        self.charge(budget.work - previous_work, refs)


@dataclass(frozen=True, slots=True)
class DockerImageFacts:
    """The compact image facts a Docker task needs after its view closes."""

    refs: tuple[str, ...]
    pinned: tuple[str, ...]
    approved: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class GroupFacts:
    """Immutable admission sources, approved images, references, and runtime facts."""

    source_build: bool
    approved: dict[str, str] | None
    refs: list[str]
    runtime: tuple[str | None, bool | None, list[str] | None]
    gpus: dict[str, Any]
    #: Why one phase cannot place its steps' verifiers; applied when it grades in place.
    step_verifiers: list[str]
    image_work: int = 0
    image_bytes: int = 0
    source_refs: tuple[str, ...] = ()
    host_kernel_min: object = None


def docker_frozen_new_references(
    facts: DockerImageFacts, frozen: dict[str, Any]
) -> Iterable[str]:
    """Yield mapped references not already charged by task inspection."""
    images = frozen.get("images", {})
    source_images = frozen.get("source_build_images", {})
    seen = set(
        chain(
            facts.refs,
            facts.pinned,
            (facts.approved or {}),
            (facts.approved or {}).values(),
        )
    )
    return (
        ref
        for ref in chain(images, images.values(), source_images, source_images.values())
        if ref not in seen
    )
