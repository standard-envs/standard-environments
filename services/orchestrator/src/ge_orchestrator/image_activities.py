"""Activities behind `DatasetImagesWorkflow`; the build host is reached over ssh."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import PurePosixPath

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.db.session import session_scope
from ge_api.services.dataset_images import (
    DatasetImagePublisher,
    HeartbeatingShell,
    ImagePublishError,
    LocalShell,
    Shell,
    SshShell,
    batch_registry,
    current_mapping,
    dataset_dir_for,
    dataset_image_references,
    image_liveness_strict,
)
from ge_api.settings import ApiSettings, get_api_settings
from ge_core.adapters.factory import build_object_storage
from ge_core.config import Settings, get_settings

from .image_workflow import (
    DatasetImagesInput,
    ImageInventory,
    ImageLivenessInput,
    ImagePublished,
    ImagePublishRequest,
)

_NON_RETRYABLE = frozenset(
    {
        "image_wrong_arch",
        "image_unbuildable",
        "image_build_failed",
        "registry_ref_invalid",
        "image_registry_unset",
        "image_registry_runner_scope",
        "catalog_path_forbidden",
        "catalog_dataset_ambiguous",
        "source_image_invalid",
        "bundle_inventory_too_large",
        "image_digest_mismatch",
    }
)


def _application_error(exc: ImagePublishError) -> ApplicationError:
    return ApplicationError(
        exc.detail, type=exc.code, non_retryable=exc.code in _NON_RETRYABLE
    )


class ImageActivities:
    """Run image inventory and publication activities for the orchestrator."""

    def __init__(
        self,
        settings: ApiSettings | None = None,
        core: Settings | None = None,
        *,
        build_shell: Shell | None = None,
    ) -> None:
        self._settings = settings or get_api_settings()
        self._core = core or get_settings()
        host = self._settings.image_build_host
        self._shell: Shell = build_shell or (SshShell(host) if host else LocalShell())
        self._build_lock = asyncio.Lock()

    def _publisher(self) -> DatasetImagePublisher:
        return DatasetImagePublisher(
            registry=batch_registry(self._settings, self._core),
            catalog_root=PurePosixPath(self._settings.dataset_catalog_root),
            build_shell=HeartbeatingShell(self._shell, activity.heartbeat),
        )

    @activity.defn(name="dataset_images_inventory")
    async def inventory(self, request: DatasetImagesInput) -> ImageInventory:
        storage = build_object_storage(self._core)
        try:
            async with session_scope(self._settings) as session:
                dataset_dir = await dataset_dir_for(session, request.dataset)
                references = await dataset_image_references(
                    session,
                    storage,
                    dataset=request.dataset,
                    dataset_dir=dataset_dir,
                    catalog_root=PurePosixPath(self._settings.dataset_catalog_root),
                    build_shell=self._shell,
                    bundle_root=self._core.bundle_root,
                    heartbeat=activity.heartbeat,
                )
                mapping = await current_mapping(session, references)
            # The DB connection is released before the slow registry sweep so a
            # dozens x 120s probe cannot hold a pool slot for the whole activity
            # and starve concurrent publish activities (179; PR 230 review).
            if mapping:
                # Drop rows the registry lost, so a deleted image is
                # republished, not skipped. Strict + heartbeating: a registry
                # error retries the inventory, long sequential probes keep the
                # activity alive.
                dead = await image_liveness_strict(
                    self._publisher(), activity.heartbeat
                )(set(mapping.values()))
                mapping = {ref: tgt for ref, tgt in mapping.items() if tgt not in dead}
        except ImagePublishError as exc:
            raise _application_error(exc) from exc
        if not references:
            raise ApplicationError(
                f"{request.dataset}: no images named by portfolio.toml or stored tasks",
                type="dataset_images_none",
                non_retryable=True,
            )
        return ImageInventory(
            dataset_dir=dataset_dir,
            references=references,
            mapped=[r for r in references if r in mapping],
            mapped_to=mapping,
        )

    @activity.defn(name="dataset_image_publish")
    async def publish(self, request: ImagePublishRequest) -> ImagePublished:
        """Publish one image while preserving nonretryable refusal codes."""
        publisher = self._publisher()
        held = False
        try:
            await self._acquire_build_slot(request.reference)
            held = True
            async with session_scope(self._settings) as session:
                mapped = await current_mapping(session, [request.reference])
                plan = await publisher.plan(
                    request.reference,
                    request.dataset_dir,
                    dataset=request.dataset,
                    session=session,
                    mapped=mapped,
                    force=request.force,
                )
                activity.heartbeat(f"{plan.action} {request.reference}")
                outcome = await publisher.apply(
                    plan, session, heartbeat=activity.heartbeat
                )
        except ImagePublishError as exc:
            raise _application_error(exc) from exc
        finally:
            if held:
                self._build_lock.release()
        return ImagePublished(outcome.reference, outcome.action, outcome.mapped)

    @activity.defn(name="image_liveness")
    async def liveness(self, request: ImageLivenessInput) -> list[str]:
        """The references the registry affirmatively lacks; any error reaches the
        caller, which fails open."""
        try:
            publisher = DatasetImagePublisher(
                registry=batch_registry(self._settings, self._core),
                catalog_root=PurePosixPath(self._settings.dataset_catalog_root),
                build_shell=self._shell,
                registry_shell=self._shell,
                # The workflow cuts this probe off at 30 s: one capped lookup, no retry.
                lookup_attempts=1,
            )
            dead = await image_liveness_strict(publisher)(set(request.references))
        except ImagePublishError as exc:
            raise ApplicationError(
                exc.detail, type=exc.code, non_retryable=True
            ) from exc
        return sorted(dead)

    async def _acquire_build_slot(self, reference: str, *, poll: float = 30) -> None:
        """One image at a time on the build host; waiters keep heartbeating."""
        while True:
            try:
                await asyncio.wait_for(self._build_lock.acquire(), timeout=poll)
                return
            except TimeoutError:
                activity.heartbeat(f"waiting for the build host: {reference}")

    def all(self) -> list[Callable[..., object]]:
        return [self.inventory, self.publish, self.liveness]


__all__ = ["ImageActivities"]
