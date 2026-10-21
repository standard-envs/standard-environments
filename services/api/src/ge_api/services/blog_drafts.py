"""Tokens that let admins and devs open the public site's draft posts."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
from fastapi import HTTPException

from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal, Role

TOKEN_AUDIENCE = "ge-blog-drafts"
TOKEN_ISSUER = "ge-api"
TOKEN_SECONDS = 12 * 60 * 60
#: Roles that may read drafts; another role is one more member here.
DRAFT_ROLES = frozenset({Role.ADMIN, Role.DEV})


def signing_key(settings: ApiSettings) -> str:
    """The configured draft signing key, or 503 when drafts are not switched on."""
    secret = settings.blog_draft_signing_secret
    key = secret.get_secret_value() if secret is not None else ""
    if len(key.encode()) < 32:
        raise HTTPException(503, "draft access is not configured")
    return key


def issue_token(principal: Principal, settings: ApiSettings) -> dict[str, str | int]:
    """Mint a twelve-hour draft token for an admin or dev; it holds no role or key."""
    if principal.role not in DRAFT_ROLES:
        raise HTTPException(403, "drafts are visible to admins and devs only")
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=TOKEN_SECONDS)
    token = jwt.encode(
        {
            "sub": principal.user_id,
            "aud": TOKEN_AUDIENCE,
            "iss": TOKEN_ISSUER,
            "iat": now,
            "exp": expires,
            "jti": str(uuid4()),
        },
        signing_key(settings),
        algorithm="HS256",
    )
    return {"token": token, "expires_at": int(expires.timestamp())}
