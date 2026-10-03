"""Builder signatures authenticate publications independently of Temporal clients."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
from dataclasses import asdict, replace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from ge_core.config import get_settings
from ge_core.runner_images import RunnerImagePublication, RunnerImageRequest


class RunnerPublicationConfigurationError(ValueError):
    """Publication trust needs an operator configuration repair, not a build retry."""


def publication_authority(key: Ed25519PublicKey) -> str:
    """Scope workflow identities to the configured external verification authority."""
    return hashlib.sha256(key.public_bytes_raw()).hexdigest()


def public_key() -> Ed25519PublicKey:
    """Load runtime trust from a file outside the workflow namespace."""
    path = get_settings().runner_publication.public_key_file
    try:
        if path is None:
            raise ValueError("GE_RUNNER_PUBLICATION__PUBLIC_KEY_FILE is unset")
        key = serialization.load_pem_public_key(path.read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("public key must be Ed25519 PEM")
        return key
    except (OSError, ValueError) as exc:
        raise RunnerPublicationConfigurationError(
            f"runner publication configuration: {exc}"
        ) from exc


def signing_key(request: RunnerImageRequest | None = None) -> Ed25519PrivateKey:
    """Only the build worker reads the private PEM, before executing source."""
    verification = public_key()
    path = get_settings().runner_publication.signing_key_file
    try:
        if path is None:
            raise ValueError("GE_RUNNER_PUBLICATION__SIGNING_KEY_FILE is unset")
        if stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise ValueError("runner signing key must be mode 0600")
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("signing key must be Ed25519 PEM")
        authority = publication_authority(key.public_key())
        if authority != publication_authority(verification) or (
            request is not None and authority != request.authority
        ):
            raise ValueError(
                "runner signing authority differs from the request or runtime trust"
            )
        return key
    except (OSError, ValueError, TypeError) as exc:
        raise RunnerPublicationConfigurationError(
            f"runner publication configuration: {exc}"
        ) from exc


def _payload(publication: RunnerImagePublication) -> bytes:
    """Canonical bytes bind every build fact and immutable digest to this version."""
    value = asdict(publication)
    value.pop("signature")
    value["request"].pop("admission_expires_at", None)
    value["request"].pop("admission_signature", None)
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sign_publication(
    request: RunnerImageRequest, digest: str, key: Ed25519PrivateKey
) -> RunnerImagePublication:
    """Mint a receipt only after a clean snapshot build and immutable inspection."""
    if request.authority != publication_authority(key.public_key()):
        raise ValueError("runner signing authority differs from the request")
    receipt = RunnerImagePublication(request, digest)
    return replace(
        receipt, signature=base64.b64encode(key.sign(_payload(receipt))).decode("ascii")
    )


def verify_publication(
    publication: RunnerImagePublication, key: Ed25519PublicKey
) -> bool:
    """Neither an unsigned workflow result nor altered signed facts authorize reuse."""
    if (
        publication.version != 2
        or publication.request.authority != publication_authority(key)
    ):
        return False
    try:
        signature = base64.b64decode(publication.signature, validate=True)
        key.verify(signature, _payload(publication))
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True
