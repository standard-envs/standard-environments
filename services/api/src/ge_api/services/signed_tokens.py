"""HS256 tokens the API signs: Zero replica reads, blog drafts and blog review links."""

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


def bearer(authorization: str) -> str:
    """The token of a `Bearer` header, or ""."""
    scheme, _, token = authorization.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def verified(
    token: str, key: str, audience: str, required: list[str], issuer: str = ISSUER
) -> dict:
    """The claims of an HS256 token signed with `key` for `audience` by `issuer`.

    Raises jwt.PyJWTError; each caller answers it with its own 401."""
    return jwt.decode(
        token,
        key,
        algorithms=["HS256"],
        audience=audience,
        issuer=issuer,
        options={"require": required},
    )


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


def mint_without_expiry(
    subject: str, audience: str, key: str, claims: dict[str, str]
) -> str:
    """A token with no `exp`, for a link whose validity lives in the database."""
    body = {"sub": subject, "aud": audience, "iss": ISSUER, "iat": datetime.now(UTC)}
    return jwt.encode({**claims, **body, "jti": str(uuid4())}, key, algorithm="HS256")
