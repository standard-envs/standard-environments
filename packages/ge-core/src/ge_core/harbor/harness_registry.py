"""Retained, version-proven inventory of the pinned Harbor harness factory."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ge_core.harbor.pin import (
    harbor_pin,
    installed_harbor_commit,
    pinned_harbor_version,
)
from ge_core.harbor.provider_support import (
    HARBOR_MODEL_NAME_SEPARATOR,
    PINNED_HARNESS_PROVIDER_SUPPORT,
    PLATFORM_REACHABLE_KEY_RESOLUTIONS,
    KeyResolution,
    rederive_harness_provider_support,
)
from ge_core.models.agent_roster import (
    CREDENTIALLESS_NATIVE_AGENTS,
    SUBSCRIPTION_CLI_NATIVE_AGENTS,
    HarnessRoutingClass,
    HarnessRoutingMechanism,
)

SCHEMA_VERSION = 2
SOURCE_COMMAND = "ge registry refresh-harnesses"
MAX_SNAPSHOT_AGE_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class HarnessRegistryRefresh:
    snapshot: dict[str, Any]
    status: Literal["refreshed", "current", "stale"]
    error: str | None = None

    @property
    def refreshed(self) -> bool:
        return self.status == "refreshed"

    def view(self) -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(self.snapshot, error=self.error)


@dataclass(frozen=True)
class HarnessRegistryRow:
    """Typed routing evidence retained for one pinned Harbor harness."""

    name: str
    classification: HarnessRoutingClass
    routing_mechanism: HarnessRoutingMechanism
    accepted_providers: tuple[str, ...]
    model_name_separator: str | None
    credential_channel: KeyResolution
    source_sha256: str | None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> HarnessRegistryRow:
        accepted = value.get("accepted_providers")
        return cls(
            name=str(value["name"]),
            classification=HarnessRoutingClass(str(value["classification"])),
            routing_mechanism=HarnessRoutingMechanism(str(value["routing_mechanism"])),
            accepted_providers=tuple(item for item in accepted if isinstance(item, str))
            if isinstance(accepted, list)
            else (),
            model_name_separator=(
                value["model_name_separator"]
                if isinstance(value.get("model_name_separator"), str)
                else None
            ),
            credential_channel=KeyResolution(
                str(value.get("credential_channel", KeyResolution.UNDETERMINED))
            ),
            source_sha256=(
                value["source_sha256"]
                if isinstance(value.get("source_sha256"), str)
                else None
            ),
        )


@dataclass(frozen=True)
class HarnessRegistryView:
    """Validated registry evidence presented to API consumers."""

    rows: tuple[HarnessRegistryRow, ...]
    freshness: Literal["fresh", "stale", "unavailable"]
    error: str | None = None

    @classmethod
    def from_snapshot(
        cls, snapshot: Mapping[str, Any], *, error: str | None = None
    ) -> HarnessRegistryView:
        rows = snapshot.get("harnesses")
        freshness = snapshot.get("freshness")
        normalized_freshness: Literal["fresh", "stale", "unavailable"]
        if freshness == "fresh":
            normalized_freshness = "fresh"
        elif freshness == "stale":
            normalized_freshness = "stale"
        else:
            normalized_freshness = "unavailable"
        return cls(
            rows=tuple(
                HarnessRegistryRow.from_mapping(row)
                for row in rows
                if isinstance(row, Mapping)
            )
            if isinstance(rows, list)
            else (),
            freshness=normalized_freshness,
            error=error
            or (
                snapshot["refresh_error"]
                if isinstance(snapshot.get("refresh_error"), str)
                else None
            ),
        )

    @classmethod
    def unavailable(cls, error: str) -> HarnessRegistryView:
        return cls(rows=(), freshness="unavailable", error=error)

    def by_name(self) -> dict[str, HarnessRegistryRow]:
        return {row.name: row for row in self.rows}

    def row_for(self, name: str) -> HarnessRegistryRow:
        row = self.by_name().get(name)
        if row is not None:
            return row
        classification, mechanism = _routing_profile(name)
        return HarnessRegistryRow(
            name=name,
            classification=classification,
            routing_mechanism=mechanism,
            accepted_providers=(),
            model_name_separator=None,
            credential_channel=KeyResolution.UNDETERMINED,
            source_sha256=None,
        )


def _routing_profile(
    harness: str,
) -> tuple[HarnessRoutingClass, HarnessRoutingMechanism]:
    if harness in CREDENTIALLESS_NATIVE_AGENTS:
        return (
            HarnessRoutingClass.CREDENTIALLESS,
            HarnessRoutingMechanism.CREDENTIALLESS,
        )
    if harness in SUBSCRIPTION_CLI_NATIVE_AGENTS:
        return (
            HarnessRoutingClass.SUBSCRIPTION_CLI,
            HarnessRoutingMechanism.EXTERNAL_CLI,
        )
    support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if support is None:
        return HarnessRoutingClass.UNPROVEN, HarnessRoutingMechanism.UNDETERMINED
    proven_shape = (
        bool(support.accepted_providers)
        and support.model_name_separator == HARBOR_MODEL_NAME_SEPARATOR
        and support.key_resolution in PLATFORM_REACHABLE_KEY_RESOLUTIONS
    )
    if (
        proven_shape
        and support.routing_mechanism
        is HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION
    ):
        return HarnessRoutingClass.SHARED_ROUTING, support.routing_mechanism
    if proven_shape and support.routing_mechanism is HarnessRoutingMechanism.AGENT_ENV:
        return HarnessRoutingClass.ADAPTER_ROUTING, support.routing_mechanism
    return HarnessRoutingClass.UNPROVEN, support.routing_mechanism


def _current_source() -> dict[str, str | None]:
    return {
        "command": SOURCE_COMMAND,
        "harbor_pin": harbor_pin().identity,
        "harbor_version": pinned_harbor_version(),
        "installed_harbor_commit": installed_harbor_commit(),
    }


def _snapshot_digest(snapshot: dict[str, Any]) -> str:
    measured = {key: value for key, value in snapshot.items() if key != "digest"}
    value = json.dumps(measured, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def discover_harness_registry(
    *, generated_at: datetime | None = None
) -> dict[str, Any]:
    """Inspect the pinned factory and return a serializable registry snapshot."""
    observed = (generated_at or datetime.now(UTC)).astimezone(UTC)
    rows: list[dict[str, object]] = []
    setting = "LITELLM_LOCAL_MODEL_COST_MAP"
    previous = os.environ.get(setting)
    os.environ[setting] = "true"
    try:
        if rederive_harness_provider_support() != PINNED_HARNESS_PROVIDER_SUPPORT:
            raise RuntimeError(
                "pinned harness provider support drifted from installed Harbor"
            )
        from harbor.agents.factory import AgentFactory

        for name in AgentFactory._AGENT_MAP:
            harness = name.value
            load_error: str | None = None
            default_provider: str | None = None
            try:
                agent_class = AgentFactory.get_agent_class(name)
                connection = getattr(agent_class, "MODEL_CONNECTION", None)
                provider = getattr(connection, "default_provider", None)
                default_provider = str(provider) if provider is not None else None
            except Exception as exc:
                load_error = f"{type(exc).__name__}: {exc}"
            support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
            classification, routing_mechanism = _routing_profile(harness)
            rows.append(
                {
                    "name": harness,
                    "classification": classification.value,
                    "routing_mechanism": routing_mechanism.value,
                    "load_error": load_error,
                    "default_provider": default_provider,
                    "accepted_providers": (
                        sorted(support.accepted_providers) if support else []
                    ),
                    "model_name_separator": (
                        support.model_name_separator if support else None
                    ),
                    "credential_channel": (
                        support.key_resolution.value if support else "undetermined"
                    ),
                    "source_sha256": support.source_sha256 if support else None,
                }
            )
    finally:
        if previous is None:
            os.environ.pop(setting, None)
        else:
            os.environ[setting] = previous

    source = _current_source()
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": observed.isoformat().replace("+00:00", "Z"),
        "freshness": "fresh",
        "source": source,
        "harnesses": rows,
    }
    snapshot["digest"] = _snapshot_digest(snapshot)
    return snapshot


def write_harness_registry(path: Path, snapshot: dict[str, Any]) -> None:
    """Atomically replace one retained registry snapshot."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}."
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_valid_snapshot(path: Path) -> dict[str, Any] | None:
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("schema_version") != SCHEMA_VERSION
    ):
        return None
    if not isinstance(snapshot.get("harnesses"), list):
        return None
    if snapshot.get("digest") != _snapshot_digest(snapshot):
        return None
    return snapshot


def _read_current_snapshot(path: Path, *, now: datetime) -> dict[str, Any] | None:
    snapshot = _read_valid_snapshot(path)
    if snapshot is None or snapshot.get("freshness") != "fresh":
        return None
    try:
        generated = datetime.fromisoformat(
            snapshot["generated_at"].replace("Z", "+00:00")
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    age = (now - generated.astimezone(UTC)).total_seconds()
    if age < 0 or age >= MAX_SNAPSHOT_AGE_SECONDS:
        return None
    if snapshot.get("source") != _current_source():
        return None
    return snapshot


def refresh_harness_registry(
    path: Path, *, force: bool = False, now: datetime | None = None
) -> HarnessRegistryRefresh:
    """Reuse a current snapshot or atomically refresh it from Harbor."""
    observed = (now or datetime.now(UTC)).astimezone(UTC)
    if not force and (snapshot := _read_current_snapshot(path, now=observed)):
        return HarnessRegistryRefresh(snapshot=snapshot, status="current")
    retained = _read_valid_snapshot(path)
    try:
        snapshot = discover_harness_registry(generated_at=observed)
    except Exception as exc:
        if retained is None:
            raise
        error = f"{type(exc).__name__}: {exc}"
        retained["freshness"] = "stale"
        retained["refresh_attempted_at"] = observed.isoformat().replace("+00:00", "Z")
        retained["refresh_error"] = error
        retained["digest"] = _snapshot_digest(retained)
        write_harness_registry(path, retained)
        return HarnessRegistryRefresh(snapshot=retained, status="stale", error=error)
    write_harness_registry(path, snapshot)
    return HarnessRegistryRefresh(snapshot=snapshot, status="refreshed")


__all__ = [
    "SCHEMA_VERSION",
    "SOURCE_COMMAND",
    "HarnessRegistryRefresh",
    "HarnessRegistryRow",
    "HarnessRegistryView",
    "discover_harness_registry",
    "refresh_harness_registry",
    "write_harness_registry",
]
