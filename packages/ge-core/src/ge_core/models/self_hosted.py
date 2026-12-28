"""Self-hosted endpoint vocabulary: enums plus the alias and port-range
derivations every other layer reads (ticket 144, ADR-0006)."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from urllib.parse import unquote, urlsplit
from uuid import UUID

from ge_cli_core.models.model_shapes import is_self_hosted_alias

#: Postgres btree rows hold 2704 bytes; a 3,000-byte id failed pk_endpoint_models
#: (measured 2026-11-28). The row adds 32, so 2,600 leaves room.
MODEL_ID_MAX_BYTES = 2600

__all__ = [
    "DEFAULT_LOCAL_PORTS",
    "MODEL_ID_MAX_BYTES",
    "EndpointAccess",
    "EndpointStatus",
    "PortRange",
    "ServerKind",
    "address_is_public",
    "alias_fits",
    "gateway_alias",
    "legacy_gateway_alias",
    "validate_public_base_url",
]


class EndpointAccess(StrEnum):
    """How the platform reaches the server."""

    #: The user runs the connector; we allocated the relay port it fills.
    RELAY = "relay"
    #: The user exposed it themselves and pasted a public HTTPS origin.
    PUBLIC_URL = "public_url"


class ServerKind(StrEnum):
    """Detected by probing, never asserted by the user (ticket 144 probes)."""

    LMSTUDIO = "lmstudio"
    OLLAMA = "ollama"
    #: Unsloth Studio's UI backend: ``/v1/status`` plus ``quant`` per model.
    UNSLOTH_STUDIO = "unsloth_studio"
    VLLM = "vllm"
    LITELLM = "litellm"
    #: A bare ``llama-server``: generic ``/v1/models`` plus ``/props``.
    LLAMACPP = "llamacpp"
    #: Answers ``/v1/models`` and nothing more specific.
    OPENAI_COMPATIBLE = "openai_compatible"


class EndpointStatus(StrEnum):
    PENDING = "pending"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    REVOKED = "revoked"


#: The port each server kind listens on by default (first-party docs).
DEFAULT_LOCAL_PORTS = MappingProxyType(
    {
        ServerKind.LMSTUDIO: 1234,
        ServerKind.OLLAMA: 11434,
        ServerKind.UNSLOTH_STUDIO: 8888,
        ServerKind.VLLM: 8000,
        ServerKind.LITELLM: 4000,
        ServerKind.LLAMACPP: 8080,
    }
)

_SLUG_JUNK = re.compile(r"[^a-z0-9.-]+")
_LEGACY_SLUG_MAX = 50
#: The alias pattern admits 61 characters after `sh-<ep8>-`; 9 stay free for a digest.
_TAIL_MAX = 61
_DIGEST_TAIL = 9


def _slug(text: str) -> str:
    slug = _SLUG_JUNK.sub("-", text.casefold()).strip("-.")
    return re.sub(r"-{2,}", "-", slug)


def _readable_alias(endpoint_id: UUID, model_id: str, quantization: str | None) -> str:
    if not model_id or not model_id.isascii():
        raise ValueError("model id must be nonempty ASCII")
    slug = _slug(model_id)
    quant = _slug(quantization) if quantization else ""
    if quant and slug.endswith(f"-{quant}"):
        slug = slug[: -len(quant) - 1]
    budget = _TAIL_MAX - _DIGEST_TAIL - (len(quant) + 1 if quant else 0)
    slug = slug[: max(budget, 0)].rstrip("-.")
    if not slug or not slug[0].isalnum():
        slug = "model"
    tail = f"{slug}-{quant}" if quant else slug
    return f"sh-{endpoint_id.hex[:8]}-{tail}"


def _digest(model_id: str, quantization: str | None) -> str:
    key = f"{model_id}\0{quantization or ''}".encode()
    return hashlib.sha256(key).hexdigest()[:8]


def gateway_alias(
    endpoint_id: UUID,
    model_id: str,
    quantization: str | None = None,
    *,
    taken: Collection[str] = (),
) -> str:
    """Slash-free LiteLLM ``model_name`` naming the model and its build; a digest
    is added only when another row already holds the readable name."""
    base = _readable_alias(endpoint_id, model_id, quantization)
    alias = f"{base}-{_digest(model_id, quantization)}" if base in taken else base
    if alias in taken:
        raise ValueError(f"derived alias {alias!r} is already taken")
    if not is_self_hosted_alias(alias):
        raise ValueError(f"derived alias {alias!r} fails the reviewed shape")
    return alias


def alias_fits(
    alias: str, endpoint_id: UUID, model_id: str, quantization: str | None
) -> bool:
    """Whether *alias* is what `gateway_alias` gives this model and build."""
    base = _readable_alias(endpoint_id, model_id, quantization)
    return alias in (base, f"{base}-{_digest(model_id, quantization)}")


def legacy_gateway_alias(endpoint_id: UUID, model_id: str) -> str:
    """The pre-quant derivation, kept to recognise rows named before it changed."""
    if not model_id or not model_id.isascii():
        raise ValueError("model id must be nonempty ASCII")
    slug = _slug(model_id)[:_LEGACY_SLUG_MAX].rstrip("-.")
    if not slug or not slug[0].isalnum():
        slug = "model"
    if slug != model_id:
        digest = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:8]
        slug = f"{slug}-{digest}"
    return f"sh-{endpoint_id.hex[:8]}-{slug}"


@dataclass(frozen=True)
class PortRange:
    """Inclusive TCP port range the relay may assign (settings, not code)."""

    first: int
    last: int

    def __post_init__(self) -> None:
        if not 1024 < self.first <= self.last <= 65535:
            raise ValueError("relay port range must be within 1025-65535 and ordered")

    @classmethod
    def parse(cls, value: str) -> PortRange:
        first, sep, last = value.strip().partition("-")
        if not sep or not first.isdigit() or not last.isdigit():
            raise ValueError("relay port range must look like 20000-20999")
        return cls(int(first), int(last))

    def __contains__(self, port: object) -> bool:
        return isinstance(port, int) and self.first <= port <= self.last

    def __len__(self) -> int:
        return self.last - self.first + 1

    def ports(self) -> range:
        return range(self.first, self.last + 1)


#: Non-public IPv6 prefixes rejected regardless of stdlib `is_global` gaps:
#: NAT64 (RFC 6052/8215), IPv4-compatible, IPv4-translated SIIT, and site-local.
_NON_PUBLIC_V6 = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("::/96"),
    ipaddress.IPv6Network("::ffff:0:0:0/96"),
    ipaddress.IPv6Network("fec0::/10"),
)


def address_is_public(address: str) -> bool:
    """Globally routable unicast, rejecting private, multicast, reserved,
    scoped, NAT64, IPv4-compatible, IPv4-translated, and site-local ranges."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if not parsed.is_global or parsed.is_multicast or parsed.is_reserved:
        return False
    return not (
        isinstance(parsed, ipaddress.IPv6Address)
        and (
            parsed.scope_id is not None
            or any(parsed in network for network in _NON_PUBLIC_V6)
        )
    )


def validate_public_base_url(value: str) -> str:
    """Pasted-URL policy (ADR-0006): HTTPS origin plus optional path, no
    userinfo/query/fragment/traversal; a literal host must be public."""
    parsed = urlsplit(value.strip())
    path = unquote(parsed.path)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "%" in parsed.path
        or "\\" in path
        or "//" in path
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError("endpoint URL must be an HTTPS origin with an optional path")
    host = parsed.hostname
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if host.casefold() in {"localhost", "localhost.localdomain"} or host.endswith(
            (".local", ".internal", ".localhost")
        ):
            raise ValueError("endpoint URL host must be publicly resolvable") from None
    else:
        if not address_is_public(str(literal)):
            raise ValueError("endpoint URL literal host must be globally routable")
    return value.strip().rstrip("/")
