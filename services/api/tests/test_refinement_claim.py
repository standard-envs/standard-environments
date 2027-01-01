"""The claim the app signs is the one the refinement service's own examples accept."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from jwt.types import Options

from ge_api.services import refinement_claim
from ge_api.services.refinement_claim import OwnedWorkflows

EXAMPLES = json.loads(
    (Path(__file__).parent / "data" / "service-claim-vectors.json").read_text()
)


@pytest.mark.parametrize("example", EXAMPLES["public_keys"], ids=lambda key: key["id"])
def test_a_keys_id_is_the_one_the_service_works_out(example: dict[str, str]) -> None:
    """Break: hashing the PEM or the DER instead of the key's 32 bytes, so the service
    knows no key by that id."""
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(example["key"]))
    assert refinement_claim.key_id(key) == example["id"]


# The app's kinds of claim. The file's other cases are for the service's own check.
@pytest.mark.parametrize(
    "name",
    [
        "the owner",
        "someone the workflow is shared with",
        "three workflows of one owner",
    ],
)
def test_a_claim_has_the_fields_and_types_the_service_accepts(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break: a field left out or renamed, `aud` as a list, a time with a fraction, a
    viewer who may act on someone else's workflow, or another kind of signature."""
    [expected] = [
        dict(case["claims"]) for case in EXAMPLES["cases"] if case["name"] == name
    ]
    monkeypatch.setattr(refinement_claim.time, "time", lambda: expected["iat"] + 0.9)
    key = Ed25519PrivateKey.generate()
    workflows = OwnedWorkflows(
        expected["owner"], tuple(UUID(one) for one in expected["workflows"])
    )
    tokens = [
        refinement_claim.sign(expected["sub"], workflows, key) for _call in range(2)
    ]
    assert jwt.get_unverified_header(tokens[0]) == {
        "alg": "EdDSA",
        "typ": "JWT",
        "kid": refinement_claim.key_id(key.public_key()),
    }
    unchecked: Options = {"verify_aud": False, "verify_exp": False, "verify_iat": False}
    first, second = (
        jwt.decode(token, key.public_key(), algorithms=["EdDSA"], options=unchecked)
        for token in tokens
    )
    assert first.pop("jti") != second.pop("jti")
    expected.pop("jti")
    # As text, because 1 == 1.0 == True in Python and the service tells them apart.
    assert json.dumps(first, sort_keys=True) == json.dumps(expected, sort_keys=True)


@pytest.mark.parametrize(
    ("viewer", "asked", "signed"),
    [
        ("owner", None, True),
        ("owner", True, True),
        ("owner", False, False),
        ("sharee", None, False),
        ("sharee", True, False),
    ],
)
def test_a_caller_can_only_narrow_who_may_act(
    viewer: str, asked: bool | None, signed: bool
) -> None:
    """Break: a caller granting action on someone else's work, or a preview that may
    act."""
    key = Ed25519PrivateKey.generate()
    token = refinement_claim.sign(
        viewer, OwnedWorkflows("owner", ()), key, may_act=asked
    )
    claim = jwt.decode(
        token,
        key.public_key(),
        algorithms=["EdDSA"],
        audience=refinement_claim.AUDIENCE,
    )
    assert claim["may_act"] is signed
