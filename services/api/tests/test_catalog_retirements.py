"""Provider retirements across persisted and live model catalogs."""

from uuid import uuid4

from ge_api.db.tables import UserCredential
from ge_api.services import api_proxy
from ge_core.models.credential import CredentialProvider


def test_proxy_omits_retired_models_from_old_and_new_listings():
    """Saved proxy IDs and fresh listings must agree about retired models."""
    names = [
        "claude-3-5-haiku-20241022",
        "claude-3-7-sonnet-20250219",
        "claude-sonnet-4-5",
        "claude-haiku-4-5-20251001",
        "claude-sonnet-5-6",
        "claude-custom",
    ]
    url = "https://proxy.example.org"
    key = UserCredential(
        credential_id=uuid4(),
        provider=CredentialProvider.ANTHROPIC,
        proxy_url=url,
        proxy_listed_at=None,
        proxy_capabilities=None,
        proxy_models=names,
    )
    saved = names.copy()
    expected = names[3:]
    for catalog in (
        api_proxy.proxy_catalog(key),
        api_proxy.make_catalog(key.provider, url, names, None),
    ):
        assert [m.provider_model_id for m in catalog.models] == expected
        assert catalog.provider_total == 3
    assert key.proxy_models == saved
