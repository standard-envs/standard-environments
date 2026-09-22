"""The provider table: one row per model provider, every surface derives.

Adding a provider is one row here plus its catalog adapter (ticket 138.A).
Selector registries, settings catalogs, the judge endpoint, the agent roster
and the DB CHECK parity test all read these rows rather than restating them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from ge_core.harbor.agy_models import AGY_MODELS, ANTIGRAVITY_ROUTE_PREFIX
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_shapes import (
    is_cheaperinference_judge_route,
    is_cheaperinference_model_id,
    is_claude_judge_model,
    is_codex_judge_model,
    is_deepseek_model_id,
    is_google_model_id,
    is_openai_model_id,
    is_openrouter_judge_route,
    is_self_hosted_judge_route,
)
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS

__all__ = [
    "MODEL_PROVIDERS",
    "CODEX_MODEL_EFFORTS",
    "AccessMode",
    "CatalogSource",
    "DeliveryMode",
    "JudgeSelector",
    "ModelProvider",
    "ModelSurface",
    "ProviderModel",
    "ProviderPrice",
    "provider_for_harness",
    "providers_for_surface",
]


#: Canonical order for controls; the frozenset below is the admission vocabulary.
CODEX_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max", "ultra")
CODEX_MODEL_EFFORTS = frozenset(CODEX_EFFORT_ORDER)


class AccessMode(StrEnum):
    """How the account is paid for and reached."""

    SUBSCRIPTION_CLI = "subscription_cli"
    API_KEY = "api_key"
    #: The user's own model server, registered as an endpoint (ticket 144).
    USER_ENDPOINT = "user_endpoint"


class DeliveryMode(StrEnum):
    NATIVE = "native"
    DIRECT = "direct"
    LITELLM_BYOK = "litellm_byok"


class CatalogSource(StrEnum):
    """Where this provider's model list comes from."""

    LIVE_ENUMERATED = "live_enumerated"
    FROZEN_PROBED = "frozen_probed"
    SHAPE_ADMITTED = "shape_admitted"


class ModelSurface(StrEnum):
    RUN = "run"
    JUDGE = "judge"


class JudgeSelector(StrEnum):
    """How a job names this provider's judge in ``job_env``."""

    CLI_NAME = "cli_name"
    PROVIDER_ROUTE = "provider_route"


@dataclass(frozen=True)
class ProviderModel:
    """One model value a provider's consumer takes, exactly as measured."""

    slug: str
    display_name: str
    efforts: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ProviderPrice:
    """A provider row's own per-model price (460), for a catalog with none.

    Per-million, matching the units DeepSeek and CheaperInference publish;
    ``price_for_model`` converts to per-token. ``None`` prices are a real
    state -- a model the principal has not yet priced from the vendor's page
    -- and admission refuses it exactly like a stale CheaperInference price.
    """

    slug: str
    input_usd_per_million: Decimal | None
    output_usd_per_million: Decimal | None


@dataclass(frozen=True)
class ModelProvider:
    """One provider, on every axis the platform asks about it."""

    id: str
    label: str
    access_mode: AccessMode
    credential_provider: CredentialProvider
    credential_kinds: tuple[CredentialKind, ...]
    catalog_source: CatalogSource
    surfaces: frozenset[ModelSurface]
    judge_selector: JudgeSelector
    #: Harbor model names are ``<prefix>/<slug>``; the judge side takes the
    #: bare slug (principal, 2026-08-27).
    harbor_model_prefix: str
    #: The Harbor agent this provider's catalog drives on the run surface.
    harness: str | None = None
    #: Credential kinds whose secret may enumerate this provider's live catalog (192).
    catalog_credential_kinds: tuple[CredentialKind, ...] = ()
    #: The live catalog's list endpoint needs no credential at all (193):
    #: treated like a platform key everywhere one is checked.
    catalog_public: bool = False
    frozen_models: tuple[ProviderModel, ...] = ()
    #: Shape admission for a catalog that cannot be frozen; ``None`` when the
    #: frozen enumeration IS the admission rule.
    admits: Callable[[str], bool] | None = field(default=None, compare=False)
    #: Selector name carrying this provider's per-slug reasoning effort.
    effort_env: str | None = None
    #: Closed vocabulary accepted by the provider's CLI effort consumer.
    effort_values: frozenset[str] = frozenset()
    #: Whether a catalog model that names an effort tier requires the selector.
    effort_required: bool = False
    #: Harbor ``agents[].kwargs`` name that carries the run's reasoning effort.
    effort_agent_kwarg: str | None = None
    #: Launch options whose choices come from a catalog field, as (option, field).
    catalog_option_bindings: tuple[tuple[str, str], ...] = ()
    disabled_reason: str | None = None
    delivery: DeliveryMode = DeliveryMode.NATIVE
    #: Outer litellm-native provider this row's judge route wraps, when its
    #: own prefix is not one litellm resolves (425). ``None`` keeps the route.
    judge_route_wrapper: str | None = None
    #: The judge-route shape, when tighter than ``admits`` (425). ``None``
    #: reuses ``admits`` for both, as every prior row does.
    judge_admits: Callable[[str], bool] | None = field(default=None, compare=False)
    #: This row's judge rides the job's platform gateway route and takes no
    #: separate credential (425): self-hosted's prior behavior, generalized.
    judge_via_platform_gateway: bool = False
    #: The live catalog's host, for a ``LITELLM_BYOK`` row (460). ``None`` for
    #: every row whose catalog adapter names its own endpoint directly.
    api_base: str | None = None
    #: Appended to ``api_base`` for the catalog request (460).
    catalog_path: str | None = None
    #: litellm's native provider prefix for this row's ``litellm_params.model``
    #: (460: ``"deepseek"``). ``None`` means litellm has no native provider for
    #: it and the sync wraps ``openai``, as CheaperInference's row does today.
    litellm_provider: str | None = None
    #: Per-model prices (460), for a catalog whose live listing carries none.
    #: Empty for a provider whose catalog prices itself (CheaperInference).
    static_prices: tuple[ProviderPrice, ...] = ()

    def __post_init__(self) -> None:
        if not self.id or not self.id.isascii():
            raise ValueError("provider id must be nonempty ASCII")
        frozen = self.catalog_source is CatalogSource.FROZEN_PROBED
        if frozen and (not self.frozen_models or self.admits is not None):
            raise ValueError("a frozen-probed provider IS its enumeration")
        if not frozen and (self.admits is None or self.frozen_models):
            raise ValueError("an unfreezable catalog admits by shape only")
        if (self.judge_selector is JudgeSelector.CLI_NAME) != (
            self.harness is not None
        ):
            raise ValueError("exactly the CLI providers name a run harness")
        if (self.effort_env is None) != (not self.effort_values):
            raise ValueError("an effort selector and its closed values travel together")
        if self.effort_required and self.effort_env is None:
            raise ValueError("a required effort policy needs an effort selector")
        if self.effort_agent_kwarg is not None and self.effort_env is None:
            raise ValueError(
                "an agent effort kwarg needs the provider's effort selector"
            )
        bindings = dict(self.catalog_option_bindings)
        if any(field != "efforts" for field in bindings.values()):
            raise ValueError("a launch option may bind only to the catalog's efforts")
        if bindings and not self.effort_values:
            raise ValueError(
                "an efforts binding needs the provider's effort vocabulary"
            )
        if self.effort_agent_kwarg is not None and (
            bindings.get(self.effort_agent_kwarg) != "efforts"
        ):
            raise ValueError("the effort kwarg must be the option bound to efforts")
        if not set(self.catalog_credential_kinds) <= set(self.credential_kinds):
            raise ValueError("a catalog credential kind must also be a launch kind")
        if (
            self.catalog_public
            and self.catalog_source is not CatalogSource.LIVE_ENUMERATED
        ):
            raise ValueError("a public catalog fact requires live enumeration")
        if (
            self.judge_route_wrapper is not None or self.judge_admits is not None
        ) and self.judge_selector is not JudgeSelector.PROVIDER_ROUTE:
            raise ValueError("a judge route wrapper needs a provider-route judge")
        if (
            self.judge_via_platform_gateway
            and self.judge_selector is not JudgeSelector.PROVIDER_ROUTE
        ):
            raise ValueError("a platform-gateway judge needs a provider-route judge")
        slugs = [price.slug for price in self.static_prices]
        if len(slugs) != len(set(slugs)):
            raise ValueError("static prices must name each model at most once")

    @property
    def model_values(self) -> frozenset[str]:
        """Exact slugs this provider admits, empty when it admits by shape."""
        return frozenset(model.slug for model in self.frozen_models)

    @property
    def efforts_by_slug(self) -> Mapping[str, frozenset[str]]:
        return MappingProxyType(
            {model.slug: model.efforts for model in self.frozen_models}
        )

    @property
    def static_prices_by_slug(self) -> Mapping[str, ProviderPrice]:
        return MappingProxyType({price.slug: price for price in self.static_prices})

    def price_for_model(self, slug: str) -> tuple[Decimal, Decimal] | None:
        """This model's (input, output) per-token price, or ``None`` when
        unpriced -- either it is not on the row at all, or the principal has
        not yet filled its price in from the vendor's page (460)."""
        price = self.static_prices_by_slug.get(slug)
        if (
            price is None
            or price.input_usd_per_million is None
            or price.output_usd_per_million is None
        ):
            return None
        million = Decimal(1_000_000)
        return (
            price.input_usd_per_million / million,
            price.output_usd_per_million / million,
        )

    def harbor_model_name(self, slug: str) -> str:
        return f"{self.harbor_model_prefix}/{slug}"

    @property
    def judge_route_prefix(self) -> str:
        """The ``<prefix>`` a ``REWARDKIT_JUDGE=<prefix>/<slug>`` value takes."""
        if self.judge_route_wrapper is None:
            return self.harbor_model_prefix
        return f"{self.judge_route_wrapper}/{self.harbor_model_prefix}"

    def admits_model(self, value: str) -> bool:
        if self.admits is not None:
            return self.admits(value)
        return value in self.model_values

    def serves(self, surface: ModelSurface) -> bool:
        return surface in self.surfaces


_ALL_SURFACES = frozenset({ModelSurface.RUN, ModelSurface.JUDGE})
#: A provider whose catalog is not (yet) reviewed as a judge route -- run only.
_RUN_ONLY = frozenset({ModelSurface.RUN})

#: Every provider, keyed by the id both surfaces use for it.
MODEL_PROVIDERS: Mapping[str, ModelProvider] = MappingProxyType(
    {
        provider.id: provider
        for provider in (
            ModelProvider(
                id="openrouter",
                label="openrouter — provider model",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.OPENROUTER,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.OPENROUTER.value,
                admits=is_openrouter_judge_route,
                catalog_public=True,
                delivery=DeliveryMode.DIRECT,
            ),
            ModelProvider(
                id="codex",
                label="codex — Codex CLI",
                access_mode=AccessMode.SUBSCRIPTION_CLI,
                credential_provider=CredentialProvider.OPENAI,
                credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix=CredentialProvider.OPENAI.value,
                harness="codex",
                admits=is_codex_judge_model,
                effort_env="CODEX_MODEL_EFFORT",
                effort_values=CODEX_MODEL_EFFORTS,
                effort_agent_kwarg="reasoning_effort",
                catalog_option_bindings=(("reasoning_effort", "efforts"),),
                #: The account's API key lists the models for every codex
                #: credential, the OAuth subscription included (2026-09-14).
                catalog_credential_kinds=(CredentialKind.API_KEY,),
            ),
            ModelProvider(
                id="claude-code",
                label="claude-code — Claude CLI",
                access_mode=AccessMode.SUBSCRIPTION_CLI,
                credential_provider=CredentialProvider.ANTHROPIC,
                credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix=CredentialProvider.ANTHROPIC.value,
                harness="claude-code",
                admits=is_claude_judge_model,
                catalog_credential_kinds=(
                    CredentialKind.API_KEY,
                    CredentialKind.OAUTH_SUBSCRIPTION,
                ),
            ),
            ModelProvider(
                id="agy",
                label="agy — Antigravity CLI",
                access_mode=AccessMode.SUBSCRIPTION_CLI,
                credential_provider=CredentialProvider.ANTIGRAVITY,
                credential_kinds=(CredentialKind.OAUTH_SUBSCRIPTION,),
                catalog_source=CatalogSource.FROZEN_PROBED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix=ANTIGRAVITY_ROUTE_PREFIX,
                harness="antigravity-cli",
                frozen_models=tuple(
                    ProviderModel(model.slug, model.display_name, model.efforts)
                    for model in AGY_MODELS
                ),
                effort_env="AGY_MODEL_EFFORT",
                effort_values=frozenset(
                    effort for model in AGY_MODELS for effort in model.efforts
                ),
                effort_required=True,
            ),
            ModelProvider(
                id="self-hosted",
                label="self-hosted — LM Studio / Ollama / vLLM / LiteLLM",
                access_mode=AccessMode.USER_ENDPOINT,
                credential_provider=CredentialProvider.SELF_HOSTED,
                credential_kinds=(),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                # Every self-hosted model is served by the platform LiteLLM
                # gateway's OpenAI-compatible route under a slash-free alias.
                harbor_model_prefix="openai",
                admits=is_self_hosted_judge_route,
                judge_via_platform_gateway=True,
            ),
            # 191: direct-API-key catalogs -- codex/claude-code already
            # enumerate live via a pinned CLI; these authenticate by key alone.
            ModelProvider(
                id="cheaperinference",
                label="cheaperinference — provider model",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.CHEAPERINFERENCE,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.CHEAPERINFERENCE.value,
                admits=is_cheaperinference_model_id,
                delivery=DeliveryMode.LITELLM_BYOK,
                #: litellm has no native "cheaperinference" provider (425,
                #: proved live): the judge route wraps the gateway's own.
                judge_route_wrapper="openai",
                judge_admits=is_cheaperinference_judge_route,
                #: Own-key judging is a later layer (425): for now the judge
                #: always rides the job's platform gateway route.
                judge_via_platform_gateway=True,
                #: 460: same values the sync already reads off the gateway
                #: registry (`PLATFORM_GATEWAY_PROVIDERS`), stated once here.
                #: `litellm_provider=None` because it wraps ``openai`` above,
                #: same as the judge route.
                api_base=PLATFORM_GATEWAY_PROVIDERS["cheaperinference"].api_base,
                catalog_path=PLATFORM_GATEWAY_PROVIDERS[
                    "cheaperinference"
                ].catalog_path,
            ),
            #: 460: DeepSeek -- the first OpenAI-compatible row after
            #: CheaperInference. `api_base`/`catalog_path` and the two known
            #: model slugs are DeepSeek's published values; UNVERIFIED live
            #: (no recorded response exists in this repo -- ticket 460's Q2).
            #: Prices are `None` on purpose: nobody has copied them from
            #: DeepSeek's pricing page yet, so admission refuses every model
            #: here exactly like a stale CheaperInference price, until the
            #: principal fills them in.
            ModelProvider(
                id="deepseek",
                label="deepseek — provider model",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.DEEPSEEK,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                #: Run only for now: a JUDGE-surface row also needs a SQL
                #: shape in `db/job_env_sql.py`'s `_ROUTED_SQL_SHAPES`, which
                #: changes the `job_env` CHECK and needs its own migration --
                #: out of scope here (460's report: "No table, no migration").
                surfaces=_RUN_ONLY,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.DEEPSEEK.value,
                admits=is_deepseek_model_id,
                delivery=DeliveryMode.LITELLM_BYOK,
                api_base=PLATFORM_GATEWAY_PROVIDERS["deepseek"].api_base,
                catalog_path=PLATFORM_GATEWAY_PROVIDERS["deepseek"].catalog_path,
                litellm_provider=PLATFORM_GATEWAY_PROVIDERS[
                    "deepseek"
                ].upstream_model_prefix,
                static_prices=(
                    ProviderPrice("deepseek-chat", None, None),
                    ProviderPrice("deepseek-reasoner", None, None),
                ),
            ),
            ModelProvider(
                id="openai",
                label="openai — direct API key",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.OPENAI,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_RUN_ONLY,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.OPENAI.value,
                admits=is_openai_model_id,
            ),
            ModelProvider(
                id="google",
                label="google — direct API key",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.GOOGLE,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_RUN_ONLY,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.GOOGLE.value,
                admits=is_google_model_id,
            ),
        )
    }
)


def providers_for_surface(surface: ModelSurface) -> tuple[ModelProvider, ...]:
    return tuple(
        provider for provider in MODEL_PROVIDERS.values() if provider.serves(surface)
    )


def provider_for_harness(
    harness: str, providers: Iterable[ModelProvider] | None = None
) -> ModelProvider | None:
    """The row whose catalog drives this Harbor agent, if any."""
    for provider in providers if providers is not None else MODEL_PROVIDERS.values():
        if provider.harness == harness and provider.serves(ModelSurface.RUN):
            return provider
    return None
