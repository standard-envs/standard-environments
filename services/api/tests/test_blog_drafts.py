"""Unit checks for draft token authorization."""

import jwt
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from ge_api.services import blog_drafts
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal, Role


def settings_with_secret(secret):
    """Use a synthetic secret without loading machine settings."""
    return ApiSettings.model_construct(blog_draft_signing_secret=secret)


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.LAB])
def test_nonoperators_cannot_mint_draft_tokens(role):
    """Contributor and lab accounts cannot receive a private draft token."""
    with pytest.raises(HTTPException) as caught:
        blog_drafts.issue_token(
            Principal(user_id="reader", role=role),
            settings_with_secret(SecretStr("k" * 32)),
        )
    assert caught.value.status_code == 403


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
def test_operator_draft_tokens_name_their_subject_and_audience(role):
    """An operator receives a signed draft-only token naming their account."""
    issued = blog_drafts.issue_token(
        Principal(user_id="operator", role=role),
        settings_with_secret(SecretStr("k" * 32)),
    )
    token = issued["token"]
    assert isinstance(token, str)
    claims = jwt.decode(
        token,
        "k" * 32,
        algorithms=["HS256"],
        audience="ge-blog-drafts",
        issuer="ge-api",
    )
    assert claims["sub"] == "operator"
    assert claims["exp"] == issued["expires_at"]
    assert "role" not in claims


@pytest.mark.parametrize("secret", [None, SecretStr("short")])
def test_unconfigured_draft_signing_is_unavailable(secret):
    """Operators cannot mint draft access when its signing key is unavailable."""
    with pytest.raises(HTTPException) as caught:
        blog_drafts.issue_token(
            Principal(user_id="operator", role=Role.ADMIN), settings_with_secret(secret)
        )
    assert caught.value.status_code == 503
