"""Trusted native task-pairing profiles; discovery metadata grants no admission.
API consumers must resolve caller visibility and live routing separately.
"""

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from ge_core.harbor.custom_agents import ModelAPIOperation, custom_agent_binding

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
SourceDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class NativeLaunchRefused(ValueError):
    """No retained profile authorizes the requested native pairing."""


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Pairing(_FrozenModel):
    harness: str = Field(min_length=1)
    task_digest: Digest
    adapter_sha256: SourceDigest
    images: tuple[tuple[str, str], ...] = Field(min_length=1)
    model: str = Field(min_length=1)
    model_api_operation: ModelAPIOperation
    environment: Literal["docker", "gcpbatch"]

    @field_validator("images")
    @classmethod
    def ordered_images(
        cls, value: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, str], ...]:
        return validate_native_images(value)


def validate_native_images(
    value: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    services = set()
    for service, image in value:
        if not service.strip() or service in services:
            raise ValueError("image service names must be nonempty and unique")
        services.add(service)
        if not re.fullmatch(r"(?:[a-z0-9][a-z0-9._:/-]*@)?sha256:[0-9a-f]{64}", image):
            raise ValueError("native images must use immutable SHA-256 identities")
    return tuple(sorted(value))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate profile kwargs key")
        result[key] = value
    return result


_ROUTE_OR_SECRET_FIELDS = frozenset(
    {
        "api_key",
        "api_base",
        "base_url",
        "access_token",
        "refresh_token",
        "password",
        "secret",
        "token",
        "authorization",
        "headers",
        "extra_headers",
        "extra_env",
        "env",
        "import_path",
        "model",
        "model_name",
    }
)


def _validate_nonsecret_options(value: Any) -> None:
    if isinstance(value, list):
        for item in value:
            _validate_nonsecret_options(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            normalized = key.lower()
            if normalized in _ROUTE_OR_SECRET_FIELDS or normalized.endswith(
                ("_api_key", "_base_url")
            ):
                raise ValueError(
                    "profile kwargs cannot override model routes or credentials"
                )
            if normalized.endswith("_url"):
                url = urlsplit(item if isinstance(item, str) else "")
                if (
                    url.scheme not in {"http", "https"}
                    or not url.hostname
                    or url.username
                    or url.password
                    or url.query
                    or url.fragment
                ):
                    raise ValueError(
                        "profile service URL must be HTTP(S) "
                        "without embedded credentials"
                    )
            _validate_nonsecret_options(item)


class NativeLaunchProfile(_Pairing):
    task_tree_digest: Digest
    upstream_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    agent_kwargs_json: str = "{}"

    @field_validator("agent_kwargs_json")
    @classmethod
    def canonical_kwargs(cls, value: str) -> str:
        kwargs = json.loads(value, object_pairs_hook=_unique_json_object)
        if not isinstance(kwargs, dict):
            raise ValueError("native profile kwargs must be a JSON object")
        return _canonical_json(kwargs)

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        binding = custom_agent_binding(self.harness)
        if binding is None:
            raise ValueError("native harness has no approved binding")
        if binding.model_api_operation != self.model_api_operation:
            raise ValueError("native profile model API operation differs from binding")
        kwargs = json.loads(self.agent_kwargs_json)
        if kwargs.keys() - binding.profile_kwargs:
            raise ValueError("unsupported native profile kwargs")
        _validate_nonsecret_options(kwargs)
        if self.environment == "gcpbatch" and any(
            "@" not in image for _, image in self.images
        ):
            raise ValueError("cloud profiles require registry-addressable images")
        return self

    @property
    def profile_id(self) -> str:
        payload = _canonical_json(self.model_dump(mode="json"))
        return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()

    def agent_entry(self) -> dict[str, Any]:
        binding = custom_agent_binding(self.harness)
        if binding is None:
            raise NativeLaunchRefused("native harness has no approved binding")
        return {
            "name": binding.name,
            "import_path": binding.import_path,
            "model_name": self.model,
            "kwargs": json.loads(self.agent_kwargs_json),
        }


class NativeLaunchEvidence(_FrozenModel):
    profile_id: Digest
    trial_id: str = Field(min_length=1)
    trial_result_digest: Digest
    recorded_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def valid_lifetime(self) -> Self:
        if self.expires_at <= self.recorded_at:
            raise ValueError("evidence expiry must follow its recording time")
        return self


class NativeLaunchRecord(_FrozenModel):
    profile: NativeLaunchProfile
    evidence: NativeLaunchEvidence

    @model_validator(mode="after")
    def bound_identity(self) -> Self:
        if self.evidence.profile_id != self.profile.profile_id:
            raise ValueError("evidence identity differs from native profile")
        return self


class NativeLaunchRegistry(_FrozenModel):
    schema_version: Literal[1] = 1
    records: tuple[NativeLaunchRecord, ...] = ()

    @model_validator(mode="after")
    def unique_profiles(self) -> Self:
        identities = [record.profile.profile_id for record in self.records]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate native profile records")
        return self


class NativeLaunchRequest(_Pairing):
    profile_id: Digest | None = None


def load_native_launch_registry(path: Path) -> NativeLaunchRegistry:
    """Load operator-owned profiles; an absent registry admits no native pairing."""
    try:
        payload = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return NativeLaunchRegistry()
    except (OSError, ValueError) as exc:
        raise NativeLaunchRefused("native launch registry cannot be read") from exc
    try:
        data = json.loads(payload, object_pairs_hook=_unique_json_object)
        if (
            not isinstance(data, dict)
            or not {"schema_version", "records"} <= data.keys()
        ):
            raise ValueError("missing registry envelope")
        return NativeLaunchRegistry.model_validate(data)
    except ValueError as exc:
        raise NativeLaunchRefused("native launch registry is invalid") from exc


def resolve_native_launch(
    registry: NativeLaunchRegistry,
    request: NativeLaunchRequest,
    *,
    now: datetime,
) -> NativeLaunchProfile:
    """Match an exact pairing before any credential or spend side effects."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("native launch time must be timezone-aware")
    binding = custom_agent_binding(request.harness)
    if binding is None:
        raise NativeLaunchRefused("native harness has no approved binding")
    matches = []
    reasons = set()
    for record in registry.records:
        profile, evidence = record.profile, record.evidence
        if profile.harness != request.harness:
            continue
        mismatches = [
            name
            for name in _Pairing.model_fields
            if getattr(profile, name) != getattr(request, name)
        ]
        if mismatches:
            reasons.update(mismatches)
            continue
        if profile.upstream_revision != binding.upstream_revision:
            reasons.add("upstream revision")
            continue
        if evidence.profile_id != profile.profile_id:
            reasons.add("evidence identity")
            continue
        if request.profile_id is not None and request.profile_id != profile.profile_id:
            reasons.add("frozen profile identity")
            continue
        if not evidence.recorded_at <= now < evidence.expires_at:
            reasons.add("evidence freshness")
            continue
        matches.append(profile)
    if len(matches) > 1:
        raise NativeLaunchRefused("ambiguous native launch profiles")
    if not matches:
        detail = ", ".join(sorted(reasons)) or "missing retained profile"
        raise NativeLaunchRefused(f"No compatible native launch profile: {detail}")
    return matches[0]
