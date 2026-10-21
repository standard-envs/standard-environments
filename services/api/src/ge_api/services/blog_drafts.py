"""Tokens that let admins and devs open the public site's draft posts."""

from fastapi import HTTPException

from ge_api.services import signed_tokens
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal, Role

TOKEN_AUDIENCE = "ge-blog-drafts"
TOKEN_ISSUER = signed_tokens.ISSUER
TOKEN_SECONDS = 12 * 60 * 60
#: Roles that may read drafts; another role is one more member here.
DRAFT_ROLES = frozenset({Role.ADMIN, Role.DEV})


def issue_token(principal: Principal, settings: ApiSettings) -> dict[str, str | int]:
    """Mint a twelve-hour draft token for an admin or dev; it holds no role or key."""
    if principal.role not in DRAFT_ROLES:
        raise HTTPException(403, "drafts are visible to admins and devs only")
    unconfigured = "draft access is not configured"
    key = signed_tokens.signing_key(
        settings.blog_draft_signing_secret, unset=unconfigured, short=unconfigured
    )
    return signed_tokens.mint(principal.user_id, TOKEN_AUDIENCE, TOKEN_SECONDS, key)
