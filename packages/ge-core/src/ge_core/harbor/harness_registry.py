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
from typing import Any, Literal, cast

from ge_core.harbor.custom_agents import (
    CUSTOM_AGENT_BINDINGS,
    CustomAgentBinding,
    ModelAPIOperation,
    custom_agent_binding,
    custom_agent_runtime_identity,
    custom_agent_source_sha256,
)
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
    GATEWAY_REACHABLE_KEY_RESOLUTIONS,
    PINNED_HARNESS_PROVIDER_SUPPORT,
    KeyResolution,
    gateway_channel_for,
    rederive_harness_provider_support,
)
from ge_core.models.agent_roster import HarnessRoutingClass, HarnessRoutingMechanism
from ge_core.models.model_shapes import is_self_hosted_alias
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    GatewayRoutePlan,
    gateway_protocol_definition,
)

SCHEMA_VERSION = 5
SMOKE_PROOF_SCHEMA_VERSION = 1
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


#: Proof providers: OpenRouter routes carry the exact model; a self-hosted
#: proof certifies the harness transport through the gateway alias shape.
SELF_HOSTED_PROVIDER = "self-hosted"
GATEWAY_SMOKE_PROVIDERS = frozenset({"openrouter", SELF_HOSTED_PROVIDER})


def smoke_provider_for(gateway_model: str) -> str:
    return SELF_HOSTED_PROVIDER if is_self_hosted_alias(gateway_model) else "openrouter"


@dataclass(frozen=True)
class GatewaySmokeProof:
    """One successful real harness run through the platform gateway."""

    recorded_at: datetime
    harness: str
    harness_source_sha256: str
    provider: str
    gateway_model: str
    harbor_model: str
    protocol: GatewayProtocol
    harbor_source: Mapping[str, str | None]
    trial_id: str
    trial_result_sha256: str
    model_api_operation: ModelAPIOperation | None = None

    def __post_init__(self) -> None:
        custom = custom_agent_binding(self.harness)
        if self.model_api_operation not in {None, "chat_completions", "responses"}:
            raise ValueError("gateway smoke model API operation is invalid")
        if custom is not None and self.model_api_operation is None:
            raise ValueError(
                "native gateway smoke requires an explicit model API operation"
            )
        if self.recorded_at.tzinfo is None or self.recorded_at.utcoffset() is None:
            raise ValueError("gateway smoke timestamp must be timezone-aware")
        if self.provider not in GATEWAY_SMOKE_PROVIDERS:
            raise ValueError("gateway smoke provider must be openrouter or self-hosted")
        if self.provider == "openrouter" and not self.gateway_model.startswith(
            "openrouter/"
        ):
            raise ValueError("gateway smoke model must be an OpenRouter route")
        if self.provider == SELF_HOSTED_PROVIDER and not is_self_hosted_alias(
            self.gateway_model
        ):
            raise ValueError("gateway smoke model must be a self-hosted alias")
        gateway_protocol_definition(self.protocol)
        # Historical route mappings belong to their original pin. Admission
        # below still requires an exact match with the currently installed source.
        if self.harbor_source == _current_source():
            try:
                channel = gateway_channel_for(self.harness)
            except ValueError as exc:
                raise ValueError(
                    "gateway smoke harness has no source-proven route"
                ) from exc
            if self.harbor_model != channel.harbor_model(self.gateway_model):
                raise ValueError("gateway smoke model mapping is incoherent")
        if len(self.harness_source_sha256) != 64:
            raise ValueError("gateway smoke harness source digest is invalid")
        if not self.trial_id or not self.trial_result_sha256.startswith("sha256:"):
            raise ValueError("gateway smoke trial evidence is incomplete")

    def as_mapping(self) -> dict[str, Any]:
        return {
            "recorded_at": self.recorded_at.astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "harness": self.harness,
            "harness_source_sha256": self.harness_source_sha256,
            "provider": self.provider,
            "gateway_model": self.gateway_model,
            "harbor_model": self.harbor_model,
            "protocol": self.protocol.value,
            "harbor_source": dict(self.harbor_source),
            "trial_id": self.trial_id,
            "trial_result_sha256": self.trial_result_sha256,
            "model_api_operation": self.model_api_operation,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> GatewaySmokeProof:
        source = value.get("harbor_source")
        if not isinstance(source, Mapping):
            raise ValueError("gateway smoke Harbor source is missing")
        return cls(
            recorded_at=datetime.fromisoformat(
                str(value["recorded_at"]).replace("Z", "+00:00")
            ),
            harness=str(value["harness"]),
            harness_source_sha256=str(value["harness_source_sha256"]),
            provider=str(value["provider"]),
            gateway_model=str(value["gateway_model"]),
            harbor_model=str(value["harbor_model"]),
            protocol=GatewayProtocol(str(value["protocol"])),
            harbor_source={str(key): item for key, item in source.items()},
            trial_id=str(value["trial_id"]),
            trial_result_sha256=str(value["trial_result_sha256"]),
            model_api_operation=cast(
                ModelAPIOperation | None, value.get("model_api_operation")
            ),
        )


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
    gateway_blocker: str | None
    gateway_smoke_proven: bool
    gateway_smoke_model: str | None = None
    #: A retained real run against a self-hosted alias (ticket 144).
    self_hosted_smoke_proven: bool = False
    self_hosted_smoke_model: str | None = None
    external_cli: bool = False
    gateway_channel: GatewayChannel | None = None
    model_api_operation: ModelAPIOperation | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> HarnessRegistryRow:
        accepted = value.get("accepted_providers")
        channel = value.get("gateway_channel")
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
            gateway_blocker=(
                value["gateway_blocker"]
                if isinstance(value.get("gateway_blocker"), str)
                else None
            ),
            gateway_smoke_proven=value.get("gateway_smoke_proven") is True,
            gateway_smoke_model=(
                value["gateway_smoke_model"]
                if isinstance(value.get("gateway_smoke_model"), str)
                else None
            ),
            self_hosted_smoke_proven=value.get("self_hosted_smoke_proven") is True,
            self_hosted_smoke_model=(
                value["self_hosted_smoke_model"]
                if isinstance(value.get("self_hosted_smoke_model"), str)
                else None
            ),
            external_cli=value.get("external_cli") is True,
            model_api_operation=cast(
                ModelAPIOperation | None, value.get("model_api_operation")
            ),
            gateway_channel=(
                GatewayChannel.from_mapping(channel)
                if isinstance(channel, Mapping)
                else None
            ),
        )

    def delivery(self) -> GatewayChannel:
        """The channel this harness's proven gateway route is delivered on."""
        if self.gateway_blocker is not None:
            raise ValueError(self.gateway_blocker)
        if self.gateway_protocol is GatewayProtocol.UNPROVEN:
            raise ValueError(f"{self.name} has no source-proven gateway route")
        return self.gateway_channel or gateway_protocol_definition(
            self.gateway_protocol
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
            gateway_blocker=None,
            gateway_smoke_proven=False,
            gateway_smoke_model=None,
            external_cli=False,
            gateway_channel=None,
        )

    def platform_litellm_plan(
        self, harnesses: tuple[str, ...], gateway_model: str
    ) -> GatewayRoutePlan:
        return self._litellm_plan(harnesses, gateway_model, require_smoke=True)

    def retained_platform_litellm_model(self, harness: str) -> str | None:
        """Return the exact model only while retained proof remains admissible."""
        row = self.by_name().get(harness)
        gateway_model = row.gateway_smoke_model if row is not None else None
        if gateway_model is None:
            return None
        try:
            self.platform_litellm_plan((harness,), gateway_model)
        except ValueError:
            return None
        return gateway_model

    def gateway_smoke_plan(self, harness: str, gateway_model: str) -> GatewayRoutePlan:
        """Build the operator-only bootstrap route from source evidence."""
        return self._litellm_plan((harness,), gateway_model, require_smoke=False)

    def self_hosted_plan(
        self, harnesses: tuple[str, ...], alias: str
    ) -> GatewayRoutePlan:
        """A self-hosted alias route: the retained proof certifies the harness
        transport through the gateway, and the alias is the user's model."""
        if not is_self_hosted_alias(alias):
            raise ValueError("self-hosted gateway model must be a reviewed alias")
        plan = self._litellm_plan(harnesses, alias, require_smoke=False)
        rows = self.by_name()
        for harness in harnesses:
            row = rows.get(harness)
            if row is None or not row.self_hosted_smoke_proven:
                raise ValueError(
                    f"{harness} is awaiting a retained self-hosted gateway smoke run"
                )
        return plan

    def _litellm_plan(
        self,
        harnesses: tuple[str, ...],
        gateway_model: str,
        *,
        require_smoke: bool,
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
        for harness in harnesses:
            row = rows.get(harness)
            if row is None:
                raise ValueError(f"{harness} has no retained Harbor routing evidence")
            binding = custom_agent_binding(harness)
            if binding is not None:
                current = HarnessRegistryRow.from_mapping(_custom_harness_row(binding))
                if current.source_sha256 is None or (
                    row.source_sha256 != current.source_sha256
                    or row.gateway_channel != current.gateway_channel
                    or row.gateway_protocol != current.gateway_protocol
                    or row.accepted_providers != current.accepted_providers
                    or row.credential_channel != current.credential_channel
                    or row.model_api_operation != current.model_api_operation
                ):
                    raise ValueError(
                        f"{harness} native routing source is unavailable or changed"
                    )
            if row.gateway_blocker is not None:
                raise ValueError(row.gateway_blocker)
            if row.gateway_protocol is GatewayProtocol.UNPROVEN and (
                row.classification is not HarnessRoutingClass.SHARED_ROUTING
                or row.routing_mechanism
                is not HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION
            ):
                raise ValueError(
                    f"{harness} uses {row.classification.value}/"
                    f"{row.routing_mechanism.value}; the platform LiteLLM gateway "
                    "requires shared-routing/resolved_model_connection"
                )
            if row.gateway_protocol is GatewayProtocol.UNPROVEN:
                if "openai" not in row.accepted_providers:
                    raise ValueError(
                        f"{harness} does not accept provider openai required by "
                        "the platform LiteLLM gateway"
                    )
                raise ValueError(
                    f"{harness} has no source-proven OpenAI-compatible model handoff"
                )
            channel = row.delivery()
            if channel.harbor_provider not in row.accepted_providers:
                raise ValueError(
                    f"{harness} does not accept provider "
                    f"{channel.harbor_provider} required by the platform "
                    "LiteLLM gateway"
                )
            if row.credential_channel not in GATEWAY_REACHABLE_KEY_RESOLUTIONS:
                raise ValueError(
                    f"{harness} cannot receive the platform LiteLLM gateway credential"
                )
            if require_smoke and not row.gateway_smoke_proven:
                raise ValueError(
                    f"{harness} transport is awaiting a retained LiteLLM smoke run"
                )
            if (
                binding is not None
                and require_smoke
                and row.gateway_smoke_model != gateway_model
            ):
                raise ValueError(
                    f"{harness} native gateway proof requires its exact retained model"
                )
            plans.add(
                GatewayRoutePlan(
                    gateway_model=gateway_model,
                    harbor_model=channel.harbor_model(gateway_model),
                    protocol=row.gateway_protocol,
                    channel=channel,
                )
            )
        if len(plans) != 1:
            raise ValueError(
                "one platform gateway job must use one route plan and one "
                "delivery channel"
            )
        return next(iter(plans))


def _routing_profile(
    harness: str,
) -> tuple[HarnessRoutingClass, HarnessRoutingMechanism]:
    if custom_agent_binding(harness) is not None:
        return HarnessRoutingClass.ADAPTER_ROUTING, HarnessRoutingMechanism.AGENT_ENV
    support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if support is None:
        return HarnessRoutingClass.UNPROVEN, HarnessRoutingMechanism.UNDETERMINED
    return support.routing_class, support.routing_mechanism


def _custom_harness_row(binding: CustomAgentBinding) -> dict[str, Any]:
    source_sha256 = None
    blocker = None
    try:
        source_sha256 = custom_agent_source_sha256(binding)
    except OSError:
        blocker = f"{binding.name} packaged native routing source is unavailable"
    return {
        "name": binding.name,
        "classification": HarnessRoutingClass.ADAPTER_ROUTING.value,
        "routing_mechanism": HarnessRoutingMechanism.AGENT_ENV.value,
        "load_error": blocker,
        "default_provider": binding.gateway_channel.harbor_provider,
        "accepted_providers": [binding.gateway_channel.harbor_provider],
        "model_name_separator": "/",
        "credential_channel": KeyResolution.HARBOR_ENV.value,
        "source_sha256": source_sha256,
        "gateway_protocol": GatewayProtocol.OPENAI_COMPATIBLE.value,
        "gateway_blocker": blocker,
        "gateway_channel": binding.gateway_channel.as_mapping(),
        "model_api_operation": binding.model_api_operation,
        "gateway_smoke_proven": False,
        "self_hosted_smoke_proven": False,
        "external_cli": False,
    }


def _custom_snapshot_is_current(snapshot: Mapping[str, Any]) -> bool:
    rows = {row["name"]: row for row in snapshot["harnesses"]}
    for binding in CUSTOM_AGENT_BINDINGS:
        expected = _custom_harness_row(binding)
        retained = rows.get(binding.name, {})
        if any(
            retained.get(key) != value
            for key, value in expected.items()
            if key not in {"gateway_smoke_proven", "self_hosted_smoke_proven"}
        ):
            return False
    return True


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


def _proof_ledger_digest(ledger: dict[str, Any]) -> str:
    measured = {key: value for key, value in ledger.items() if key != "digest"}
    value = json.dumps(measured, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(value.encode()).hexdigest()}"


def _read_gateway_smoke_proofs(
    path: Path,
) -> tuple[tuple[GatewaySmokeProof, ...], str | None]:
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return (), None
    if (
        not isinstance(ledger, dict)
        or ledger.get("schema_version") != SMOKE_PROOF_SCHEMA_VERSION
        or ledger.get("digest") != _proof_ledger_digest(ledger)
    ):
        return (), None
    rows = ledger.get("proofs")
    if not isinstance(rows, list):
        return (), None
    try:
        proofs = tuple(
            GatewaySmokeProof.from_mapping(row)
            for row in rows
            if isinstance(row, Mapping)
        )
    except (KeyError, TypeError, ValueError):
        return (), None
    if len(proofs) != len(rows):
        return (), None
    return proofs, str(ledger["digest"])


def _proof_identity(proof: GatewaySmokeProof) -> tuple[object, ...]:
    return (
        proof.harness,
        proof.provider,
        proof.gateway_model,
        proof.protocol,
        proof.model_api_operation,
        proof.harness_source_sha256,
        tuple(sorted(proof.harbor_source.items())),
    )


def _load_gateway_smoke_proofs(
    path: Path, seed_path: Path | None
) -> tuple[tuple[GatewaySmokeProof, ...], str | None]:
    """Union of seed and data-dir proofs; admissibility is decided at apply time.
    The combined digest changes whenever either ledger does."""
    proofs, digest = _read_gateway_smoke_proofs(path)
    seed_proofs: tuple[GatewaySmokeProof, ...] = ()
    seed_digest: str | None = None
    if seed_path is not None and seed_path != path:
        seed_proofs, seed_digest = _read_gateway_smoke_proofs(seed_path)
    if seed_digest is None:
        return proofs, digest
    if digest is None:
        return seed_proofs, f"seed:{seed_digest}"
    identities = {_proof_identity(proof) for proof in proofs}
    merged = (
        tuple(p for p in seed_proofs if _proof_identity(p) not in identities) + proofs
    )
    return merged, f"{digest}+seed:{seed_digest}"


def record_gateway_smoke_proof(path: Path, proof: GatewaySmokeProof) -> None:
    """Atomically retain one smoke, replacing its exact route key."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _registry_refresh_lock(path):
        retained, digest = _read_gateway_smoke_proofs(path)
        if path.exists() and digest is None:
            raise ValueError("existing gateway smoke ledger is invalid")
        key = (proof.harness, proof.provider, proof.gateway_model, proof.protocol)
        proofs = [
            item
            for item in retained
            if (item.harness, item.provider, item.gateway_model, item.protocol) != key
        ]
        proofs.append(proof)
        ledger = {
            "schema_version": SMOKE_PROOF_SCHEMA_VERSION,
            "proofs": [item.as_mapping() for item in proofs],
        }
        ledger["digest"] = _proof_ledger_digest(ledger)
        write_harness_registry(path, ledger)


def gateway_smoke_proof_from_trial_result(
    payload: bytes,
    *,
    harness: str,
    gateway_model: str,
    protocol: GatewayProtocol,
) -> GatewaySmokeProof:
    """Validate one Harbor trial result and bind it to current source."""
    try:
        trial = json.loads(payload)
        finished_at = datetime.fromisoformat(
            str(trial["finished_at"]).replace("Z", "+00:00")
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("gateway smoke trial result is invalid") from exc
    if (
        not isinstance(trial, dict)
        or finished_at.tzinfo is None
        or finished_at.utcoffset() is None
        or trial.get("exception_info") is not None
        or not isinstance(trial.get("agent_result"), dict)
    ):
        raise ValueError("gateway smoke trial did not succeed")
    agent_info = trial.get("agent_info")
    config = trial.get("config")
    configured = config.get("agent") if isinstance(config, dict) else None
    if not isinstance(agent_info, dict) or agent_info.get("name") != harness:
        raise ValueError("gateway smoke trial harness identity does not match")
    source_sha256, operation = _trial_source_identity(trial, harness, protocol)
    channel = gateway_channel_for(harness)
    expected_harbor_model = channel.harbor_model(gateway_model)
    model_info = agent_info.get("model_info")
    if (
        not isinstance(configured, dict)
        or configured.get("name") != harness
        or configured.get("model_name") != expected_harbor_model
        or not isinstance(model_info, dict)
        or model_info.get("provider") != channel.harbor_provider
        or model_info.get("name") != channel.reported_model(gateway_model)
    ):
        raise ValueError("gateway smoke trial model identity does not match")
    trial_id = trial.get("id")
    if not isinstance(trial_id, str) or not trial_id:
        raise ValueError("gateway smoke trial identity is missing")
    return GatewaySmokeProof(
        recorded_at=_utcnow(),
        harness=harness,
        harness_source_sha256=source_sha256,
        provider=smoke_provider_for(gateway_model),
        gateway_model=gateway_model,
        harbor_model=expected_harbor_model,
        protocol=protocol,
        harbor_source=_current_source(),
        trial_id=trial_id,
        trial_result_sha256=f"sha256:{hashlib.sha256(payload).hexdigest()}",
        model_api_operation=operation,
    )


def _trial_source_identity(
    trial: Mapping[str, Any], harness: str, protocol: GatewayProtocol
) -> tuple[str, ModelAPIOperation | None]:
    binding = custom_agent_binding(harness)
    if binding is None:
        support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
        if support is None or support.gateway_protocol is not protocol:
            raise ValueError("gateway smoke harness has no matching source protocol")
        return support.source_sha256, None
    if protocol is not GatewayProtocol.OPENAI_COMPATIBLE:
        raise ValueError("native runtime has no matching source protocol")
    config = trial.get("config")
    agent = config.get("agent") if isinstance(config, dict) else None
    if not isinstance(agent, dict) or agent.get("import_path") != binding.import_path:
        raise ValueError("native runtime import differs from approved binding")
    metadata = trial["agent_result"].get("metadata")
    expected = custom_agent_runtime_identity(harness)
    if not isinstance(metadata, dict) or any(
        metadata.get(key) != value for key, value in expected.items()
    ):
        raise ValueError("native runtime identity is missing or changed")
    return expected["native_source_sha256"], binding.model_api_operation


def _apply_gateway_smoke_proofs(
    snapshot: dict[str, Any], proofs: tuple[GatewaySmokeProof, ...]
) -> None:
    current_source = _current_source()
    for row in snapshot["harnesses"]:
        admissible = [
            proof
            for proof in proofs
            if proof.harness == row["name"]
            and proof.harbor_source == current_source
            and proof.harness_source_sha256 == row["source_sha256"]
            and proof.protocol.value == row["gateway_protocol"]
            and (
                custom_agent_binding(proof.harness) is None
                or proof.model_api_operation == row.get("model_api_operation")
            )
        ]
        matches = [
            proof
            for proof in admissible
            if proof.provider == "openrouter"
            and proof.gateway_model.startswith("openrouter/")
        ]
        if matches:
            newest = max(matches, key=lambda proof: proof.recorded_at)
            row["gateway_smoke_proven"] = True
            row["gateway_smoke_model"] = newest.gateway_model
        self_hosted = [
            proof
            for proof in admissible
            if proof.provider == SELF_HOSTED_PROVIDER
            and is_self_hosted_alias(proof.gateway_model)
        ]
        if self_hosted:
            newest = max(self_hosted, key=lambda proof: proof.recorded_at)
            row["self_hosted_smoke_proven"] = True
            row["self_hosted_smoke_model"] = newest.gateway_model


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
        from harbor.agents.installed.base import BaseInstalledAgent

        for name in AgentFactory._AGENT_MAP:
            harness = name.value
            load_error: str | None = None
            default_provider: str | None = None
            external_cli = False
            try:
                agent_class = AgentFactory.get_agent_class(name)
                connection = getattr(agent_class, "MODEL_CONNECTION", None)
                provider = getattr(connection, "default_provider", None)
                default_provider = str(provider) if provider is not None else None
                external_cli = issubclass(agent_class, BaseInstalledAgent)
            except Exception as exc:
                load_error = f"{type(exc).__name__}: {exc}"
            support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
            classification, routing_mechanism = _routing_profile(harness)
            channel: GatewayChannel | None = None
            if support is not None and support.gateway_blocker is None:
                with suppress(ValueError):
                    channel = gateway_channel_for(harness)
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
                    "gateway_blocker": support.gateway_blocker if support else None,
                    "gateway_channel": channel.as_mapping() if channel else None,
                    "gateway_smoke_proven": False,
                    "self_hosted_smoke_proven": False,
                    "external_cli": external_cli,
                }
            )
    rows.extend(_custom_harness_row(binding) for binding in CUSTOM_AGENT_BINDINGS)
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
    names = set()
    for row in snapshot["harnesses"]:
        if not isinstance(row, dict):
            return None
        name = row.get("name")
        if not isinstance(name, str) or not name or name in names:
            return None
        names.add(name)
    if snapshot.get("digest") != _snapshot_digest(snapshot):
        return None
    return snapshot


def _read_current_snapshot(
    path: Path, *, now: datetime, smoke_proofs_digest: str | None = None
) -> dict[str, Any] | None:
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
    if snapshot.get("smoke_proofs_digest") != smoke_proofs_digest:
        return None
    if not _custom_snapshot_is_current(snapshot):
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
    path: Path,
    *,
    smoke_proof_path: Path | None = None,
    seed_proof_path: Path | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> HarnessRegistryRefresh:
    """Reuse a current snapshot or atomically refresh it from Harbor."""
    observed = (now or datetime.now(UTC)).astimezone(UTC)
    proof_path = smoke_proof_path or path.with_name("gateway-smokes.json")
    proofs, proof_digest = _load_gateway_smoke_proofs(proof_path, seed_proof_path)
    if not force and (
        snapshot := _read_current_snapshot(
            path, now=observed, smoke_proofs_digest=proof_digest
        )
    ):
        return HarnessRegistryRefresh(snapshot=snapshot, status="current")
    before_lock = _read_valid_snapshot(path)
    with _registry_refresh_lock(path):
        locked_observed = (now or datetime.now(UTC)).astimezone(UTC)
        proofs, proof_digest = _load_gateway_smoke_proofs(proof_path, seed_proof_path)
        if not force and (
            snapshot := _read_current_snapshot(
                path,
                now=locked_observed,
                smoke_proofs_digest=proof_digest,
            )
        ):
            return HarnessRegistryRefresh(snapshot=snapshot, status="current")
        retained = _read_valid_snapshot(path)
        try:
            snapshot = discover_harness_registry(generated_at=locked_observed)
            proofs, proof_digest = _load_gateway_smoke_proofs(
                proof_path, seed_proof_path
            )
            _apply_gateway_smoke_proofs(snapshot, proofs)
            snapshot["smoke_proofs_digest"] = proof_digest
            snapshot["digest"] = _snapshot_digest(snapshot)
        except Exception as exc:
            _, current_proof_digest = _load_gateway_smoke_proofs(
                proof_path, seed_proof_path
            )
            latest = _read_current_snapshot(
                path,
                now=locked_observed,
                smoke_proofs_digest=current_proof_digest,
            )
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
    "SMOKE_PROOF_SCHEMA_VERSION",
    "SOURCE_COMMAND",
    "GatewaySmokeProof",
    "HarnessRegistryRefresh",
    "HarnessRegistryRow",
    "HarnessRegistryView",
    "discover_harness_registry",
    "gateway_smoke_proof_from_trial_result",
    "record_gateway_smoke_proof",
    "refresh_harness_registry",
    "write_harness_registry",
]
