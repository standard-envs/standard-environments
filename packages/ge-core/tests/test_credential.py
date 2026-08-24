from __future__ import annotations

import pytest

from ge_core.models.credential import (
    PROVIDER_CREDENTIAL_ENV_NAMES,
    PROVIDER_ENV_SURFACE,
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    env_for,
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
