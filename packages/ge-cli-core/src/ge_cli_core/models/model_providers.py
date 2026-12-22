"""The provider table: one row per model provider, every surface derives.

Adding a provider is one row here, plus its catalog adapter.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol

from ge_cli_core.harbor.agy_models import ANTIGRAVITY_ROUTE_PREFIX
from ge_cli_core.models.credential import CredentialKind, CredentialProvider
from ge_cli_core.models.model_shapes import (
    AGY_EFFORT_SUFFIX_PATTERN,
    AGY_EFFORT_VALUES,
    CLAUDE_CODE_EFFORT_VALUES,
    GROK_EFFORT_VALUES,
    MODEL_JUDGE_EFFORT_ENV,
    MODEL_JUDGE_EFFORT_VALUES,
    MUSE_CODE_EFFORT_VALUES,
    OWN_KEY_JUDGE_WRAPPER,
    agy_model_efforts,
    gateway_selection_id,
    is_agy_model_id,
    is_cheaperinference_judge_route,
    is_cheaperinference_model_id,
    is_claude_judge_model,
    is_codex_judge_model,
    is_cursor_model_id,
    is_deepseek_model_id,
    is_google_model_id,
    is_gradiated_model_id,
    is_grok_model_id,
    is_muse_model_id,
    is_openai_model_id,
    is_openrouter_judge_route,
    is_own_key_judge_route,
    is_self_hosted_judge_route,
)
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cli_core.models.provider_upstreams import ProviderUpstream, provider_upstream


class _CatalogModelEfforts(Protocol):
    """The catalog fields used to recover legacy model names."""

    @property
    def provider_model_id(self) -> str:
        """Return the base provider model ID."""
        ...

    @property
    def efforts(self) -> tuple[str, ...]:
        """Return the effort suffixes offered for this model."""
        ...


__all__ = [
    "MODEL_PROVIDERS",
    "PROXY_PROVIDERS",
    "CODEX_MODEL_EFFORTS",
    "AccessMode",
    "CatalogSource",
    "DeliveryMode",
    "JudgeSelector",
    "ModelProvider",
    "ModelSurface",
    "ProviderModel",
    "ProviderPrice",
    "TEAM_CLI_CAPABILITIES",
    "TeamCliCapability",
    "TeamCliRoute",
    "gateway_only_credential_providers",
    "litellm_byok_provider",
    "litellm_byok_provider_for_model",
    "own_key_gateway_providers",
    "own_key_model",
    "provider_for_harness",
    "providers_for_surface",
    "serves_judge",
]


#: Canonical order for controls; the frozenset below is the admission vocabulary.
CODEX_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max", "ultra")
CODEX_MODEL_EFFORTS = frozenset(CODEX_EFFORT_ORDER)


# Provider, catalog row and model families returned by a shared CLI proxy.
PROXY_PROVIDERS = {
    CredentialProvider.OPENAI: ("openai", ("gpt-", "o1", "o3", "o4", "codex-")),
    CredentialProvider.ANTHROPIC: ("anthropic", ("claude-",)),
    CredentialProvider.ANTIGRAVITY: ("agy", ("gemini-",)),
    CredentialProvider.XAI: ("grok", ("grok-",)),
    CredentialProvider.DEEPSEEK: ("deepseek", ("deepseek-",)),
}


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
    #: Each user's own list per sign-in and version, read from `user_cli_models`;
    #: the main VM's worker writes it from the real CLI (plan KTD10).
    USER_LISTED = "user_listed"


class ModelSurface(StrEnum):
    RUN = "run"
    JUDGE = "judge"
    #: The judge a task's own rubric names, reached when a job names no
    #: `REWARDKIT_JUDGE`; its LiteLLM judge reads the provider's standard variable.
    TASK_JUDGE = "task_judge"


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
    """A row's own per-million model price (460), for a catalog that lists none;
    a ``None`` price is unpriced, and admission refuses the model."""

    slug: str
    input_usd_per_million: Decimal | None
    output_usd_per_million: Decimal | None
    #: The day the vendor's price page was read; the catalog re-attests a price
    #: only within `STATIC_PRICE_MAX_AGE` of it (Codex, PR 476).
    verified_on: date
    #: The cache-hit input price; ``None`` prices cached input as fresh input.
    input_cache_read_usd_per_million: Decimal | None = None

    @property
    def verified_at(self) -> datetime:
        return datetime(
            self.verified_on.year,
            self.verified_on.month,
            self.verified_on.day,
            tzinfo=UTC,
        )


_EFFORT_LOG_FIELD = re.compile(
    r"([A-Za-z][A-Za-z0-9_-]*):([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
)


def effort_log_field(spec: str) -> tuple[str, tuple[str, ...]]:
    """Split one `effort_log_fields` entry into its log entry type and key path."""
    match = _EFFORT_LOG_FIELD.fullmatch(spec)
    if match is None:
        raise ValueError(
            f"an effort log field is '<entry type>:<dotted path>': {spec!r}"
        )
    return match.group(1), tuple(match.group(2).split("."))


# https://platform.claude.com/docs/en/about-claude/model-deprecations
# Exact IDs only. A proxy can also serve aliases that belong to the operator.
RETIRED_MODELS: Mapping[CredentialProvider, frozenset[str]] = MappingProxyType(
    {
        CredentialProvider.ANTHROPIC: frozenset(
            {
                "claude-1.0",
                "claude-1.1",
                "claude-1.2",
                "claude-1.3",
                "claude-instant-1.0",
                "claude-instant-1.1",
                "claude-instant-1.2",
                "claude-2.0",
                "claude-2.1",
                "claude-3-sonnet-20240229",
                "claude-3-opus-20240229",
                "claude-3-haiku-20240307",
                "claude-3-5-sonnet-20240620",
                "claude-3-5-sonnet-20241022",
                "claude-3-5-haiku-20241022",
                "claude-3-7-sonnet-20250219",
                "claude-opus-4-20250514",
                "claude-sonnet-4-20250514",
                "claude-opus-4-1-20250805",
                "claude-sonnet-4-5-20250929",
                "claude-sonnet-4-5",
            }
        )
    }
)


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
    #: Prefixes its harness's runs carried before `harbor_model_prefix`; a stored run
    #: under one is still this provider's model.
    earlier_prefixes: tuple[str, ...] = ()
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
    #: The effort ONE slug requires, derived by shape rather than a frozen
    #: per-model table (agy: baked into the slug's suffix).
    effort_for_slug: Callable[[str], frozenset[str]] | None = field(
        default=None, compare=False
    )
    #: Harbor ``agents[].kwargs`` name that carries the run's reasoning effort.
    effort_agent_kwarg: str | None = None
    #: Where the CLI's own session log states the level it ran, best source first, as
    #: "<entry type>:<dotted path>" under `agent/sessions/**/*.jsonl`; empty when none.
    effort_log_fields: tuple[str, ...] = ()
    #: Launch options whose choices come from a catalog field, as (option, field).
    catalog_option_bindings: tuple[tuple[str, str], ...] = ()
    #: A CLI that lists one slug per tier (`<base>-<tier>`): the listing folds them
    #: into one base whose efforts are the tiers listed (agy, 2026-10-02).
    effort_suffix_pattern: str | None = None
    #: The account sets the models, not the release, so a pinned read adds the
    #: current list.
    models_follow_account: bool = False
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
    #: Per-model prices (460), for a catalog whose live listing carries none.
    #: Empty for a provider whose catalog prices itself (CheaperInference).
    static_prices: tuple[ProviderPrice, ...] = ()

    def __post_init__(self) -> None:
        """Enforce cross-field invariants on a provider registry row."""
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
        if self.effort_for_slug is not None and self.effort_env is None:
            raise ValueError(
                "a per-slug effort rule needs the provider's effort selector"
            )
        if self.effort_log_fields and self.harness is None:
            raise ValueError("a session-log effort field needs a run harness")
        for spec in self.effort_log_fields:
            effort_log_field(spec)
        bindings = dict(self.catalog_option_bindings)
        if any(
            field not in {"efforts", "context_windows"} for field in bindings.values()
        ):
            raise ValueError(
                "a launch option may bind only to catalog efforts or context_windows"
            )
        if "efforts" in bindings.values() and not self.effort_values:
            raise ValueError(
                "an efforts binding needs the provider's effort vocabulary"
            )
        if self.effort_agent_kwarg is not None and (
            bindings.get(self.effort_agent_kwarg) != "efforts"
        ):
            raise ValueError("the effort kwarg must be the option bound to efforts")
        if self.effort_suffix_pattern is not None and not self.effort_values:
            raise ValueError("a tier-suffixed listing needs the effort vocabulary")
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
    def upstream(self) -> ProviderUpstream | None:
        """How the gateway calls this row's provider, or ``None`` when it cannot."""
        return provider_upstream(self.credential_provider)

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

    def cache_read_price_for_model(self, slug: str) -> Decimal | None:
        """This model's per-token cache-hit price, or ``None`` when the row has none."""
        price = self.static_prices_by_slug.get(slug)
        if price is None or price.input_cache_read_usd_per_million is None:
            return None
        return price.input_cache_read_usd_per_million / Decimal(1_000_000)

    def price_for_model(self, slug: str) -> tuple[Decimal, Decimal] | None:
        """This model's (input, output) per-token price, or ``None`` when the
        row does not price it (460)."""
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

    def efforts_for_slug(self, slug: str) -> frozenset[str]:
        """The slug's required efforts: by shape when the row has no frozen
        table to look one up in (agy), by the measured table otherwise."""
        if self.effort_for_slug is not None:
            return self.effort_for_slug(slug)
        return self.efforts_by_slug.get(slug, frozenset())

    def harbor_model_name(self, slug: str) -> str:
        """The `provider/model` name Harbor takes for `slug`."""
        return f"{self.harbor_model_prefix}/{slug}"

    def legacy_model_names(self, model: _CatalogModelEfforts) -> tuple[str, ...]:
        """Harbor names of the tier-suffixed slugs a folded base replaced, as earlier
        runs stored them; empty for a row whose listing names no tier in its slugs."""
        if self.effort_suffix_pattern is None:
            return ()
        return tuple(
            self.harbor_model_name(f"{model.provider_model_id}-{tier}")
            for tier in model.efforts
        )

    @property
    def judge_route_prefix(self) -> str:
        """The ``<prefix>`` a ``REWARDKIT_JUDGE=<prefix>/<slug>`` value takes."""
        if self.judge_route_wrapper is None:
            return self.harbor_model_prefix
        return f"{self.judge_route_wrapper}/{self.harbor_model_prefix}"

    @property
    def judge_effort_env(self) -> str | None:
        """The selector carrying this row's judge level: its CLI's own, or the one
        routed (LiteLLM) judges share; ``None`` when the launch cannot set one."""
        if not self.serves(ModelSurface.JUDGE):
            return None
        if self.access_mode is AccessMode.USER_ENDPOINT:
            # Its endpoint's reasoning is frozen; the gateway drops a level sent to it.
            return None
        if self.judge_selector is JudgeSelector.PROVIDER_ROUTE:
            return MODEL_JUDGE_EFFORT_ENV
        return self.effort_env

    @property
    def judge_effort_values(self) -> frozenset[str]:
        """Every level `judge_effort_env` may carry for this row's judge."""
        if self.judge_effort_env == MODEL_JUDGE_EFFORT_ENV:
            return MODEL_JUDGE_EFFORT_VALUES
        return self.effort_values if self.judge_effort_env else frozenset()

    @property
    def judge_unlisted_levels(self) -> frozenset[str]:
        """The levels a judge model whose catalog lists none of its own runs at:
        the row's whole set, or none on a CLI whose slugs carry their own tier."""
        return frozenset() if self.effort_required else self.judge_effort_values

    @property
    def own_key_judge_prefix(self) -> str | None:
        """The ``<prefix>`` of a judge on the caller's own API key; ``None`` when the
        gateway cannot call this row's provider with one."""
        if not _is_own_key_row(self):
            return None
        return f"{OWN_KEY_JUDGE_WRAPPER}/{self.harbor_model_prefix}"

    @property
    def cli_kinds(self) -> tuple[CredentialKind, ...]:
        """A CLI can take a proxy route in place of its own login."""
        if self.harness and self.credential_provider in PROXY_PROVIDERS:
            return (*self.credential_kinds, CredentialKind.API_PROXY)
        return self.credential_kinds

    def judge_kinds(self, *, own_key: bool) -> tuple[CredentialKind, ...]:
        """Only CLI judges accept a CLI proxy."""
        return self.cli_kinds

    def admits_model(self, value: str) -> bool:
        if self.admits is not None:
            return self.admits(value)
        return value in self.model_values

    def serves(self, surface: ModelSurface) -> bool:
        return surface in self.surfaces


_ALL_SURFACES = frozenset({ModelSurface.RUN, ModelSurface.JUDGE})
#: A provider whose catalog is not (yet) reviewed as a judge route -- run only.
_RUN_ONLY = frozenset({ModelSurface.RUN})
#: Run, and the judge a task names for itself, but no `REWARDKIT_JUDGE` selector.
_RUN_AND_TASK_JUDGE = frozenset({ModelSurface.RUN, ModelSurface.TASK_JUDGE})


def own_key_judge_row(selector: str) -> ModelProvider | None:
    """The row an ``openai/byok/<prefix>/<model>`` judge route spends a key of."""
    # The model is not matched to the row's `admits` (review, PR 1703): the picker
    # builds it from that key's live listing, and a hand-built one the provider does
    # not serve fails there, on the caller's own key, without a new refusal here.
    if not is_own_key_judge_route(selector):
        return None
    for row in MODEL_PROVIDERS.values():
        prefix = row.own_key_judge_prefix
        if (
            row.serves(ModelSurface.JUDGE)
            and prefix
            and selector.startswith(f"{prefix}/")
        ):
            return row
    return None


def admits_own_key_judge(selector: str) -> bool:
    """Whether *selector* is an own-key judge route of a provider the gateway calls."""
    return own_key_judge_row(selector) is not None


def own_key_judge_model(selector: str) -> str:
    """The provider's own model id an own-key judge route names."""
    row = own_key_judge_row(selector)
    if row is None or row.own_key_judge_prefix is None:
        raise ValueError("not an own-key judge route")
    return selector.removeprefix(f"{row.own_key_judge_prefix}/")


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
                catalog_credential_kinds=(CredentialKind.API_KEY,),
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
                catalog_source=CatalogSource.USER_LISTED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix=CredentialProvider.OPENAI.value,
                harness="codex",
                admits=is_codex_judge_model,
                effort_env="CODEX_MODEL_EFFORT",
                effort_values=CODEX_MODEL_EFFORTS,
                effort_agent_kwarg="reasoning_effort",
                #: Codex logs the level only when one was set (null for a default run).
                effort_log_fields=("turn_context:payload.effort",),
                catalog_option_bindings=(("reasoning_effort", "efforts"),),
                #: Both sign-ins list through the CLI at the picked version.
                catalog_credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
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
                catalog_source=CatalogSource.USER_LISTED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix=CredentialProvider.ANTHROPIC.value,
                harness="claude-code",
                admits=is_claude_judge_model,
                #: The judge's `--effort`; Anthropic's catalog
                #: lists no levels, so the judge offers all of these, as codex does.
                effort_env="CLAUDE_CODE_MODEL_EFFORT",
                effort_values=CLAUDE_CODE_EFFORT_VALUES,
                #: What the request sent, then the CLI's per-turn level, then its older
                #: `effort` key (2.1.263 writes only that one).
                effort_log_fields=(
                    "api-request:params.output_config.effort",
                    "assistant:perTurnEffort",
                    "assistant:effort",
                ),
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
                #: `agy models` runs signed in as the caller's own vault token, never
                #: a login the host happens to hold (2026-09-30).
                catalog_credential_kinds=(CredentialKind.OAUTH_SUBSCRIPTION,),
                catalog_source=CatalogSource.USER_LISTED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix=ANTIGRAVITY_ROUTE_PREFIX,
                #: agy runs to 2026-10-05 named the model's vendor (`google/`,
                #: `anthropic/`, `openai/`) before the one `antigravity/` route prefix.
                earlier_prefixes=("google", "anthropic", "openai"),
                harness="antigravity-cli",
                admits=is_agy_model_id,
                effort_env="AGY_MODEL_EFFORT",
                #: The three tiers `--effort` parses at all (agy_models.py's
                #: measured rule); nothing is enumerable at import time (462).
                effort_values=AGY_EFFORT_VALUES,
                effort_required=True,
                effort_for_slug=agy_model_efforts,
                #: `--model <base> --effort <tier>`, priced by base name (2026-10-02).
                effort_agent_kwarg="reasoning_effort",
                catalog_option_bindings=(("reasoning_effort", "efforts"),),
                effort_suffix_pattern=AGY_EFFORT_SUFFIX_PATTERN,
                models_follow_account=True,
            ),
            ModelProvider(
                id="grok",
                label="grok — Grok Build CLI",
                access_mode=AccessMode.SUBSCRIPTION_CLI,
                credential_provider=CredentialProvider.XAI,
                #: A `grok login` session only; an xAI API key lists image and video
                #: models grok-build cannot run, so its catalog waits (2026-10-18).
                credential_kinds=(CredentialKind.OAUTH_SUBSCRIPTION,),
                catalog_credential_kinds=(CredentialKind.OAUTH_SUBSCRIPTION,),
                catalog_source=CatalogSource.USER_LISTED,
                #: Run only: no RewardKit judge drives grok yet.
                surfaces=_RUN_ONLY,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix="xai",
                harness="grok-build",
                admits=is_grok_model_id,
                effort_env="GROK_BUILD_REASONING_EFFORT",
                effort_values=GROK_EFFORT_VALUES,
                effort_agent_kwarg="reasoning_effort",
                #: Seen on an explicit run; no default-effort trial kept its logs.
                effort_log_fields=("assistant:reasoning_effort",),
                catalog_option_bindings=(
                    ("reasoning_effort", "efforts"),
                    ("context_window", "context_windows"),
                ),
            ),
            ModelProvider(
                id="cursor",
                label="cursor — Cursor CLI",
                access_mode=AccessMode.SUBSCRIPTION_CLI,
                credential_provider=CredentialProvider.CURSOR,
                credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
                catalog_credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
                catalog_source=CatalogSource.USER_LISTED,
                #: Run only: no RewardKit judge drives cursor-cli yet.
                surfaces=_RUN_ONLY,
                judge_selector=JudgeSelector.CLI_NAME,
                harbor_model_prefix="cursor",
                harness="cursor-cli",
                admits=is_cursor_model_id,
            ),
            ModelProvider(
                id="muse",
                label="muse — Muse Code CLI",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.META,
                credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
                #: Both kinds list from `GET /muse-code/models` (`MuseModelsCatalog`); a
                #: sign-in sends its `providers.meta.api_key`, not its access token.
                catalog_credential_kinds=(
                    CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialKind.API_KEY,
                ),
                # Review finding shown invalid: a launch naming no model runs the CLI's
                # default on every harness (admission returns early, jobs.py), so Muse
                # alone requiring one would break Code rule 8 parity.
                catalog_source=CatalogSource.USER_LISTED,
                #: Run only: no RewardKit judge drives muse-code yet.
                surfaces=_RUN_ONLY,
                judge_selector=JudgeSelector.CLI_NAME,
                # Unpinned by the owner's decision (2026-11-21): a run installs Meta's
                # stable release, and the product never calls Muse Code pinned.
                harbor_model_prefix="meta",
                harness="muse-code",
                admits=is_muse_model_id,
                effort_env="MUSE_CODE_REASONING_EFFORT",
                effort_values=MUSE_CODE_EFFORT_VALUES,
                effort_agent_kwarg="reasoning_effort",
                catalog_option_bindings=(("reasoning_effort", "efforts"),),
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
                #: The route above is the platform's own key; a saved key takes the
                #: own-key route, which `own_key_judge_row` resolves.
                judge_via_platform_gateway=True,
            ),
            #: 460: the first OpenAI-compatible row after CheaperInference;
            #: its `/models` lists no prices, so the row carries them.
            ModelProvider(
                id="deepseek",
                label="deepseek — provider model",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.DEEPSEEK,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.DEEPSEEK.value,
                admits=is_deepseek_model_id,
                judge_route_wrapper=OWN_KEY_JUDGE_WRAPPER,
                judge_admits=admits_own_key_judge,
                delivery=DeliveryMode.LITELLM_BYOK,
                #: Peak USD/1M (cache miss, output, cache hit) from
                #: api-docs.deepseek.com/quick_start/pricing, 2026-11-17; off-peak half.
                static_prices=(
                    ProviderPrice(
                        "deepseek-flash",
                        Decimal("0.30"),
                        Decimal("1.20"),
                        date(2026, 11, 17),
                        input_cache_read_usd_per_million=Decimal("0.006"),
                    ),
                    ProviderPrice(
                        "deepseek-v4-pro",
                        Decimal("1.32"),
                        Decimal("3.96"),
                        date(2026, 11, 17),
                        input_cache_read_usd_per_million=Decimal("0.044"),
                    ),
                ),
            ),
            #: Its listing prices each model itself (`GradiatedModelsCatalog`), so the
            #: row carries no static prices.
            ModelProvider(
                id="gradiated",
                label="gradiated — provider model",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.GRADIATED,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.GRADIATED.value,
                admits=is_gradiated_model_id,
                judge_route_wrapper=OWN_KEY_JUDGE_WRAPPER,
                judge_admits=admits_own_key_judge,
                delivery=DeliveryMode.LITELLM_BYOK,
            ),
            ModelProvider(
                id="openai",
                label="openai — direct API key",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.OPENAI,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.OPENAI.value,
                admits=is_openai_model_id,
                judge_route_wrapper=OWN_KEY_JUDGE_WRAPPER,
                judge_admits=admits_own_key_judge,
            ),
            #: An Anthropic key's own listing (own-key plan, 2026-10-22); the
            #: claude-code row lists through the CLI, so it cannot serve one.
            ModelProvider(
                id="anthropic",
                label="anthropic — direct API key",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.ANTHROPIC,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                surfaces=_ALL_SURFACES,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.ANTHROPIC.value,
                admits=is_claude_judge_model,
                judge_route_wrapper=OWN_KEY_JUDGE_WRAPPER,
                judge_admits=admits_own_key_judge,
            ),
            ModelProvider(
                id="google",
                label="google — direct API key",
                access_mode=AccessMode.API_KEY,
                credential_provider=CredentialProvider.GOOGLE,
                credential_kinds=(CredentialKind.API_KEY,),
                catalog_credential_kinds=(CredentialKind.API_KEY,),
                catalog_source=CatalogSource.LIVE_ENUMERATED,
                # Review finding shown invalid: every provider's judge key reaches the
                # verifier environment; this row only
                # narrows what main admitted, and a trusted-judge rule for all
                # providers is its own change.
                surfaces=_RUN_AND_TASK_JUDGE,
                judge_selector=JudgeSelector.PROVIDER_ROUTE,
                harbor_model_prefix=CredentialProvider.GOOGLE.value,
                admits=is_google_model_id,
            ),
        )
    }
)


@dataclass(frozen=True)
class TeamCliRoute:
    """One reviewed funding mode and its executable's model protocol."""

    mode: str
    provider_id: str
    protocol: str
    fold_effort: bool = False

    @property
    def catalog_provider(self) -> ModelProvider:
        """Proxy listings use the proxy registry's prefix even for a native CLI."""
        provider = MODEL_PROVIDERS[self.provider_id]
        if self.mode == "proxy":
            return MODEL_PROVIDERS[PROXY_PROVIDERS[provider.credential_provider][0]]
        return provider

    @property
    def kind(self) -> CredentialKind:
        """Return the one credential kind this route consumes."""
        return {
            "login": CredentialKind.OAUTH_SUBSCRIPTION,
            "native": CredentialKind.API_KEY,
            "gemini": CredentialKind.API_KEY,
            "byok": CredentialKind.API_KEY,
            "proxy": CredentialKind.API_PROXY,
        }[self.mode]


@dataclass(frozen=True)
class TeamCliCapability:
    """A version's executable aliases, explicit reasoning arguments and routes."""

    harness: str
    version: str
    aliases: tuple[str, ...]
    effort_args: tuple[str, ...]
    routes: tuple[TeamCliRoute, ...]


# These are compatibility records. An operator must separately approve the binary.
TEAM_CLI_CAPABILITIES = (
    TeamCliCapability(
        "claude-code",
        "2.1.348",
        ("claude",),
        ("--effort", "{effort}"),
        (
            TeamCliRoute("native", "claude-code", "messages"),
            TeamCliRoute("login", "claude-code", "messages"),
            TeamCliRoute("proxy", "claude-code", "messages"),
        ),
    ),
    TeamCliCapability(
        "codex",
        "0.178.0",
        (),
        ("-c", "model_reasoning_effort={effort}"),
        (
            TeamCliRoute("native", "codex", "responses"),
            TeamCliRoute("login", "codex", "responses"),
            TeamCliRoute("proxy", "codex", "responses"),
        ),
    ),
    TeamCliCapability(
        "antigravity-cli",
        "1.4.2",
        ("agy",),
        ("--effort", "{effort}"),
        (
            TeamCliRoute("gemini", "google", "gemini"),
            TeamCliRoute("login", "agy", "antigravity", fold_effort=True),
            TeamCliRoute("proxy", "agy", "openai"),
            TeamCliRoute("byok", "openai", "openai"),
        ),
    ),
    TeamCliCapability(
        "grok-build",
        "2.0.21",
        ("cursor-agent", "grok"),
        ("--reasoning-effort", "{effort}"),
        (
            TeamCliRoute("login", "grok", "responses", fold_effort=True),
            TeamCliRoute("proxy", "grok", "chat_completions", fold_effort=True),
        ),
    ),
    TeamCliCapability(
        "pi",
        "1.10.0",
        (),
        ("--thinking", "{effort}"),
        (
            TeamCliRoute("byok", "deepseek", "chat_completions"),
            TeamCliRoute("proxy", "deepseek", "chat_completions"),
        ),
    ),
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


def gateway_only_credential_providers(
    providers: Iterable[ModelProvider] | None = None,
) -> frozenset[CredentialProvider]:
    """Credential providers whose every keyed row is ``LITELLM_BYOK`` (460): their
    key reaches only the LiteLLM control plane, never an agent."""
    rows = tuple(providers if providers is not None else MODEL_PROVIDERS.values())
    keyed = [row for row in rows if row.credential_kinds]
    return frozenset(
        row.credential_provider
        for row in keyed
        if row.delivery is DeliveryMode.LITELLM_BYOK
    ) - {
        row.credential_provider
        for row in keyed
        if row.delivery is not DeliveryMode.LITELLM_BYOK
    }


def judge_billed_by_platform_gateway(provider: ModelProvider) -> bool:
    """A gateway-routed judge the platform pays per token (425); self-hosted
    judges run on the caller's own endpoint and cost the gateway nothing."""
    return (
        provider.judge_via_platform_gateway
        and provider.id in PLATFORM_GATEWAY_PROVIDERS
    )


def _is_own_key_row(row: ModelProvider) -> bool:
    """A direct API-key row whose provider the gateway can call with that key."""
    return (
        row.access_mode is AccessMode.API_KEY
        and row.harness is None
        and CredentialKind.API_KEY in row.credential_kinds
        and row.upstream is not None
    )


def litellm_byok_provider(
    credential_provider: CredentialProvider,
    providers: Iterable[ModelProvider] | None = None,
) -> ModelProvider | None:
    """The API-key row a user's own key of this provider funds on the gateway,
    for every provider with an upstream row (460, own-key plan 2026-10-22)."""
    for row in providers if providers is not None else MODEL_PROVIDERS.values():
        if row.credential_provider is credential_provider and _is_own_key_row(row):
            return row
    return None


def litellm_byok_provider_for_model(
    model: str, providers: Iterable[ModelProvider] | None = None
) -> ModelProvider | None:
    """The own-key row whose harbor prefix names this model (460)."""
    for row in providers if providers is not None else MODEL_PROVIDERS.values():
        if _is_own_key_row(row) and model.startswith(f"{row.harbor_model_prefix}/"):
            return row
    return None


def own_key_model(row: ModelProvider, model: str) -> str | None:
    """The canonical ``<prefix>/<id>`` a launch names on this own-key row, or None;
    a gateway pick may name it by its selection id (OpenRouter's bare id)."""
    prefix = f"{row.harbor_model_prefix}/"
    if model.startswith(prefix) and model != prefix:
        return model
    canonical = f"{prefix}{model}"
    return canonical if gateway_selection_id(canonical) == model else None


def own_key_gateway_providers(
    providers: Iterable[ModelProvider] | None = None,
) -> frozenset[CredentialProvider]:
    """Credential providers whose own API key may fund a gateway route."""
    rows = providers if providers is not None else MODEL_PROVIDERS.values()
    return frozenset(row.credential_provider for row in rows if _is_own_key_row(row))


def serves_judge(
    provider: CredentialProvider,
    kind: CredentialKind,
    providers: Iterable[ModelProvider] | None = None,
    *,
    task_default: bool = False,
) -> bool:
    """Whether a row serving the judge surface, or with `task_default` (the job
    names no judge selector) the task-judge surface, takes this credential kind."""
    rows = providers if providers is not None else MODEL_PROVIDERS.values()
    surfaces = {ModelSurface.JUDGE}
    if task_default:
        surfaces.add(ModelSurface.TASK_JUDGE)
    return any(
        row.credential_provider is provider
        and kind in row.cli_kinds
        and any(row.serves(surface) for surface in surfaces)
        for row in rows
    )
