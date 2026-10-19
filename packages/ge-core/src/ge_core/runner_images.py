"""Provider-scoped runner image identities and verification."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable, Hashable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from uuid import UUID

from ge_core.gcp_batch.registry import ImageResolver
from ge_core.lanes import LANES, RUNNER_IMAGE_LANES
from ge_core.plugins.registry import task_creation_plugins
from ge_core.runner_contract import (
    CheckoutSourceUnavailable,
    _requirements_ingredient,
    checkout_snapshot,
    describe_export_failure,
    hosted_metadata,
    image_contract_digest,
    pinned_contract,
    repo_root,
    worker_runner_contract_digest,
)

if TYPE_CHECKING:
    from ge_core.ports.runner import JobRunner


@runtime_checkable
class RunnerImagePreparation(Protocol):
    """A VM runner can inspect, select and launch a job-local immutable image."""

    @property
    def runner_image_reference(self) -> str:
        """Return the operator-configured repository reference."""
        ...

    def runner_image_request(self, provider: str) -> RunnerImageRequest:
        """Freeze the current provider, repository, contract and signing authority."""
        ...

    async def inspect_runner_image(
        self, reference: str | None = None
    ) -> tuple[list[str], str | None]:
        """Read fresh compatibility evidence for a configured or pinned reference."""
        ...

    def for_runner_image(self, reference: str) -> JobRunner:
        """Return a job-local adapter pinned to the verified image."""
        ...

    def select_runner_image(self, reference: str) -> None:
        """Capture image selection only in the current phase-launch task."""
        ...


@runtime_checkable
class RunnerImageProfiles(RunnerImagePreparation, Protocol):
    """A phase runner keeps selected image authority separate within one VM lane."""

    @property
    def runner_image_policy_key(self) -> str:
        """Return the current phase's selected-policy namespace."""
        ...

    @property
    def runner_image_probe_key(self) -> Hashable:
        """Share queued probes across copies of this configured phase adapter."""
        ...

    def runner_image_profiles(self) -> Mapping[str, RunnerImagePreparation]:
        """Expose each configured phase to the deployment's control holder."""
        ...

    def for_preparation(
        self, external_ref: str | None, config: dict[str, Any]
    ) -> JobRunner:
        """Select the durable phase or the frozen initial request."""
        ...

    def for_runner_image_admission(
        self, admit: Callable[[UUID, str, str], Awaitable[None]]
    ) -> JobRunner:
        """Fence the actual phase image immediately before provider allocation."""
        ...


def runner_image_policy_keys() -> frozenset[str]:
    """Read policy namespaces from the lane and creation registries."""
    return RUNNER_IMAGE_LANES | frozenset(
        plugin.image_policy_key(phase)
        for plugin in task_creation_plugins()
        for phase, _ in plugin.runner_images
    )


def runner_policy_key(runner: RunnerImagePreparation, environment: str) -> str:
    """Ordinary lanes retain their key; phase adapters name their own selection."""
    return (
        runner.runner_image_policy_key
        if isinstance(runner, RunnerImageProfiles)
        else environment
    )


RUNNER_MODULES = {
    spec.environment.value: spec.runner_module
    for spec in LANES.values()
    if spec.runner_module is not None
} | {
    plugin.plugin_id: plugin.runner_module
    for plugin in task_creation_plugins()
    if plugin.runner_module is not None
}
RUNNER_PREPARATION_DEADLINE = timedelta(minutes=45)
PublicationVerifier = Callable[[str, str, str, str], Awaitable[bool]]
PROBE_REASONS = tuple(f"{provider}_probe_failed:" for provider in RUNNER_MODULES)
_LAUNCH_PREPARATION: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "runner_launch_preparation", default=None
)

_PREPARATION_CHECKPOINT: ContextVar[Callable[[str, bool], Awaitable[None]] | None] = (
    ContextVar("runner_preparation_checkpoint", default=None)
)

REPAIRABLE_REASONS = (
    "runner_image_behind_contract:",
    "runner_image_wrong_provider:",
    "runner_image_missing:",
    "runner_image_unverified:",
)


@dataclass(frozen=True)
class RunnerPreparationSlot:
    """Provider-owned facts about an idle phase's durable VM slot."""

    idle: bool
    acquired_at: datetime | None


@runtime_checkable
class RunnerPhaseCapacity(Protocol):
    """An adapter that can durably reacquire a phase's vacated VM slot."""

    def inspect_preparation_slot(self, external_ref: str) -> RunnerPreparationSlot:
        """Describe the active phase without changing its provider handle."""
        ...

    def claim_preparation_slot(self, external_ref: str, acquired_at: datetime) -> str:
        """Serialize a slot claim without changing provider timing or allocation."""
        ...

    async def restore_preparation_slot(self, external_ref: str) -> None:
        """Carry the worker's committed claim through job-local placement copies."""
        ...


class RunnerPreparationFailed(ValueError):
    """A bounded build failed permanently; waiting cannot recover it."""


class RunnerPreparationPending(Exception):
    """A new phase waits without interrupting observation of its predecessor."""


@contextmanager
def runner_launch_preparation(
    prepare: Callable[[], Awaitable[None]],
    *,
    checkpoint: Callable[[str, bool], Awaitable[None]] | None = None,
) -> Iterator[None]:
    """Bind preparation only to new phase launches in this status invocation."""
    token = _LAUNCH_PREPARATION.set(prepare)
    checkpoint_token = _PREPARATION_CHECKPOINT.set(checkpoint)
    try:
        yield
    finally:
        _LAUNCH_PREPARATION.reset(token)
        _PREPARATION_CHECKPOINT.reset(checkpoint_token)


async def prepare_before_launch() -> None:
    """Adapters call this before allocating capacity for a new phase."""
    prepare = _LAUNCH_PREPARATION.get()
    if prepare is not None:
        await prepare()


async def checkpoint_runner_preparation(external_ref: str, *, preparing: bool) -> None:
    """Commit a phase hold or resumed clock before local persistence and allocation."""
    checkpoint = _PREPARATION_CHECKPOINT.get()
    if checkpoint is not None:
        await checkpoint(external_ref, preparing)


def expected_entrypoint(provider: str) -> list[str]:
    """The provider registry selects the common bootstrap invocation."""
    return ["python", "/opt/ge/runner_bootstrap.py", RUNNER_MODULES[provider]]


def probe_failed(reasons: list[str]) -> bool:
    """Only probe faults and image refusals can share a transient hold."""
    return any(reason.startswith(PROBE_REASONS) for reason in reasons) and all(
        reason.startswith(PROBE_REASONS + REPAIRABLE_REASONS) for reason in reasons
    )


def repository_of(reference: str) -> str:
    """Discard a reference's tag or digest, preserving registry ports."""
    repository = reference.split("@", 1)[0]
    if ":" in repository.rsplit("/", 1)[-1]:
        repository = repository.rsplit(":", 1)[0]
    return repository


def configured_references(provider: str, settings: Any) -> tuple[str, ...]:
    """Authorize build destinations from the provider's registered operator settings."""
    plugin = next((p for p in task_creation_plugins() if p.plugin_id == provider), None)
    if plugin is not None:
        return plugin.image_references(settings)
    reference = getattr(getattr(settings, provider, None), "runner_image", None)
    return (reference,) if reference else ()


@dataclass(frozen=True)
class RunnerImageRequest:
    """Non-secret build facts frozen by the requesting worker."""

    provider: str
    repository: str
    contract: str
    source_commit: str
    authority: str = ""
    admission_expires_at: int = 0
    admission_signature: str = ""

    def __post_init__(self) -> None:
        """Refuse arguments that cannot name an internal committed build."""
        if self.provider not in RUNNER_MODULES or not re.fullmatch(
            r"[0-9a-f]{16}", self.contract
        ):
            raise ValueError("invalid runner provider or contract")
        if self.authority and not re.fullmatch(r"[0-9a-f]{64}", self.authority):
            raise ValueError("invalid runner publication authority")
        if not re.fullmatch(r"[0-9a-f]{40}", self.source_commit):
            raise ValueError("runner source must be a committed revision")
        if not re.fullmatch(r"[a-zA-Z0-9.:_-]+/[a-zA-Z0-9/._-]+", self.repository):
            raise ValueError("invalid runner repository")

    @property
    def tag(self) -> str:
        """A contract tag never replaces another branch's image."""
        return f"{self.repository}:toolchain-{self.contract}-{self.provider}"

    @property
    def workflow_id(self) -> str:
        """Code-only commits share the same preparation workflow."""
        key = hashlib.sha256(self.repository.encode()).hexdigest()[:16]
        return f"runner-image/v2/{self.authority}/{key}/{self.provider}/{self.contract}"

    @property
    def publication_workflow_id(self) -> str:
        """A live receipt outlasts completed execution-history retention."""
        return self.workflow_id.replace("runner-image/", "runner-publication/", 1)


@dataclass(frozen=True)
class RunnerImagePublication:
    """Signed build facts retained by Temporal without making it the trust root."""

    request: RunnerImageRequest
    digest: str
    version: int = 2
    signature: str = ""

    def __post_init__(self) -> None:
        """Bind provenance to one immutable image and its committed build facts."""
        if (
            type(self.version) is not int
            or self.version != 2
            or not re.fullmatch(
                re.escape(self.request.repository) + r"@sha256:[0-9a-f]{64}",
                self.digest,
            )
        ):
            raise ValueError("invalid runner publication receipt")


def publication_from(value: Any) -> RunnerImagePublication | None:
    """Parse v2 build facts; callers must still verify their signature."""
    if isinstance(value, RunnerImagePublication):
        return value
    if not isinstance(value, dict) or set(value) != {
        "request",
        "digest",
        "version",
        "signature",
    }:
        return None
    try:
        return RunnerImagePublication(
            RunnerImageRequest(**value["request"]),
            value["digest"],
            value["version"],
            value["signature"],
        )
    except (TypeError, ValueError):
        return None


def build_request(provider: str, reference: str) -> RunnerImageRequest:
    """Use hosted metadata or this checkout's committed source identity."""
    from ge_core.runner_publications import (
        RunnerPublicationConfigurationError,
        public_key,
        publication_authority,
    )

    metadata = hosted_metadata()
    root = repo_root()
    source = metadata.get("source_commit")
    contract = pinned_contract()
    if not source and root is not None:
        try:
            source, read = checkout_snapshot(root)
        except CheckoutSourceUnavailable as exc:
            raise RunnerPublicationConfigurationError(
                f"runner source metadata is unavailable: {exc}"
            ) from exc
        contract = contract or read
    elif not contract:
        contract = worker_runner_contract_digest()
    if not contract and root is not None and "contract" not in metadata:
        try:
            _requirements_ingredient()
        except Exception as exc:  # noqa: BLE001 - the cause is the message
            cause = describe_export_failure(exc)
            raise RunnerPublicationConfigurationError(
                f"runner toolchain metadata is unavailable: {cause}"
            ) from exc
    if not source or not contract:
        raise RunnerPublicationConfigurationError(
            "runner source or toolchain metadata is unavailable"
        )

    return RunnerImageRequest(
        provider,
        repository_of(reference),
        contract,
        source,
        publication_authority(public_key()),
    )


def verify_image(request: RunnerImageRequest, image: dict[str, Any]) -> None:
    """Only the requested linux/amd64 bootstrap can release a build wait."""
    config = image.get("config") or {}
    if image.get("architecture") != "amd64" or image.get("os") != "linux":
        raise ValueError("runner image has the wrong architecture")
    if image_contract_digest(config.get("Labels") or {}) != request.contract:
        raise ValueError("runner image has the wrong contract")
    expected = expected_entrypoint(request.provider)
    if config.get("Entrypoint") != expected:
        raise ValueError("runner image has the wrong provider entrypoint")


def repairable(reasons: list[str]) -> bool:
    """A repairable lane has no unrelated configuration refusal."""
    return bool(reasons) and all(
        reason.startswith(REPAIRABLE_REASONS) for reason in reasons
    )


async def compatible_publication(
    images: ImageResolver | None,
    reference: str,
    provider: str,
    *,
    contract: str | None = None,
    publication_verifier: PublicationVerifier | None = None,
    refresh: bool = False,
) -> str | None:
    """Look up a contract publication without starting any workflow."""
    from ge_core.gcp_batch.registry import ImageMissingError, ImageResolveError

    fresh = getattr(images, "fresh_digest_for", None)
    if refresh and fresh is None:
        raise ImageResolveError("runner image fresh resolution unavailable")
    contract = contract or await asyncio.to_thread(worker_runner_contract_digest)
    if (
        not contract
        or images is None
        or not hasattr(images, "labels_for")
        or not hasattr(images, "entrypoint_for")
    ):
        return None
    tag = f"{repository_of(reference)}:toolchain-{contract}-{provider}"
    try:
        if refresh:
            assert fresh is not None
            resolve = fresh
        else:
            resolve = images.digest_for
        digest = await resolve(tag)
        if refresh:
            digest = await resolve(digest)
        labels = await images.labels_for(digest)
        entrypoint = await images.entrypoint_for(digest)
    except ImageMissingError:
        return None
    except (ImageResolveError, ValueError):
        if refresh:
            raise
        return None
    if image_contract_digest(labels) != contract:
        return None
    if entrypoint != expected_entrypoint(provider):
        return None
    if publication_verifier is None or not await publication_verifier(
        provider, repository_of(reference), contract, digest
    ):
        return None
    return digest


async def provider_reason(
    images: ImageResolver, reference: str, provider: str, *, refresh: bool = False
) -> str | None:
    """Require the exact bootstrap command whenever entrypoint metadata is readable."""
    from ge_core.gcp_batch.registry import ImageMissingError, ImageResolveError

    try:
        entrypoint = await images.entrypoint_for(reference)
    except ImageMissingError:
        if refresh:
            return f"runner_image_missing: {reference}"
        return None
    except ImageResolveError:
        if refresh:
            raise
        return None
    expected = expected_entrypoint(provider)
    if entrypoint != expected:
        return (
            f"runner_image_wrong_provider: {reference} entrypoint {entrypoint!r} "
            f"differs from {expected!r}"
        )
    return None
