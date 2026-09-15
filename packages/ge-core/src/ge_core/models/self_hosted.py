"""Self-hosted endpoint vocabulary: enums plus the alias and port-range
derivations every other layer reads (ticket 144, ADR-0006)."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from urllib.parse import unquote, urlsplit
from uuid import UUID

from ge_core.models.model_shapes import is_self_hosted_alias

__all__ = [
    "DEFAULT_LOCAL_PORTS",
    "EndpointAccess",
    "EndpointStatus",
    "PortRange",
    "ServerKind",
    "address_is_public",
    "gateway_alias",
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
_SLUG_MAX = 50


def gateway_alias(endpoint_id: UUID, model_id: str) -> str:
    """Slash-free LiteLLM ``model_name`` (Codex keeps only the last slash
    segment); ids that normalise to one slug get a digest suffix."""
    if not model_id or not model_id.isascii():
        raise ValueError("model id must be nonempty ASCII")
    lowered = model_id.casefold()
    slug = _SLUG_JUNK.sub("-", lowered).strip("-.")
    slug = re.sub(r"-{2,}", "-", slug)[:_SLUG_MAX].rstrip("-.")
    if not slug or not slug[0].isalnum():
        slug = "model"
    if slug != model_id:
        digest = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:8]
        slug = f"{slug}-{digest}"
    alias = f"sh-{endpoint_id.hex[:8]}-{slug}"
    if not is_self_hosted_alias(alias):
        raise ValueError(f"derived alias {alias!r} fails the reviewed shape")
    return alias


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


def address_is_public(address: str) -> bool:
    """Globally routable, and not loopback/private/link-local/multicast."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return parsed.is_global and not parsed.is_multicast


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
