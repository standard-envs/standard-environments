"""Task-specific native admission from deployment profiles and stored task bytes."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import materialise_bundle
from ge_core.harbor.custom_agents import (
    assert_api_agents_admitted,
    custom_agent_binding,
)
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.native_admission import (
    NATIVE_RECEIPT_KEY,
    admit_native_agents,
    validate_frozen_native_agents,
)
from ge_core.harbor.native_launch import (
    NativeLaunchProfile,
    NativeLaunchRefused,
    load_native_launch_registry,
)
from ge_core.harbor.native_task import native_task_images, native_task_images_from_files
from ge_core.layer_manifest import decode_layer_manifest, digest_bytes
from ge_core.ports.gateway_route import GatewayProtocol, GatewayRouteLifecycle
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    FreshnessRequirement,
    ModelTarget,
)
from ge_core.ports.storage import ObjectStorage

_CONTROL_FILES = frozenset(
    {
        "task.toml",
        "environment/docker-compose.yaml",
        "environment/docker-compose.yml",
        "tests/docker-compose.yaml",
        "tests/docker-compose.yml",
    }
)
_MAX_CONTROL = 1024 * 1024
_MAX_MANIFEST = 8 * 1024 * 1024


async def native_images_from_storage(
    storage: ObjectStorage,
    task_digest: str,
    bundle_root: Path,
) -> tuple[tuple[str, str], ...]:
    """Read only bounded CAS controls for layered tasks; preserve legacy archives."""
    try:
        if await storage.get_prefix(task_digest, 1) != b"{":
            root = await materialise_bundle(storage, task_digest, bundle_root)
            return await asyncio.to_thread(native_task_images, root)
        payload = await storage.get_prefix(task_digest, _MAX_MANIFEST + 1)
        if len(payload) > _MAX_MANIFEST or digest_bytes(payload) != task_digest:
            raise NativeLaunchRefused("native task manifest digest or size differs")
        entries = decode_layer_manifest(payload)
        files = {}
        for entry in entries:
            if entry.path not in _CONTROL_FILES:
                continue
            if (
                entry.directory
                or entry.digest is None
                or entry.size is None
                or entry.size > _MAX_CONTROL
            ):
                raise NativeLaunchRefused("native task control is not a bounded file")
            content = await storage.get_prefix(entry.digest, _MAX_CONTROL + 1)
            if len(content) != entry.size or digest_bytes(content) != entry.digest:
                raise NativeLaunchRefused("native task control digest or size differs")
            files[entry.path] = content
        return native_task_images_from_files(files)
    except (OSError, ValueError) as exc:
        raise NativeLaunchRefused(f"stored native task refused: {exc}") from exc


@dataclass(frozen=True)
class NativeTaskAdmission:
    storage: ObjectStorage
    bundle_root: Path
    registry_path: Path
    gateway_registry: HarnessRegistryView
    catalogs: ModelCatalogService | None = None

    async def revalidate(
        self,
        config: dict[str, Any],
        *,
        task_digest: str | None,
        environment: str,
        platform_gateway: GatewayRouteLifecycle | None,
        gateway_model: str | None,
        gateway_protocol: str | None,
        credential_id: UUID | None = None,
        litellm_key: str | None = None,
    ) -> tuple[NativeLaunchProfile, ...]:
        entries = config.get("agents") or []
        if not isinstance(entries, list) or any(
            not isinstance(entry, dict) for entry in entries
        ):
            raise NativeLaunchRefused("native retry has invalid agent configuration")
        names = [entry.get("name", "") for entry in entries]
        native = [name for name in names if custom_agent_binding(name) is not None]
        try:
            assert_api_agents_admitted(name for name in names if name not in native)
        except ValueError as exc:
            raise NativeLaunchRefused(str(exc)) from exc
        if not native and NATIVE_RECEIPT_KEY not in config:
            return ()
        if (
            not task_digest
            or environment != "docker"
            or platform_gateway is None
            or credential_id is not None
            or litellm_key is not None
            or gateway_protocol != GatewayProtocol.OPENAI_COMPATIBLE.value
            or not gateway_model
        ):
            raise NativeLaunchRefused(
                "native retry requires its frozen task and LiteLLM route"
            )
        registry = await asyncio.to_thread(
            load_native_launch_registry, self.registry_path
        )
        images = await native_images_from_storage(
            self.storage, task_digest, self.bundle_root
        )
        profiles = await asyncio.to_thread(
            validate_frozen_native_agents,
            config,
            registry,
            task_digest=task_digest,
            images=images,
            environment=environment,
            gateway_registry=self.gateway_registry,
            now=datetime.now(UTC),
        )
        if any(profile.model != gateway_model for profile in profiles):
            raise NativeLaunchRefused("native retry model differs from frozen profile")
        await self._check_models([profile.model for profile in profiles])
        return profiles

    async def _check_models(self, models: Sequence[str]) -> None:
        if self.catalogs is None:
            raise NativeLaunchRefused("native launch requires a current model catalog")
        try:
            catalog = await self.catalogs.catalog(
                "openrouter", freshness=FreshnessRequirement.ADMISSION_FRESH
            )
        except (KeyError, ValueError, OSError) as exc:
            raise NativeLaunchRefused("native model catalog is unavailable") from exc
        if (
            catalog.freshness is not CatalogFreshness.FRESH
            or catalog.fresh_until is None
            or catalog.fresh_until <= datetime.now(UTC)
        ):
            raise NativeLaunchRefused("native model catalog is not current")
        available = {
            f"openrouter/{model.provider_model_id}"
            for model in catalog.models
            if model.available
        }
        if any(model not in available for model in models):
            raise NativeLaunchRefused(
                "native model is unavailable in the current catalog"
            )

    async def admit(
        self,
        *,
        task_digest: str | None,
        agents: Sequence[str],
        models: Sequence[str] | None,
        environment: str,
        platform_gateway: GatewayRouteLifecycle | None,
        targets: Sequence[ModelTarget] = (),
        credential_id: UUID | None = None,
        litellm_key: str | None = None,
    ) -> tuple[NativeLaunchProfile, ...]:
        names = [*agents, *(target.harness for target in targets)]
        native = [name for name in names if custom_agent_binding(name) is not None]
        try:
            assert_api_agents_admitted(name for name in names if name not in native)
        except ValueError as exc:
            raise NativeLaunchRefused(str(exc)) from exc
        if not native:
            return ()
        if targets and (agents or models):
            raise NativeLaunchRefused(
                "exact targets cannot be combined with agents or models"
            )
        if (
            platform_gateway is None
            or credential_id is not None
            or litellm_key is not None
            or environment != "docker"
        ):
            raise NativeLaunchRefused(
                "native launch requires its qualified Docker/LiteLLM route"
            )
        requested = (
            [target.provider_model_id for target in targets]
            if targets
            else list(models or ())
        )
        normalized = {
            model if model.startswith("openrouter/") else f"openrouter/{model}"
            for model in requested
        }
        if len(normalized) != 1:
            raise NativeLaunchRefused("native launch requires one exact gateway model")
        registry = await asyncio.to_thread(
            load_native_launch_registry, self.registry_path
        )
        if not task_digest or not any(
            record.profile.task_digest == task_digest for record in registry.records
        ):
            raise NativeLaunchRefused(
                "stored task has no qualified native launch profile"
            )
        images = await native_images_from_storage(
            self.storage, task_digest, self.bundle_root
        )
        profiles = await asyncio.to_thread(
            admit_native_agents,
            registry,
            task_digest=task_digest,
            images=images,
            agents=native,
            models=tuple(normalized),
            environment=environment,
            gateway_registry=self.gateway_registry,
            now=datetime.now(UTC),
        )
        await self._check_models(tuple(normalized))
        return profiles
