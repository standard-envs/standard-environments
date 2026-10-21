"""Only admins and devs get the short-lived token that opens draft blog posts."""

import jwt
import pytest
from pydantic import SecretStr

from ge_api.services.blog_drafts import TOKEN_AUDIENCE, TOKEN_ISSUER, TOKEN_SECONDS
from ge_api.settings import ApiSettings
from ge_api.testing import as_user

KEY = "blog-draft-test-key-that-is-at-least-32-bytes"


@pytest.fixture
def drafts_enabled(api_app):
    """Configure the dedicated draft signing key."""
    api_app.state.api_settings = ApiSettings(blog_draft_signing_secret=SecretStr(KEY))


async def test_unconfigured_deployment_issues_no_draft_token(client, users):
    """Without a signing key the endpoint says drafts are off and mints nothing."""
    response = await client.post("/blog/draft-access", headers=as_user("dev-admin"))
    assert response.status_code == 503


@pytest.mark.parametrize("user_id", ["dev-admin", "dev-dev"])
async def test_admins_and_devs_get_a_scoped_twelve_hour_token(
    client, users, drafts_enabled, user_id
):
    """The token names only the user and its audience, and expires in twelve hours."""
    response = await client.post("/blog/draft-access", headers=as_user(user_id))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    claims = jwt.decode(
        body["token"],
        KEY,
        algorithms=["HS256"],
        audience=TOKEN_AUDIENCE,
        issuer=TOKEN_ISSUER,
    )
    assert claims["sub"] == user_id
    assert claims["exp"] - claims["iat"] == TOKEN_SECONDS == 12 * 60 * 60
    assert body["expires_at"] == claims["exp"]
    assert set(claims) == {"sub", "aud", "iss", "iat", "exp", "jti"}


@pytest.mark.parametrize("user_id", ["dev-contributor", "dev-reviewer", "dev-lab"])
async def test_other_roles_are_refused(client, users, drafts_enabled, user_id):
    """Signed-in users outside admin and dev get a 403 and no token."""
    response = await client.post("/blog/draft-access", headers=as_user(user_id))
    assert response.status_code == 403
    assert "token" not in response.json()


async def test_an_unrecognised_credential_is_refused(client, drafts_enabled):
    """A caller whose credential resolves to no one gets 401 and no token."""
    response = await client.post(
        "/blog/draft-access", headers={"Authorization": "Bearer not-a-session"}
    )
    assert response.status_code == 401
    assert "token" not in response.json()
