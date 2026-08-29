"""Retained, version-proven inventory of the pinned Harbor harness factory."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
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
    PINNED_HARNESS_PROVIDER_SUPPORT,
    rederive_harness_provider_support,
)

SCHEMA_VERSION = 1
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
            rows.append(
                {
                    "name": harness,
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
    "discover_harness_registry",
    "refresh_harness_registry",
    "write_harness_registry",
]
