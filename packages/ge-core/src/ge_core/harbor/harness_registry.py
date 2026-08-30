"""Retained, version-proven inventory of the pinned Harbor harness factory."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ge_core.harbor.import_environment import (
    local_litellm_model_cost_map,
    serialized_harbor_imports,
)
from ge_core.harbor.pin import (
    harbor_pin,
    installed_harbor_commit,
    pinned_harbor_version,
)
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    KeyResolution,
    rederive_harness_provider_support,
)
from ge_core.models.agent_roster import HarnessRoutingClass, HarnessRoutingMechanism
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoutePlan,
    gateway_protocol_definition,
)

SCHEMA_VERSION = 3
SOURCE_COMMAND = "ge registry refresh-harnesses"
MAX_SNAPSHOT_AGE_SECONDS = 24 * 60 * 60


def _utcnow() -> datetime:
    return datetime.now(UTC)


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
    gateway_protocol: GatewayProtocol
    gateway_smoke_proven: bool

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
            gateway_protocol=GatewayProtocol(
                str(value.get("gateway_protocol", GatewayProtocol.UNPROVEN))
            ),
            gateway_smoke_proven=value.get("gateway_smoke_proven") is True,
        )


@dataclass(frozen=True)
class HarnessRegistryView:
    """Validated registry evidence presented to API consumers."""

    rows: tuple[HarnessRegistryRow, ...]
    freshness: Literal["fresh", "stale", "unavailable"]
    error: str | None = None
    generated_at: datetime | None = None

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
            generated_at=_snapshot_generated_at(snapshot),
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
            gateway_protocol=GatewayProtocol.UNPROVEN,
            gateway_smoke_proven=False,
        )

    def platform_litellm_plan(
        self, harnesses: tuple[str, ...], gateway_model: str
    ) -> GatewayRoutePlan:
        now = _utcnow()
        age = (
            (now - self.generated_at).total_seconds()
            if self.generated_at is not None
            else MAX_SNAPSHOT_AGE_SECONDS
        )
        if self.freshness != "fresh" or not 0 <= age < MAX_SNAPSHOT_AGE_SECONDS:
            raise ValueError("retained harness routing evidence is not fresh")
        plans: set[GatewayRoutePlan] = set()
        rows = self.by_name()
        required = gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE)
        for harness in harnesses:
            row = rows.get(harness)
            if row is None:
                raise ValueError(f"{harness} has no retained Harbor routing evidence")
            if (
                row.classification is not HarnessRoutingClass.SHARED_ROUTING
                or row.routing_mechanism
                is not HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION
            ):
                raise ValueError(
                    f"{harness} uses {row.classification.value}/"
                    f"{row.routing_mechanism.value}; the platform LiteLLM gateway "
                    "requires shared-routing/resolved_model_connection"
                )
            if required.harbor_provider not in row.accepted_providers:
                raise ValueError(
                    f"{harness} does not accept provider "
                    f"{required.harbor_provider} required by the platform "
                    "LiteLLM gateway"
                )
            if row.gateway_protocol is GatewayProtocol.UNPROVEN:
                raise ValueError(
                    f"{harness} has no source-proven OpenAI-compatible model handoff"
                )
            definition = gateway_protocol_definition(row.gateway_protocol)
            if row.credential_channel is not KeyResolution.MODEL_CONNECTION:
                raise ValueError(
                    f"{harness} cannot receive the platform LiteLLM gateway credential"
                )
            if not row.gateway_smoke_proven:
                raise ValueError(
                    f"{harness} source route is awaiting a retained LiteLLM smoke run"
                )
            plans.add(
                GatewayRoutePlan(
                    gateway_model=gateway_model,
                    harbor_model=definition.harbor_model(gateway_model),
                    protocol=row.gateway_protocol,
                )
            )
        if len(plans) != 1:
            raise ValueError("one platform gateway job must use one route plan")
        return next(iter(plans))


def _routing_profile(
    harness: str,
) -> tuple[HarnessRoutingClass, HarnessRoutingMechanism]:
    support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if support is None:
        return HarnessRoutingClass.UNPROVEN, HarnessRoutingMechanism.UNDETERMINED
    return support.routing_class, support.routing_mechanism


def _current_source() -> dict[str, str | None]:
    return {
        "command": SOURCE_COMMAND,
        "harbor_pin": harbor_pin().identity,
        "harbor_version": pinned_harbor_version(),
        "installed_harbor_commit": installed_harbor_commit(),
    }


def _snapshot_generated_at(snapshot: Mapping[str, Any]) -> datetime | None:
    try:
        generated = datetime.fromisoformat(
            str(snapshot["generated_at"]).replace("Z", "+00:00")
        )
    except (KeyError, ValueError):
        return None
    if generated.tzinfo is None or generated.utcoffset() is None:
        return None
    return generated.astimezone(UTC)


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
    with local_litellm_model_cost_map():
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
                    "gateway_protocol": (
                        support.gateway_protocol.value
                        if support
                        else GatewayProtocol.UNPROVEN.value
                    ),
                    "gateway_smoke_proven": False,
                }
            )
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
    generated = _snapshot_generated_at(snapshot)
    if generated is None:
        return None
    age = (now - generated).total_seconds()
    if age < 0 or age >= MAX_SNAPSHOT_AGE_SECONDS:
        return None
    if snapshot.get("source") != _current_source():
        return None
    return snapshot


@contextmanager
def _registry_refresh_lock(path: Path) -> Iterator[None]:
    """Serialize refresh state for this process and every process sharing path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.refresh.lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with serialized_harbor_imports():
        descriptor = os.open(lock_path, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def refresh_harness_registry(
    path: Path, *, force: bool = False, now: datetime | None = None
) -> HarnessRegistryRefresh:
    """Reuse a current snapshot or atomically refresh it from Harbor."""
    observed = (now or datetime.now(UTC)).astimezone(UTC)
    if not force and (snapshot := _read_current_snapshot(path, now=observed)):
        return HarnessRegistryRefresh(snapshot=snapshot, status="current")
    before_lock = _read_valid_snapshot(path)
    with _registry_refresh_lock(path):
        locked_observed = (now or datetime.now(UTC)).astimezone(UTC)
        if not force and (
            snapshot := _read_current_snapshot(path, now=locked_observed)
        ):
            return HarnessRegistryRefresh(snapshot=snapshot, status="current")
        retained = _read_valid_snapshot(path)
        try:
            snapshot = discover_harness_registry(generated_at=locked_observed)
        except Exception as exc:
            latest = _read_valid_snapshot(path)
            changed_while_waiting = latest is not None and (
                before_lock is None or latest.get("digest") != before_lock.get("digest")
            )
            changed_during_discovery = latest is not None and (
                retained is None or latest.get("digest") != retained.get("digest")
            )
            if (
                latest is not None
                and latest.get("freshness") == "fresh"
                and latest.get("source") == _current_source()
                and (changed_while_waiting or changed_during_discovery)
            ):
                return HarnessRegistryRefresh(snapshot=latest, status="current")
            if retained is None:
                raise
            error = f"{type(exc).__name__}: {exc}"
            retained["freshness"] = "stale"
            retained["refresh_attempted_at"] = locked_observed.isoformat().replace(
                "+00:00", "Z"
            )
            retained["refresh_error"] = error
            retained["digest"] = _snapshot_digest(retained)
            write_harness_registry(path, retained)
            return HarnessRegistryRefresh(
                snapshot=retained, status="stale", error=error
            )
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
