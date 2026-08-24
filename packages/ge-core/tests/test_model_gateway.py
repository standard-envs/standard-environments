from __future__ import annotations

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest


def _gateway_module():
    return importlib.import_module("ge_core.ports.model_gateway")


def test_s1_gateway_contract_exposes_live_catalog_operation() -> None:
    module = _gateway_module()

    assert set(module.ModelGateway.__protocol_attrs__) == {"list_models"}


def test_model_credential_reference_repr_excludes_opaque_secret_reference() -> None:
    module = _gateway_module()
    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.models.market import CredentialSource

    canary = "opaque-secret-ref-canary-never-render"
    ref = module.ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="contributor",
        provider=CredentialProvider("openrouter"),
        kind=CredentialKind.API_KEY,
        secret_ref=canary,
        health=CredentialHealth.UNKNOWN,
        source=CredentialSource.BYO_API_KEY,
    )

    assert canary not in repr(ref)
    assert ref.provider is not CredentialProvider.OPENAI


@pytest.mark.parametrize(
    "url",
    [
        "http://openrouter.example/api/v1",
        "https://user:pass@openrouter.example/api/v1",
        "https://openrouter.example/api/v1?target=other",
        "https://openrouter.example/api/v1/%2e%2e/other",
        "https://127.0.0.1/api/v1",
    ],
)
def test_operator_openrouter_endpoint_is_typed_and_ssrf_closed(url: str) -> None:
    from pydantic import ValidationError

    from ge_core.config import Settings

    with pytest.raises(ValidationError):
        Settings(openrouter_base_url=url)
    assert (
        Settings(
            openrouter_base_url="https://openrouter.example/api/v1/"
        ).openrouter_base_url
        == "https://openrouter.example/api/v1"
    )


def test_decimal_price_free_classification_uses_every_applicable_charge() -> None:
    module = _gateway_module()
    observed = datetime(2026, 8, 23, tzinfo=UTC)

    free = module.ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0.000000000000000000"),
        request_usd=Decimal("0"),
        observed_at=observed,
    )
    paid_request = module.ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        request_usd=Decimal("0.01"),
        observed_at=observed,
    )

    assert free.is_free is True
    assert paid_request.is_free is False
    assert isinstance(paid_request.request_usd, Decimal)
    with pytest.raises(ValueError):
        module.ModelPrice(
            input_usd_per_token=Decimal("NaN"),
            output_usd_per_token=Decimal("0"),
            observed_at=observed,
        )
