"""The signed claim every call to the refinement service carries (ADR-0086): who is
looking, at whose workflows, and whether they may act."""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import batched
from uuid import UUID, uuid4

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from ge_api.services.signed_tokens import ISSUER

HEADER = "X-Refinement-Claim"
AUDIENCE = "ge-refinement"
#: Raised, here and in the service, when the claim's fields change.
VERSION = 1
#: How long a claim is good for; the service refuses a longer one.
CLAIM_SECONDS = 300
#: How many ids fit: the service's web server refuses headers past about 16 KB, and a
#: claim for 200 is 10.8 KB (measured 2026-12-22, STA-1370). More take another call.
WORKFLOWS_PER_CLAIM = 200


@dataclass(frozen=True)
class OwnedWorkflows:
    """Workflows of one owner, no more than one claim carries.

    *may_act* narrows an owner's claim to read-only. It never grants action.
    """

    owner_id: str
    workflow_ids: tuple[UUID, ...]
    may_act: bool | None = None


def for_claims(rows: Iterable[tuple[str, UUID]]) -> list[OwnedWorkflows]:
    """Each (owner, workflow) of *rows*, in one entry for each claim to sign."""
    owned: defaultdict[str, list[UUID]] = defaultdict(list)
    for owner_id, workflow_id in rows:
        owned[owner_id].append(workflow_id)
    return [
        OwnedWorkflows(owner_id, part)
        for owner_id, ids in owned.items()
        for part in batched(ids, WORKFLOWS_PER_CLAIM)
    ]


def private_key(pem: str) -> Ed25519PrivateKey:
    """The key a PEM text holds, or ValueError when it is not an Ed25519 one."""
    try:
        key = load_pem_private_key(pem.encode(), password=None)
    except (TypeError, UnsupportedAlgorithm) as exc:
        raise ValueError("an encrypted or unknown key") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("not an Ed25519 key")
    return key


def key_id(key: Ed25519PublicKey) -> str:
    """The id both sides work out from a public key's 32 bytes."""
    return hashlib.sha256(key.public_bytes_raw()).hexdigest()[:16]


def sign(viewer_id: str, workflows: OwnedWorkflows, key: Ed25519PrivateKey) -> str:
    """A new claim that *viewer_id* may see *workflows*, and act if they own them."""
    now = int(time.time())
    # A caller can only narrow an owner's claim. A viewer who is not the owner
    # stays read-only whatever the caller asks.
    effective_may_act = (viewer_id == workflows.owner_id) and (
        True if workflows.may_act is None else workflows.may_act
    )
    claim = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "version": VERSION,
        "sub": viewer_id,
        "owner": workflows.owner_id,
        "workflows": [str(workflow_id) for workflow_id in workflows.workflow_ids],
        "may_act": effective_may_act,
        "iat": now,
        "exp": now + CLAIM_SECONDS,
        "jti": str(uuid4()),
    }
    head = {"kid": key_id(key.public_key())}
    return jwt.encode(claim, key, algorithm="EdDSA", headers=head)
