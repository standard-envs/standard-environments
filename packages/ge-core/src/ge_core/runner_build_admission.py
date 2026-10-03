"""Evaluator signatures authorize runner builds independently of Temporal clients."""

from __future__ import annotations

import base64
import json
import stat
import time
from dataclasses import replace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from ge_core.config import get_settings
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import RunnerPublicationConfigurationError

ADMISSION_LIFETIME_SECONDS = 3600


def _payload(request: RunnerImageRequest) -> bytes:
    """Bind the full build identity and expiry, outside the singleton identity."""
    return json.dumps(
        {
            "version": 1,
            "provider": request.provider,
            "repository": request.repository,
            "contract": request.contract,
            "source_commit": request.source_commit,
            "authority": request.authority,
            "expires_at": request.admission_expires_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def admission_public_key() -> Ed25519PublicKey:
    """Only the signing controller receives the evaluator's public admission key."""
    path = get_settings().runner_publication.admission_public_key_file
    try:
        if path is None:
            raise ValueError("runner admission public key is unset")
        key = serialization.load_pem_public_key(path.read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("runner admission public key must be Ed25519")
        return key
    except (OSError, ValueError) as exc:
        raise RunnerPublicationConfigurationError(
            "runner admission key configuration is invalid"
        ) from exc


def authorize_request(
    request: RunnerImageRequest, key: Ed25519PrivateKey, *, expires_at: int
) -> RunnerImageRequest:
    """Sign exactly the worker's expected contract and committed source identity."""
    unsigned = replace(request, admission_expires_at=expires_at, admission_signature="")
    return replace(
        unsigned,
        admission_signature=base64.b64encode(key.sign(_payload(unsigned))).decode(
            "ascii"
        ),
    )


def issue_build_admission(request: RunnerImageRequest) -> RunnerImageRequest:
    """Only the evaluator worker reads the mode-0600 admission private key."""
    path = get_settings().runner_publication.admission_signing_key_file
    try:
        if path is None or stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise ValueError("runner admission private key is unset or not mode 0600")
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("runner admission private key must be Ed25519")
        return authorize_request(
            request, key, expires_at=int(time.time()) + ADMISSION_LIFETIME_SECONDS
        )
    except (OSError, ValueError, TypeError) as exc:
        raise RunnerPublicationConfigurationError(
            "runner admission private key configuration is invalid"
        ) from exc


def verify_build_admission(
    request: RunnerImageRequest, *, now: int | None = None
) -> None:
    """Refuse unauthorized or expired input before registry or cloud operations."""
    current = int(time.time()) if now is None else now
    if (
        type(request.admission_expires_at) is not int
        or not current
        < request.admission_expires_at
        <= current + ADMISSION_LIFETIME_SECONDS + 60
    ):
        raise RunnerPublicationConfigurationError(
            "runner admission is missing or expired"
        )
    try:
        signature = base64.b64decode(request.admission_signature, validate=True)
        admission_public_key().verify(signature, _payload(request))
    except (ValueError, TypeError, InvalidSignature) as exc:
        raise RunnerPublicationConfigurationError(
            "runner admission signature is invalid"
        ) from exc
