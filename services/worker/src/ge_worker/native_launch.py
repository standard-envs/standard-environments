"""Revalidate frozen native launches before the worker accesses credentials."""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from ge_core.bundle import bundle_path, digest_from_bundle_path
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.native_admission import (
    NATIVE_RECEIPT_KEY,
    NativeLaunchReceipt,
    validate_frozen_native_agents,
)
from ge_core.harbor.native_launch import NativeLaunchRefused, NativeLaunchRegistry
from ge_core.harbor.native_task import native_task_images
from ge_core.layer_manifest import LayerManifestError
from ge_core.ports.gateway_route import GatewayProtocol


def needs_native_validation(config: dict[str, Any]) -> bool:
    if NATIVE_RECEIPT_KEY in config:
        return True
    names = {binding.name for binding in CUSTOM_AGENT_BINDINGS}
    imports = {binding.import_path for binding in CUSTOM_AGENT_BINDINGS}
    return any(
        isinstance(entry, dict)
        and (entry.get("name") in names or entry.get("import_path") in imports)
        for entry in config.get("agents", [])
    )


def prepare_native_launch(
    config: dict[str, Any],
    *,
    bundle_root: Path,
    environment: str,
    registry: NativeLaunchRegistry,
    gateway_registry: HarnessRegistryView,
    gateway_model: str | None,
    gateway_protocol: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Return a Harbor-only copy, retaining the original durable GE receipt.

    A cache path is only an address. Hash its actual tree against the qualified
    profile before inspecting images or accepting the frozen agent entries.
    Remote lanes need their own execution-side integrity check and stay refused.
    """
    if (
        environment != "docker"
        or gateway_protocol != GatewayProtocol.OPENAI_COMPATIBLE.value
        or not gateway_model
    ):
        raise NativeLaunchRefused(
            "native worker requires the qualified Docker/LiteLLM route"
        )
    tasks = config.get("tasks")
    if (
        not isinstance(tasks, list)
        or len(tasks) != 1
        or not isinstance(tasks[0], dict)
        or set(tasks[0]) != {"path"}
        or not isinstance(tasks[0]["path"], str)
        or config.get("datasets")
        or config.get("environment")
    ):
        raise NativeLaunchRefused("native worker requires one unchanged stored task")
    root = Path(tasks[0]["path"])
    digest = digest_from_bundle_path(root)
    if digest is None or root.absolute() != bundle_path(bundle_root, digest).absolute():
        raise NativeLaunchRefused("native task is outside the owned bundle cache")
    try:
        if root.is_symlink() or not root.is_dir():
            raise NativeLaunchRefused(
                "native task tree must be a materialized directory"
            )
        receipt = NativeLaunchReceipt.model_validate(config.get(NATIVE_RECEIPT_KEY))
        actual = strict_tree_digest(root)
        retained = [
            record.profile
            for record in registry.records
            if record.profile.profile_id in receipt.profile_ids
        ]
        if not retained or any(
            profile.task_tree_digest != actual for profile in retained
        ):
            raise NativeLaunchRefused("native task tree differs from retained evidence")
        profiles = validate_frozen_native_agents(
            config,
            registry,
            task_digest=digest,
            images=native_task_images(root),
            environment=environment,
            gateway_registry=gateway_registry,
            now=now,
        )
        if not profiles or any(profile.model != gateway_model for profile in profiles):
            raise NativeLaunchRefused(
                "native gateway model differs from frozen profile"
            )
    except (OSError, ValueError, LayerManifestError) as exc:
        raise NativeLaunchRefused(f"native worker validation refused: {exc}") from exc
    result = deepcopy(config)
    result.pop(NATIVE_RECEIPT_KEY)
    return result
