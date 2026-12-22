"""Google identity tokens signed by a test's own key, for the refinement routes."""

import json
import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ge_api.services import google_callers
from ge_api.settings import ApiSettings

ORIGIN = "https://app.example"
SERVICE = "service@project.iam.gserviceaccount.com"
JOB = "job@project.iam.gserviceaccount.com"
GOOGLE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
STRANGER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def trust_google_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Google's published keys hold GOOGLE alone; everything else is the library's."""
    public = GOOGLE.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    answer = SimpleNamespace(
        status=200, data=json.dumps({"key-1": public.decode()}).encode()
    )
    monkeypatch.setattr(google_callers, "Request", lambda: lambda *_, **__: answer)


def settings(**changed: str) -> ApiSettings:
    """The API's settings with both accounts and the origin named."""
    named = {
        "web_origin": ORIGIN,
        "refinement_service_account": SERVICE,
        "refinement_job_account": JOB,
    }
    return ApiSettings(_env_file=None, **{**named, **changed})


def token(key: rsa.RSAPrivateKey = GOOGLE, **changed: Any) -> str:
    """A token with the claims Google's metadata server gives, *changed*."""
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": ORIGIN,
        "azp": "1234567890",
        "sub": "1234567890",
        "email": SERVICE,
        "email_verified": True,
        "iat": now - 60,
        "exp": now + 3540,
    }
    return jwt.encode(
        {**claims, **changed}, key, algorithm="RS256", headers={"kid": "key-1"}
    )
