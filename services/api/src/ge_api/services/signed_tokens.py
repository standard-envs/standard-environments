"""Short-lived HS256 tokens the API signs: Zero replica reads and blog drafts."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
from fastapi import HTTPException
from pydantic import SecretStr

ISSUER = "ge-api"


def signing_key(secret: SecretStr | None, *, unset: str, short: str) -> str:
    """The key, or 503 with `unset` when absent and `short` when under 32 bytes."""
    if secret is None:
        raise HTTPException(503, unset)
    key = secret.get_secret_value()
    if len(key.encode()) < 32:
        raise HTTPException(503, short)
    return key


def mint(subject: str, audience: str, seconds: int, key: str) -> dict[str, str | int]:
    """A token naming only the subject, audience and lifetime, plus its expiry."""
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=seconds)
    claims = {
        "sub": subject,
        "aud": audience,
        "iss": ISSUER,
        "iat": now,
        "exp": expires,
    }
    token = jwt.encode({**claims, "jti": str(uuid4())}, key, algorithm="HS256")
    return {"token": token, "expires_at": int(expires.timestamp())}
