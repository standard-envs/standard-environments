from dataclasses import dataclass

import pytest
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoutePlan,
    gateway_protocol_definition,
)
from ge_core.ports.model_gateway import CatalogModel

from ge_api.services.jobs import (
    PlatformGatewayIntent,
    _with_catalog_reasoning,
    catalog_reasoning,
)

DEEPSEEK = "openrouter/deepseek/deepseek-v4.1-flash-1017"


@dataclass
class _Catalog:
    """The part of a `ModelCatalog` the launch reads."""

    models: tuple[CatalogModel, ...]


class _Catalogs:
    """A catalog service holding one OpenRouter row, shaped as the adapter builds it."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def catalog(self, provider_id: str) -> _Catalog:
        """Return OpenRouter's row; any other provider has no catalog row."""
        self.asked.append(provider_id)
        if provider_id != "openrouter":
            raise KeyError(provider_id)
        return _Catalog(
            models=(
                CatalogModel(
                    provider_model_id="deepseek/deepseek-v4.1-flash-1017",
                    harbor_model_name=DEEPSEEK,
                    display_name="DeepSeek V4.1 Flash",
                    efforts=("high", "low", "none"),
                    default_effort="high",
                    provider="openrouter",
                ),
            )
        )


def _intent(
    model: str, *, deployment_alias: str | None = None
) -> PlatformGatewayIntent:
    """A platform route to `model`, as `_platform_gateway_intent` binds it."""
    protocol = GatewayProtocol.OPENAI_COMPATIBLE
    return PlatformGatewayIntent(
        lifecycle=object(),  # type: ignore[arg-type]
        plan=GatewayRoutePlan(
            gateway_model=model,
            harbor_model=gateway_protocol_definition(protocol).harbor_model(model),
            protocol=protocol,
        ),
        deployment_alias=deployment_alias,
    )


async def test_a_platform_route_freezes_the_providers_default_effort() -> None:
    # 2026-10-19: a DeepSeek run with no chosen effort reasoned at OpenRouter's
    # default (high), but its Reasoning cell said "Not recorded".
    frozen = await _with_catalog_reasoning(_intent(DEEPSEEK), _Catalogs())  # type: ignore[arg-type]
    assert frozen.model_supports_reasoning is True
    assert frozen.model_default_reasoning_effort == "high"


@pytest.mark.parametrize(
    ("model", "alias"),
    [
        ("openrouter/openai/gpt-4.1", None),
        ("acme/model", None),
        (DEEPSEEK, "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"),
    ],
    ids=["not-in-catalog", "no-catalog-row", "self-hosted"],
)
async def test_a_route_the_catalog_does_not_describe_freezes_nothing(
    model: str, alias: str | None
) -> None:
    frozen = await _with_catalog_reasoning(  # type: ignore[arg-type]
        _intent(model, deployment_alias=alias), _Catalogs()
    )
    assert frozen.model_supports_reasoning is None
    assert frozen.model_default_reasoning_effort is None


def test_a_row_without_efforts_says_nothing_about_reasoning() -> None:
    row = CatalogModel(
        provider_model_id="m", harbor_model_name="openrouter/m", display_name="m"
    )
    assert catalog_reasoning(row) == (None, None)
    assert catalog_reasoning(None) == (None, None)
