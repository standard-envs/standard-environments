"""Shared native task admission and frozen execution identity, without allocation."""

from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.native_launch import (
    Digest,
    NativeLaunchProfile,
    NativeLaunchRefused,
    NativeLaunchRegistry,
    NativeLaunchRequest,
    resolve_native_launch,
)

NATIVE_RECEIPT_KEY = "ge_native_launch"


class NativeLaunchReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    profile_ids: tuple[Digest, ...] = Field(min_length=1)

    @field_validator("profile_ids")
    @classmethod
    def unique_identities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("duplicate native profile identities")
        return value


def admit_native_agents(
    registry: NativeLaunchRegistry,
    *,
    task_digest: str,
    images: tuple[tuple[str, str], ...],
    agents: Sequence[str],
    models: Sequence[str],
    environment: str,
    gateway_registry: HarnessRegistryView | None,
    now: datetime,
) -> tuple[NativeLaunchProfile, ...]:
    bindings = [
        binding
        for name in dict.fromkeys(agents)
        if (binding := custom_agent_binding(name)) is not None
    ]
    if not bindings:
        return ()
    if not models or gateway_registry is None:
        raise NativeLaunchRefused(
            "native validation requires a model and retained LiteLLM route"
        )
    profiles: list[NativeLaunchProfile] = []
    try:
        for binding in bindings:
            source = custom_agent_source_sha256(binding)
            for model in dict.fromkeys(models):
                profile = resolve_native_launch(
                    registry,
                    NativeLaunchRequest(
                        harness=binding.name,
                        task_digest=task_digest,
                        images=images,
                        adapter_sha256=source,
                        model=model,
                        model_api_operation=binding.model_api_operation,
                        environment=cast(Literal["docker", "gcpbatch"], environment),
                    ),
                    now=now,
                )
                gateway_registry.platform_litellm_plan((binding.name,), model)
                profiles.append(profile)
    except (ValueError, OSError) as exc:
        raise NativeLaunchRefused(f"native launch validation refused: {exc}") from exc
    return tuple(profiles)


def _native_entry(profile: NativeLaunchProfile) -> dict[str, Any]:
    binding = custom_agent_binding(profile.harness)
    assert binding is not None
    entry = profile.agent_entry()
    entry["model_name"] = binding.gateway_channel.harbor_model(profile.model)
    return entry


def _agent_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    entries = config.get("agents") or []
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) for entry in entries
    ):
        raise NativeLaunchRefused("native launch agents must be configuration objects")
    return entries


def freeze_native_agents(
    config: dict[str, Any], profiles: Sequence[NativeLaunchProfile]
) -> dict[str, Any]:
    result = deepcopy(config)
    if not profiles:
        if any(
            custom_agent_binding(entry.get("name", ""))
            for entry in _agent_entries(config)
        ):
            raise NativeLaunchRefused("native launch has no admitted profiles")
        return result
    expected = {
        (entry["name"], entry["model_name"]): (profile, entry)
        for profile in profiles
        for entry in (_native_entry(profile),)
    }
    if len(expected) != len(profiles):
        raise NativeLaunchRefused("native launch profiles are ambiguous")
    used = []
    for entry in _agent_entries(result):
        if custom_agent_binding(entry.get("name", "")) is None:
            continue
        matched = expected.get((entry.get("name"), entry.get("model_name")))
        if matched is None:
            raise NativeLaunchRefused("native launch entry differs from admitted model")
        profile, replacement = matched
        entry.clear()
        entry.update(deepcopy(replacement))
        used.append(profile.profile_id)
    if len(used) != len(profiles) or set(used) != {
        item.profile_id for item in profiles
    }:
        raise NativeLaunchRefused("native launch config differs from admitted profiles")
    result[NATIVE_RECEIPT_KEY] = NativeLaunchReceipt(
        profile_ids=tuple(used)
    ).model_dump(mode="json")
    return result


def validate_frozen_native_agents(
    config: dict[str, Any],
    registry: NativeLaunchRegistry,
    *,
    task_digest: str,
    images: tuple[tuple[str, str], ...],
    environment: str,
    gateway_registry: HarnessRegistryView | None,
    now: datetime,
) -> tuple[NativeLaunchProfile, ...]:
    native = [
        entry
        for entry in _agent_entries(config)
        if custom_agent_binding(entry.get("name", "")) is not None
    ]
    raw_receipt = config.get(NATIVE_RECEIPT_KEY)
    if not native and raw_receipt is None:
        return ()
    try:
        receipt = NativeLaunchReceipt.model_validate(raw_receipt)
    except ValueError as exc:
        raise NativeLaunchRefused(
            "native launch receipt is missing or invalid"
        ) from exc
    records = {record.profile.profile_id: record for record in registry.records}
    profiles: list[NativeLaunchProfile] = []
    for identity in receipt.profile_ids:
        record = records.get(identity)
        if record is None:
            raise NativeLaunchRefused("frozen native profile is no longer admitted")
        profiles.extend(
            admit_native_agents(
                NativeLaunchRegistry(records=(record,)),
                task_digest=task_digest,
                images=images,
                agents=[record.profile.harness],
                models=[record.profile.model],
                environment=environment,
                gateway_registry=gateway_registry,
                now=now,
            )
        )
    expected = freeze_native_agents(config, profiles)
    if config != expected:
        raise NativeLaunchRefused(
            "native launch configuration differs from frozen receipt"
        )
    return tuple(profiles)
