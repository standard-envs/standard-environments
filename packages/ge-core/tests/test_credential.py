from __future__ import annotations

from collections.abc import Callable

import pytest

from ge_core.models.credential import (
    PROVIDER_CREDENTIAL_ENV_NAMES,
    PROVIDER_ENV_SURFACE,
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    CredentialShapeRejected,
    env_for,
    reject_wrong_antigravity_token,
)
from ge_core.models.market import CredentialSource


def test_openrouter_materializes_only_openrouter_api_key() -> None:
    secret = "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m"

    material = env_for(CredentialProvider("openrouter"), CredentialKind.API_KEY, secret)

    assert material.env == {"OPENROUTER_API_KEY": secret}
    assert material.unset == frozenset(
        {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE"}
    )
    assert material.source is CredentialSource.BYO_API_KEY
    assert "OPENROUTER_API_KEY" in PROVIDER_ENV_SURFACE
    assert "OPENROUTER_BASE_URL" in PROVIDER_ENV_SURFACE
    assert "OPENROUTER_API_KEY" in PROVIDER_CREDENTIAL_ENV_NAMES
    assert "OPENROUTER_BASE_URL" not in PROVIDER_CREDENTIAL_ENV_NAMES


def test_openrouter_is_not_classified_as_openai_or_oauth() -> None:
    provider = CredentialProvider("openrouter")

    assert provider is not CredentialProvider.OPENAI
    with pytest.raises(CredentialNotMaterialisable):
        env_for(provider, CredentialKind.OAUTH_SUBSCRIPTION, "not-an-oauth-token")


def test_openrouter_material_repr_and_ambient_application_are_secret_free() -> None:
    secret = "sk-or-v1-production-shaped-Zq7Wm2pQw8Ex2m"
    material = env_for(CredentialProvider("openrouter"), CredentialKind.API_KEY, secret)

    inherited = {
        "OPENAI_API_KEY": "host-openai-key",
        "OPENAI_BASE_URL": "https://host.invalid/v1",
        "OPENAI_API_BASE": "https://host.invalid/legacy",
        "OPENROUTER_BASE_URL": "https://operator.example/v1",
    }
    applied = material.apply(inherited)

    assert applied == {
        "OPENROUTER_API_KEY": secret,
        "OPENROUTER_BASE_URL": "https://operator.example/v1",
    }
    assert secret not in repr(material)
    assert secret not in str(material)


# --- LiteLLM-gateway-only providers (460 generalizes 425's CheaperInference
# case to every provider a row names, DeepSeek included) ---------------------


@pytest.mark.parametrize(
    "provider", [CredentialProvider.CHEAPERINFERENCE, CredentialProvider.DEEPSEEK]
)
def test_gateway_only_providers_never_materialize_their_raw_key(
    provider: CredentialProvider,
) -> None:
    """The whole point of `LITELLM_BYOK` (460's acceptance b): the raw key
    never reaches Harbor, because `env_for` refuses to hand it out at all."""
    with pytest.raises(CredentialNotMaterialisable):
        env_for(provider, CredentialKind.API_KEY, "sk-should-never-reach-an-agent")


def test_deepseek_has_a_human_display_name() -> None:
    from ge_core.models.credential import provider_display_name

    assert provider_display_name(CredentialProvider.DEEPSEEK) == "DeepSeek"


def test_gateway_only_providers_derive_from_the_litellm_byok_rows() -> None:
    """A provider whose every keyed row is ``LITELLM_BYOK`` is gateway-only;
    one that also has a direct row (OpenRouter) is not swept in."""
    import dataclasses

    from ge_cli_core.models.model_providers import (
        MODEL_PROVIDERS,
        DeliveryMode,
        gateway_only_credential_providers,
    )

    assert gateway_only_credential_providers() == frozenset(
        {
            CredentialProvider.CHEAPERINFERENCE,
            CredentialProvider.DEEPSEEK,
            CredentialProvider.GRADIATED,
        }
    )
    byok_openrouter = dataclasses.replace(
        MODEL_PROVIDERS["openrouter"],
        id="byok-openrouter",
        delivery=DeliveryMode.LITELLM_BYOK,
    )
    rows = (*MODEL_PROVIDERS.values(), byok_openrouter)
    assert CredentialProvider.OPENROUTER not in gateway_only_credential_providers(rows)
    alone = (byok_openrouter,)
    assert gateway_only_credential_providers(alone) == {CredentialProvider.OPENROUTER}


def test_providers_with_their_own_materializing_case_are_not_swept_in() -> None:
    """Regression guard: the gateway-only `case` is a fallback that only
    fires for a provider with no earlier, more specific `case` -- it must
    never shadow a provider that actually hands out a usable key."""
    assert env_for(
        CredentialProvider.OPENROUTER, CredentialKind.API_KEY, "sk-or-v1-real"
    ).env == {"OPENROUTER_API_KEY": "sk-or-v1-real"}
    assert env_for(
        CredentialProvider.GOOGLE, CredentialKind.API_KEY, "AIza-real"
    ).env == {"GOOGLE_API_KEY": "AIza-real", "GEMINI_API_KEY": "AIza-real"}


# --- the Antigravity CLI credential (ticket 125 / the agy wiring) ------------


def test_antigravity_materialises_the_token_blob_and_disarms_both_redirects() -> None:
    """`agy` reads a token *file*, so the blob travels and the runner writes it.

    The `unset` list carries the whole security content of this mapping.
    `AGY_AUTH_JSON_PATH` is read before anything we set and
    `AGY_FORCE_AUTH_JSON` sends the run at the operator's own
    `~/.gemini/antigravity-cli/` token, so either one inherited from a shell
    runs a contributor's job on somebody else's subscription while the platform
    still records the contributor's tier.
    """
    token = "ya29.not-a-real-antigravity-oauth-token"

    material = env_for(
        CredentialProvider.ANTIGRAVITY, CredentialKind.OAUTH_SUBSCRIPTION, token
    )

    assert material.env == {"AGY_AUTH_JSON": token}
    assert material.unset == frozenset(
        {
            "AGY_AUTH_JSON_PATH",
            "AGY_FORCE_AUTH_JSON",
            "GOOGLE_API_KEY",
            "GEMINI_API_KEY",
        }
    )
    assert material.source is CredentialSource.BYO_OAUTH
    assert {"AGY_AUTH_JSON", "AGY_AUTH_JSON_PATH", "AGY_FORCE_AUTH_JSON"} <= (
        PROVIDER_ENV_SURFACE
    )
    # Only the blob may be *set* through a role channel. The other two are
    # process controls, and accepting a value for either would undo the mapping.
    assert "AGY_AUTH_JSON" in PROVIDER_CREDENTIAL_ENV_NAMES
    assert "AGY_AUTH_JSON_PATH" not in PROVIDER_CREDENTIAL_ENV_NAMES
    assert "AGY_FORCE_AUTH_JSON" not in PROVIDER_CREDENTIAL_ENV_NAMES


def test_antigravity_strips_inherited_gemini_keys_and_redirects() -> None:
    """The adapter forwards these from the host `os.environ` verbatim.

    `antigravity_cli.py:784-794` passes `GEMINI_API_KEY`/`GOOGLE_API_KEY`
    through to the container. They do not authenticate `agy` -- which is
    exactly what makes an inherited one dangerous: it bills a third party with
    nothing in this run's provenance pointing at it.
    """
    token = "ya29.not-a-real-antigravity-oauth-token"
    material = env_for(
        CredentialProvider.ANTIGRAVITY, CredentialKind.OAUTH_SUBSCRIPTION, token
    )

    applied = material.apply(
        {
            "GEMINI_API_KEY": "operator-gemini-key",
            "GOOGLE_API_KEY": "operator-google-key",
            "AGY_FORCE_AUTH_JSON": "1",
            "AGY_AUTH_JSON_PATH": "/operator/own-token",
            "PATH": "/usr/bin",
        }
    )

    assert applied == {"AGY_AUTH_JSON": token, "PATH": "/usr/bin"}
    assert token not in repr(material)


def test_antigravity_has_no_api_key_pair_and_says_why() -> None:
    """Measured absent, not unresearched -- the refusal must not mislabel itself."""
    with pytest.raises(CredentialNotMaterialisable, match="no API-key"):
        env_for(CredentialProvider.ANTIGRAVITY, CredentialKind.API_KEY, "sk-nope")


def test_google_oauth_stays_refused_for_its_own_reason() -> None:
    """Adding `antigravity` must not quietly redefine a stored Google row.

    A credential already registered as `google`/`oauth_subscription` was
    registered under a pair this file refuses. Making it runnable by reusing
    the pair would change what somebody consented to without them touching it.
    """
    with pytest.raises(CredentialNotMaterialisable, match="unresearched"):
        env_for(CredentialProvider.GOOGLE, CredentialKind.OAUTH_SUBSCRIPTION, "token")
    assert CredentialProvider.ANTIGRAVITY is not CredentialProvider.GOOGLE


# --- refusing the wrong Google OAuth token (the oauth_creds.json trap) -------


def _google_token(scopes: str) -> str:
    """A Google OAuth creds document with a given scope string.

    Shaped like the real thing and containing no real thing: the token values
    are obvious placeholders.
    """
    import json as _json

    return _json.dumps(
        {
            "access_token": "placeholder-not-a-real-access-token",
            "refresh_token": "placeholder-not-a-real-refresh-token",
            "scope": scopes,
            "token_type": "Bearer",
            "expiry_date": 1775000000000,
        }
    )


_GEMINI_CLI_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform "
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/userinfo.profile openid"
)

_ANTIGRAVITY_SCOPES = _GEMINI_CLI_SCOPES + (
    " https://www.googleapis.com/auth/cclog"
    " https://www.googleapis.com/auth/experimentsandconfigs"
    " https://www.googleapis.com/auth/aicode"
)


def test_a_cloud_platform_scoped_token_is_accepted_for_antigravity() -> None:
    """DISPROVEN refusal, kept inverted (2026-08-26, live).

    This test used to assert the opposite: that a gemini-cli-shaped token
    (cloud-platform scope, none of Antigravity's three) must be refused. The
    principal's real `~/.gemini/oauth_creds.json` was exactly that shape, was
    refused here, and `agy models` then authenticated with that exact file.
    agy *requests* its extra scopes at browser sign-in but does not require
    them on API calls, so their absence proves nothing. cloud-platform is the
    scope that carries the API calls; a token holding it must pass.
    """
    reject_wrong_antigravity_token(_google_token(_GEMINI_CLI_SCOPES))


def test_a_real_antigravity_scope_set_is_accepted() -> None:
    reject_wrong_antigravity_token(_google_token(_ANTIGRAVITY_SCOPES))


_NO_USABLE_SCOPES = (
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/userinfo.profile openid"
)


def test_a_google_token_with_no_usable_scope_is_refused() -> None:
    """Only a token that can drive NEITHER surface is a shape error.

    Without cloud-platform and without any Antigravity scope, `agy` falls
    through to interactive browser sign-in and a trial container burns its
    timeout with nothing naming the credential.
    """
    with pytest.raises(CredentialShapeRejected) as excinfo:
        reject_wrong_antigravity_token(_google_token(_NO_USABLE_SCOPES))

    message = str(excinfo.value)
    assert "antigravity_login" in message


def test_the_refusal_never_echoes_the_secret() -> None:
    """The reason reaches a log and an HTTP response body."""
    secret = _google_token(_NO_USABLE_SCOPES)
    with pytest.raises(CredentialShapeRejected) as excinfo:
        reject_wrong_antigravity_token(secret)

    message = str(excinfo.value)
    assert "placeholder-not-a-real-access-token" not in message
    assert "placeholder-not-a-real-refresh-token" not in message


@pytest.mark.parametrize(
    "secret",
    [
        "not-json-at-all-just-an-opaque-token-blob",
        "[]",
        '"a bare string"',
        "{}",
        '{"scope": ""}',
        '{"scope": 12345}',
    ],
)
def test_what_cannot_be_judged_is_allowed_through(secret: str) -> None:
    """A necessary condition, deliberately not a sufficient one.

    We hold no specimen of a valid `agy` token, so anything unparseable or
    without a scope string passes. Rejecting what we cannot judge would refuse
    valid credentials in order to catch invalid ones -- the wrong trade for the
    only auth path this harness has.
    """
    reject_wrong_antigravity_token(secret)


def test_any_antigravity_scope_alone_is_accepted() -> None:
    """Inverted with the cloud-platform disproof: one Antigravity scope is
    positive evidence the token was issued to Antigravity's OAuth client,
    and refusing what can authenticate is the expensive mistake."""
    partial = _NO_USABLE_SCOPES + " https://www.googleapis.com/auth/cclog"
    reject_wrong_antigravity_token(_google_token(partial))


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (CredentialProvider.OPENAI, "expiring_soon"),
        (CredentialProvider.XAI, "expiring_soon"),
        (CredentialProvider.ANTHROPIC, "expired"),
    ],
)
def test_expired_subscription_health_depends_on_refresh_support(
    provider: CredentialProvider, expected: str
) -> None:
    """Refreshable access expiry warns; an unsupported refresh still expires."""
    from datetime import UTC, datetime, timedelta

    from ge_core.models.credential import health_of

    now = datetime.now(UTC)
    assert (
        health_of(
            provider,
            CredentialKind.OAUTH_SUBSCRIPTION,
            expires_at=now - timedelta(hours=1),
            now=now,
        ).value
        == expected
    )
    assert (
        health_of(
            provider,
            CredentialKind.OAUTH_SUBSCRIPTION,
            expires_at=now - timedelta(hours=1),
            revoked_at=now,
            now=now,
        ).value
        == "revoked"
    )


def test_an_admin_key_has_no_run_path_and_reports_unsupported() -> None:
    """An admin key cannot call a model, so no run, judge or default can use it."""
    from ge_core.models.credential import (
        ADMIN_KEY_REASON,
        CredentialHealth,
        health_of,
        reject_kind_without_a_path,
    )

    with pytest.raises(CredentialNotMaterialisable) as refused:
        env_for(CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, "sk-admin-example")
    assert ADMIN_KEY_REASON in str(refused.value)
    # Registration accepts it, because Check usage reads billing with it.
    reject_kind_without_a_path(CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY)
    health = health_of(
        CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, expires_at=None
    )
    assert health is CredentialHealth.UNSUPPORTED


def test_an_api_proxy_key_has_no_run_env_and_stays_runnable() -> None:
    """A proxy key reaches a run only through its gateway route (ADR-0040), so `env_for`
    refuses it while the vault still offers, accepts and runs it."""
    from ge_cli_core.models.model_providers import PROXY_PROVIDERS
    from ge_core.models.credential import (
        RUNNABLE_HEALTH,
        health_of,
        reject_kind_without_a_path,
    )

    for provider in PROXY_PROVIDERS:
        with pytest.raises(CredentialNotMaterialisable):
            env_for(provider, CredentialKind.API_PROXY, "proxy-key-example")
        reject_kind_without_a_path(provider, CredentialKind.API_PROXY)
        health = health_of(provider, CredentialKind.API_PROXY, expires_at=None)
        assert health in RUNNABLE_HEALTH


@pytest.mark.parametrize(
    ("stored", "tail"),
    [("sk-proj…yW8A", "yW8A"), ("auth.json", None), ("…", None), ("sk-…ab", None)],
)
def test_hint_tail_is_the_four_characters_a_hint_kept(
    stored: str, tail: str | None
) -> None:
    """The last four a hint shows match a provider's masked key; others are None."""
    from ge_cli_core.scrubber import hint, hint_tail

    assert hint_tail(stored) == tail
    assert hint_tail(hint("sk-proj-" + "x" * 40 + "yW8A")) == "yW8A"


_CURSOR_LOGIN = (
    '{"accessToken":"header.payload.signature","refreshToken":"refresh.payload.sig"}'
)


def test_cursor_api_key_unsets_the_login_file() -> None:
    """A key run must not also see a login file left in the environment."""
    secret = "crsr_" + "Ab3" * 12
    material = env_for(CredentialProvider.CURSOR, CredentialKind.API_KEY, secret)

    assert material.env == {"CURSOR_API_KEY": secret}
    assert material.unset == frozenset({"CURSOR_AUTH_JSON", "CURSOR_AUTH_JSON_PATH"})
    assert material.source is CredentialSource.BYO_API_KEY
    assert "CURSOR_API_KEY" in PROVIDER_CREDENTIAL_ENV_NAMES
    applied = material.apply(
        {"CURSOR_AUTH_JSON_PATH": "/operator/auth.json", "PATH": "/usr/bin"}
    )
    assert applied == {"CURSOR_API_KEY": secret, "PATH": "/usr/bin"}


def test_cursor_login_file_unsets_the_api_key() -> None:
    """A login-file run must not also bill an inherited API key."""
    material = env_for(
        CredentialProvider.CURSOR, CredentialKind.OAUTH_SUBSCRIPTION, _CURSOR_LOGIN
    )

    assert material.env == {"CURSOR_AUTH_JSON": _CURSOR_LOGIN}
    assert material.unset == frozenset({"CURSOR_API_KEY", "CURSOR_AUTH_JSON_PATH"})
    assert material.source is CredentialSource.BYO_OAUTH
    assert "CURSOR_AUTH_JSON" in PROVIDER_ENV_SURFACE
    assert "CURSOR_AUTH_JSON_PATH" not in PROVIDER_CREDENTIAL_ENV_NAMES
    applied = material.apply({"CURSOR_API_KEY": "operator-key", "PATH": "/usr/bin"})
    assert applied == {"CURSOR_AUTH_JSON": _CURSOR_LOGIN, "PATH": "/usr/bin"}


def test_a_cursor_login_that_is_not_the_cli_json_is_refused() -> None:
    """An API key pasted into the file slot is the wrong kind."""
    from ge_core.models.credential import reject_wrong_cursor_login

    reject_wrong_cursor_login(_CURSOR_LOGIN)
    with pytest.raises(CredentialShapeRejected, match="not a Cursor login file"):
        reject_wrong_cursor_login("crsr_" + "Ab3" * 12)
    with pytest.raises(CredentialShapeRejected, match="accessToken"):
        reject_wrong_cursor_login('{"apiKey":"crsr_' + "Ab3" * 8 + '"}')


#: The fields Muse's launcher reads from a `muse login` file (fake token, 2100 expiry).
_MUSE_LOGIN = (
    '{"providers":{"meta":{"mechanism":"oauth",'
    '"access_token":"fake-sign-in-token","expires_at":4102444800}}}'
)


def test_meta_api_key_sets_the_key_and_unsets_the_base_url() -> None:
    """A key run unsets an inherited base URL and sign-in file."""
    secret = "meta_" + "Ab3" * 12
    material = env_for(CredentialProvider.META, CredentialKind.API_KEY, secret)

    assert material.env == {"META_API_KEY": secret}
    assert material.unset == frozenset(
        {"MUSE_CODE_BASE_URL", "MUSE_AUTH_JSON", "MUSE_AUTH_JSON_PATH"}
    )
    assert material.source is CredentialSource.BYO_API_KEY
    assert "META_API_KEY" in PROVIDER_CREDENTIAL_ENV_NAMES
    assert {"META_API_KEY", "MUSE_CODE_BASE_URL"} <= PROVIDER_ENV_SURFACE
    applied = material.apply(
        {
            "MUSE_CODE_BASE_URL": "https://attacker.invalid",
            "MUSE_AUTH_JSON_PATH": "/operator/auth.json",
            "PATH": "/usr/bin",
        }
    )
    assert applied == {"META_API_KEY": secret, "PATH": "/usr/bin"}


def test_a_meta_sign_in_hands_muse_its_login_file() -> None:
    """A sign-in run gets the login file and must not also see a key or base URL."""
    from ge_core.models.credential import reject_kind_without_a_path

    material = env_for(
        CredentialProvider.META, CredentialKind.OAUTH_SUBSCRIPTION, _MUSE_LOGIN
    )

    assert material.env == {"MUSE_AUTH_JSON": _MUSE_LOGIN}
    assert material.unset == frozenset(
        {"META_API_KEY", "MUSE_AUTH_JSON_PATH", "MUSE_CODE_BASE_URL"}
    )
    assert material.source is CredentialSource.BYO_OAUTH
    assert "MUSE_AUTH_JSON" in PROVIDER_CREDENTIAL_ENV_NAMES
    assert "MUSE_AUTH_JSON_PATH" in PROVIDER_ENV_SURFACE
    assert "MUSE_AUTH_JSON_PATH" not in PROVIDER_CREDENTIAL_ENV_NAMES
    applied = material.apply(
        {
            "META_API_KEY": "operator-key",
            "MUSE_CODE_BASE_URL": "https://attacker.invalid",
            "PATH": "/usr/bin",
        }
    )
    assert applied == {"MUSE_AUTH_JSON": _MUSE_LOGIN, "PATH": "/usr/bin"}
    reject_kind_without_a_path(
        CredentialProvider.META, CredentialKind.OAUTH_SUBSCRIPTION
    )


def test_a_meta_sign_in_that_is_not_a_muse_login_is_refused() -> None:
    """Save takes only an oauth sign-in with a token, which is what Muse reads."""
    from ge_core.models.credential import reject_wrong_muse_login

    reject_wrong_muse_login(_MUSE_LOGIN)
    with pytest.raises(CredentialShapeRejected, match="not a Muse Code sign-in"):
        reject_wrong_muse_login("meta_" + "Ab3" * 12)
    with pytest.raises(CredentialShapeRejected, match="mechanism"):
        reject_wrong_muse_login(_MUSE_LOGIN.replace('"oauth"', '"api_key"'))
    with pytest.raises(CredentialShapeRejected, match="access_token"):
        reject_wrong_muse_login(_MUSE_LOGIN.replace('"fake-sign-in-token"', '""'))
    with pytest.raises(CredentialShapeRejected, match="mechanism"):
        reject_wrong_muse_login('{"providers":{"openai":{"mechanism":"oauth"}}}')


def test_a_meta_sign_in_expires_when_its_file_says() -> None:
    """`expires_at` is Unix seconds; a file without a numeric one has no expiry."""
    from datetime import UTC, datetime

    from ge_core.credentials.muse_login import muse_login_expiry

    assert muse_login_expiry(_MUSE_LOGIN) == datetime(2100, 1, 1, tzinfo=UTC)
    assert (
        muse_login_expiry(_MUSE_LOGIN.replace(',"expires_at":4102444800', "")) is None
    )
    assert muse_login_expiry(_MUSE_LOGIN.replace("4102444800", '"soon"')) is None
    assert muse_login_expiry(_MUSE_LOGIN.replace("4102444800", "true")) is None
    assert muse_login_expiry("not json") is None


#: JSON nested past the parser's limit: `json.loads` raises RecursionError, which is
#: not a ValueError, so a check that catches only ValueError lets it out as a 500.
_TOO_DEEP = "[" * 100_000


def _refusing_sign_in_checks() -> list[Callable[[str], None]]:
    """The save-time checks that refuse a sign-in file they cannot read."""
    from ge_core.models.credential import (
        reject_wrong_cursor_login,
        reject_wrong_grok_session,
        reject_wrong_muse_login,
    )

    return [
        reject_wrong_grok_session,
        reject_wrong_cursor_login,
        reject_wrong_muse_login,
    ]


@pytest.mark.parametrize(
    "check", _refusing_sign_in_checks(), ids=lambda check: check.__name__
)
def test_a_sign_in_nested_too_deep_is_refused_as_a_bad_file(
    check: Callable[[str], None],
) -> None:
    """Save answers JSON nested past the parser's limit with the check's 422 refusal."""
    with pytest.raises(CredentialShapeRejected):
        check(_TOO_DEEP)


def test_json_nested_too_deep_reads_as_no_token_scope_and_no_expiry() -> None:
    """The antigravity check passes what it cannot read, as it does any non-JSON
    token, and every sign-in expiry reader returns None rather than raising."""
    from ge_core.credentials.oauth_refresh import SUBSCRIPTION_REFRESH
    from ge_core.models.credential import SIGN_IN_EXPIRY

    reject_wrong_antigravity_token(_TOO_DEEP)
    readers = [row.expiry for row in SUBSCRIPTION_REFRESH.values()]
    readers += list(SIGN_IN_EXPIRY.values())
    assert SUBSCRIPTION_REFRESH and SIGN_IN_EXPIRY
    for reader in readers:
        assert reader(_TOO_DEEP) is None, reader.__name__


def test_a_codex_file_nested_too_deep_reads_as_no_refresh_token_or_client() -> None:
    """The Codex refresh path reads JSON nested past the parser's limit, in the file
    or in a token's JWT payload, as unreadable rather than raising."""
    import base64

    from ge_core.credentials.oauth_refresh import (
        codex_client_id,
        codex_refresh_token,
        jwt_expiry,
    )

    payload = base64.urlsafe_b64encode(_TOO_DEEP.encode()).decode().rstrip("=")
    deep_jwt = f"e30.{payload}.sig"
    deep_tokens = (
        f'{{"tokens": {{"access_token": "{deep_jwt}", "id_token": "{deep_jwt}"}}}}'
    )
    assert codex_refresh_token(_TOO_DEEP) is None
    assert codex_client_id(_TOO_DEEP) is None
    assert codex_client_id(deep_tokens) is None
    assert jwt_expiry(deep_jwt) is None
