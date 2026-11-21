from dataclasses import dataclass

import pytest

from ge_api.services.jobs import (
    ModelAdmission,
    PlatformGatewayIntent,
    _with_catalog_reasoning,
    catalog_reasoning,
)
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoutePlan,
    gateway_protocol_definition,
)
from ge_core.ports.model_gateway import CatalogModel

DEEPSEEK = "openrouter/deepseek/deepseek-v4.1-flash-1017"


@dataclass
class _Catalog:
    """The part of a `ModelCatalog` the launch reads."""

    models: tuple[CatalogModel, ...]


class _Catalogs:
    """A catalog service holding one OpenRouter row, shaped as the adapter builds it."""

    def __init__(self) -> None:
        """Start with no catalog asked for."""
        self.asked: list[str] = []

    def stored_provider_ids(self) -> tuple[str, ...]:
        """No stored list here, so the request's admission asks this double."""
        return ()

    async def catalog(
        self, provider_id: str, *, credential: object = None, freshness: object = None
    ) -> _Catalog:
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
    """A platform route to a catalog model freezes its effort support and default."""
    # 2026-10-19: a DeepSeek run with no chosen effort reasoned at OpenRouter's
    # default (high), but its Reasoning cell said "Not recorded".
    frozen = await _with_catalog_reasoning(
        _intent(DEEPSEEK),
        _Catalogs(),  # type: ignore[arg-type]
        session=None,  # type: ignore[arg-type]
        admission=ModelAdmission(),
    )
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
    """Nothing is frozen without a catalog row, or for a self-hosted route."""
    frozen = await _with_catalog_reasoning(
        _intent(model, deployment_alias=alias),
        _Catalogs(),  # type: ignore[arg-type]
        session=None,  # type: ignore[arg-type]
        admission=ModelAdmission(),
    )
    assert frozen.model_supports_reasoning is None
    assert frozen.model_default_reasoning_effort is None


def test_a_row_without_efforts_says_nothing_about_reasoning() -> None:
    """A row listing no efforts, or no row, leaves both facts unknown."""
    row = CatalogModel(
        provider_model_id="m", harbor_model_name="openrouter/m", display_name="m"
    )
    assert catalog_reasoning(row) == (None, None)
    assert catalog_reasoning(None) == (None, None)


def test_a_default_longer_than_the_route_column_is_not_frozen() -> None:
    """Codex review (PR 1100): a provider default over the route's 100-character
    limit would fail the launch at flush, so the route keeps only the support flag."""
    long = "x" * 101
    row = CatalogModel(
        provider_model_id="m",
        harbor_model_name="openrouter/m",
        display_name="m",
        efforts=("high", long),
        default_effort=long,
    )
    assert catalog_reasoning(row) == (True, None)
