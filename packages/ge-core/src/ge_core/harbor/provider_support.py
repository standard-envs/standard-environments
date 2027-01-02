"""Source-bound provider, credential, and gateway contracts for pinned Harbor.
Runtime smoke proofs separately govern admission of supported routes."""

from __future__ import annotations

import ast
import hashlib
import inspect
import re
import textwrap
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from ge_cli_core.harbor.pin import HARBOR_PINNED_VERSION
from ge_cli_core.models.job_env import (
    judge_provider_for_selector,
    refused_job_env_selector_names,
)
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    PROXY_PROVIDERS,
    ModelProvider,
    ModelSurface,
    litellm_byok_provider,
    own_key_judge_model,
    own_key_judge_row,
    provider_for_harness,
)
from ge_cli_core.models.model_shapes import (
    SELF_HOSTED_MODEL_PREFIX,
    is_self_hosted_model,
)
from ge_cli_core.models.platform_gateway_providers import gateway_provider_for_model
from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_cli_core.team import (
    SeatChoice,
    SeatOverride,
    SeatTarget,
    TeamJudge,
    team_model_is_self_hosted,
)
from ge_core.harbor.compaction import CompactionSetting
from ge_core.harbor.custom_agent_loader import (
    custom_agent_binding,
    load_custom_agent_class,
)
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS, CustomAgentBinding
from ge_core.harbor.source_identity import custom_agent_source_sha256
from ge_core.models.agent_roster import HarnessRoutingClass, HarnessRoutingMechanism
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    gateway_protocol_definition,
)
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog
from ge_core.ports.runner import TeamSeatRun

__all__ = [
    "HARBOR_PINNED_VERSION",
    "OPENROUTER_API_KEY_ENV",
    "PINNED_HARNESS_PROVIDER_SUPPORT",
    "GATEWAY_REACHABLE_KEY_RESOLUTIONS",
    "GateKind",
    "HarnessProviderSupport",
    "KeyResolution",
    "TeamCliRoute",
    "TeamCredential",
    "TeamModelChoice",
    "annotated_provider",
    "credential_provider_named",
    "harness_credential_kinds",
    "native_credential_provider",
    "offers_proxy",
    "proxy_protocol",
    "supports_proxy",
    "resolve_team_judge",
    "resolve_team_seat",
    "seat_harnesses",
    "team_cli_route",
    "team_owner_route",
    "team_seat_run",
    "harness_accepts_provider",
    "credentialless_harnesses",
    "direct_route_records_no_provider",
    "compaction_lands",
    "compaction_setting_for",
    "gateway_channel_for",
    "proxy_launch",
    "harness_is_credentialless",
    "harness_key_path_is_reachable",
    "harness_takes_compaction",
    "installed_source_sha256",
    "provider_support_drift",
    "rederive_harness_provider_support",
]


#: Harbor's own model-name convention (``BaseAgent._parse_model_name``) and the
#: only shape our immutable model routes mint.
HARBOR_MODEL_NAME_SEPARATOR = "/"

#: Harbor's canonical OpenRouter key name.  The re-derivation test pins this
#: against ``harbor.agents.agent_auth_resolution.PROVIDERS`` so a rename fails loudly
#: rather than turning a reason string into a lie.
OPENROUTER_API_KEY_ENV = "OPENROUTER_API_KEY"


class GateKind(StrEnum):
    """How one agent decides which providers it will run."""

    #: ``MODEL_CONNECTION = ModelConnectionSpec(default_provider=...)`` pins the
    #: provider regardless of the model-name prefix.
    CONNECTION_DEFAULT_PROVIDER = "connection_default_provider"
    #: ``run()`` raises for any provider outside an inline set literal.
    RUN_REJECTS_OUTSIDE_SET = "run_rejects_outside_set"
    #: A class attribute holds the supported set, validated in ``run()``.
    CLASS_PROVIDER_SET = "class_provider_set"
    #: A provider -> config mapping; anything absent is unsupported.
    PROVIDER_MAPPING_KEYS = "provider_mapping_keys"
    #: Source explicitly hands an OpenAI model, key, and base URL to the agent.
    EXPLICIT_OPENAI_HANDOFF = "explicit_openai_handoff"
    #: Source hands key, endpoint, and model through named agent variables or
    #: kwargs; the accepted providers are the ones that handoff names.
    EXPLICIT_ENDPOINT_HANDOFF = "explicit_endpoint_handoff"
    #: No static provider gate. Fail closed.
    UNDETERMINED = "undetermined"


class KeyResolution(StrEnum):
    """Where one agent reads its provider API key from.

    ``BaseAgent._env_sources`` is ``(self._extra_env, os.environ)`` in that
    order, and our credential lands in ``extra_env`` only: the API writes it
    into the agent's Harbor config ``env`` (``ge_core.harbor_process``), which
    ``AgentFactory`` passes as ``extra_env``, while ``local_runner._child_env``
    deliberately keeps provider credentials out of the Harbor process
    environment so a task cannot copy an agent token into its verifier.

    An agent that reaches the key through ``_get_env``/``_resolve_env`` or its
    ``MODEL_CONNECTION`` therefore sees ours.  One that reads ``os.environ``
    directly never does, however well it supports the provider.
    """

    #: Reads ``access.api_key`` / ``access.env`` from its ``MODEL_CONNECTION``.
    MODEL_CONNECTION = "model_connection"
    #: Reads through ``BaseAgent._get_env`` / ``_resolve_env`` (extra_env first).
    HARBOR_ENV = "harbor_env"
    #: Reads ``os.environ`` directly, which the platform never populates.
    OS_ENVIRON = "os_environ"
    #: Reads nothing itself; Harbor's scoped exec env carries ``extra_env``
    #: into the container, where the CLI reads it.
    SCOPED_ENV = "scoped_env"
    #: No key-resolving function identified. Fail closed.
    UNDETERMINED = "undetermined"


#: The two paths a provider-named credential can actually reach.
PLATFORM_REACHABLE_KEY_RESOLUTIONS = frozenset(
    {KeyResolution.MODEL_CONNECTION, KeyResolution.HARBOR_ENV}
)

#: The gateway also reaches a CLI that reads the container environment itself,
#: because its channel names the exact variables that CLI reads.
GATEWAY_REACHABLE_KEY_RESOLUTIONS = PLATFORM_REACHABLE_KEY_RESOLUTIONS | {
    KeyResolution.SCOPED_ENV
}


@dataclass(frozen=True)
class HarnessProviderSupport:
    """One measured row: which providers this harness's ``run()`` accepts."""

    harness: str
    #: Dotted module inside the installed ``harbor`` package.
    module: str
    gate_kind: GateKind
    #: Symbol the gate reads, when the gate is a named mapping or set.
    gate_symbol: str | None
    #: The full accepted set: symbol-derived providers plus ``branch_providers``.
    accepted_providers: frozenset[str]
    #: Providers accepted by an explicit branch rather than by the symbol.
    branch_providers: frozenset[str]
    #: Exact source substrings that must still be present for the row to hold.
    evidence: tuple[str, ...]
    #: Separator the agent splits ``provider<sep>model`` on. Anything other than
    #: ``/`` cannot be reached by a Harbor-style route name at all.
    model_name_separator: str
    note: str
    #: Function whose body resolves the provider API key, when one was found.
    key_symbol: str | None = None
    #: Measured from that function's body.
    key_resolution: KeyResolution = KeyResolution.UNDETERMINED
    routing_class: HarnessRoutingClass = HarnessRoutingClass.UNPROVEN
    routing_mechanism: HarnessRoutingMechanism = HarnessRoutingMechanism.UNDETERMINED
    gateway_protocol: GatewayProtocol = GatewayProtocol.UNPROVEN
    gateway_evidence: tuple[str, ...] = ()
    gateway_blocker: str | None = None
    #: How the platform gateway reaches this harness; None means the wire
    #: protocol's default channel.
    gateway_channel: GatewayChannel | None = None
    #: Channels earlier pins launched this harness under; a stored run that carries
    #: one's model prefix and fixed kwargs is read under it.
    earlier_gateway_channels: tuple[GatewayChannel, ...] = ()
    #: How this agent is told to compact at a run's context window; None sends
    #: nothing. Its own values, never part of the job's shared channel.
    compaction: CompactionSetting | None = None
    #: What a team member may call this harness beside its own name: the program its
    #: installer puts on PATH, held to Harbor's version command by a test.
    programs: tuple[str, ...] = ()
    #: The model API it calls through its gateway channel, when that is not the
    #: channel's usual one (`_team_wire`).
    wire: str | None = None
    #: It takes a Google API key for Gemini's own API, whatever its native sign-in.
    takes_gemini_key: bool = False
    #: SHA-256 of the installed agent source; provenance, never compared.
    source_sha256: str = ""


def gateway_channel_for(harness: str) -> GatewayChannel:
    """The delivery channel for one source-proven gateway route. Fails closed."""
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if row is None:
        raise ValueError(f"{harness} has no source-proven gateway route")
    if row.gateway_blocker is not None:
        raise ValueError(row.gateway_blocker)
    if row.gateway_protocol is GatewayProtocol.UNPROVEN:
        raise ValueError(f"{harness} has no source-proven gateway route")
    return row.gateway_channel or gateway_protocol_definition(row.gateway_protocol)


#: Not read off `MODEL_CONNECTION`: Harbor 0.25 says `gemini` for `antigravity-cli`,
#: but `agy` signs in only with an OAuth token file, so no Google API key is offered.
_ANNOTATED_PROVIDERS: dict[str, CredentialProvider] = {
    "antigravity-cli": CredentialProvider.ANTIGRAVITY,
    # grok-build declares no MODEL_CONNECTION: a native xAI slug signs in with a
    # `grok login` session (harbor-patches #39); routed prefixes ride the gateway.
    "grok-build": CredentialProvider.XAI,
    # cursor-cli declares no MODEL_CONNECTION: a key or a login file, never a
    # provider prefix Harbor could read a credential off.
    "cursor-cli": CredentialProvider.CURSOR,
}


def annotated_provider(harness: str) -> CredentialProvider | None:
    """The provider we state for a harness ourselves, which outranks Harbor's own."""
    if custom_agent_binding(harness) is not None:
        return CredentialProvider.OPENROUTER
    return _ANNOTATED_PROVIDERS.get(harness)


def credential_provider_named(value: object) -> CredentialProvider | None:
    """Our provider for a name Harbor uses, under any of Harbor's aliases for it."""
    name = str(value)
    for candidate in (name, *sorted(harbor_provider_names(name) - {name})):
        try:
            return CredentialProvider(candidate)
        except ValueError:
            continue
    return None


def native_credential_provider(harness: str) -> CredentialProvider | None:
    """The provider whose own sign-in or key this harness takes, by its pinned row."""
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if (
        row
        and row.gate_kind is GateKind.CONNECTION_DEFAULT_PROVIDER
        and len(row.accepted_providers) == 1
    ):
        return credential_provider_named(next(iter(row.accepted_providers)))
    return annotated_provider(harness)


def harness_credential_kinds(
    harness: str, provider: CredentialProvider | None
) -> tuple[CredentialKind, ...]:
    """Which credential kinds may drive *harness*, given its provider: its provider
    row's kinds when that row's credential provider is *provider*, else an API key."""
    if provider is None:
        return ()
    row = provider_for_harness(harness)
    if row is not None and row.credential_provider is provider:
        return row.cli_kinds
    return (CredentialKind.API_KEY,)


def proxy_protocol(provider: CredentialProvider) -> GatewayProtocol:
    """Use the provider's wire protocol, defaulting to the proxy's OpenAI surface."""
    upstream = provider_upstream(provider)
    return upstream.client_protocol if upstream else GatewayProtocol.OPENAI_COMPATIBLE


def offers_proxy(harness: str, provider: CredentialProvider) -> bool:
    """Pair native CLIs with their own proxies and keep generic clients available."""
    cli = provider_for_harness(harness)
    if cli and cli.native_models_only:
        return cli.credential_provider is provider
    if cli is None or cli.credential_provider not in PROXY_PROVIDERS:
        return True
    if cli.credential_provider == provider:
        return True
    if proxy_protocol(cli.credential_provider) != proxy_protocol(provider):
        return False
    return not any(
        row.harness and row.credential_provider == provider
        for row in MODEL_PROVIDERS.values()
    )


def supports_proxy(harness: str) -> bool:
    """Only offer clients with verified key and URL delivery."""
    try:
        channel = gateway_channel_for(harness)
    except ValueError:
        return False
    return (
        channel.harbor_provider in {"openai", "anthropic"}
        and channel.agent_kwargs.get("llm_type") != "litellm"
    )


def launch_proxy_supported(harness: str, provider: CredentialProvider) -> bool:
    """Match a launch's explicit proxy choices to its reach and native catalog."""
    cli = provider_for_harness(harness)
    return (
        provider in PROXY_PROVIDERS
        and supports_proxy(harness)
        and (
            not cli or not cli.native_models_only or cli.credential_provider is provider
        )
    )


def harness_admits_model(harness: str, model: str) -> bool:
    """Check the model family where the harness runs only its native catalog."""
    cli = provider_for_harness(harness)
    return (
        not cli
        or not cli.native_models_only
        or cli.admits_model(model.rpartition("/")[2])
    )


@dataclass(frozen=True)
class TeamCliRoute:
    """How one team member's harness runs on one kind of saved credential."""

    harness: str
    mode: str
    #: The row whose model list and names this credential uses.
    catalog_provider: ModelProvider
    protocol: str


def seat_harnesses(cli: str, model: str | None = None) -> tuple[str, ...]:
    """The harnesses a member's `cli` names, itself or those running that program: first
    one whose provider *model* starts with, then one whose main program it is."""
    if cli in PINNED_HARNESS_PROVIDER_SUPPORT:
        return (cli,)
    maker = re.split("[/-]", model or "")[0]

    def rank(row: HarnessProviderSupport) -> tuple[bool, bool]:
        """Sorts the likeliest harness first; equal ones keep the registry's order."""
        own = provider_for_harness(row.harness)
        named = own is not None and maker in (own.id, own.harbor_model_prefix)
        return not named, row.programs[0] != cli

    rows = PINNED_HARNESS_PROVIDER_SUPPORT.values()
    return tuple(
        row.harness for row in sorted((r for r in rows if cli in r.programs), key=rank)
    )


def _team_wire(harness: str) -> str | None:
    """The model API *harness* calls through a key and base URL, or None without one."""
    try:
        channel = gateway_channel_for(harness)
    except ValueError:
        return None
    wire = PINNED_HARNESS_PROVIDER_SUPPORT[harness].wire
    anthropic = channel.harbor_provider == "anthropic"
    return wire or ("messages" if anthropic else "chat_completions")


def _harness_route(
    harness: str, provider: CredentialProvider, kind: CredentialKind
) -> TeamCliRoute | None:
    """The route an ordinary run of *harness* gives this credential, or None."""
    wire = _team_wire(harness)
    if kind is CredentialKind.API_PROXY:
        if wire is None or not launch_proxy_supported(harness, provider):
            return None
        row = MODEL_PROVIDERS[PROXY_PROVIDERS[provider][0]]
        return TeamCliRoute(harness, "proxy", row, wire)
    key_row = litellm_byok_provider(provider)
    native = native_credential_provider(harness)
    if kind is CredentialKind.API_KEY and provider is CredentialProvider.GOOGLE:
        takes = PINNED_HARNESS_PROVIDER_SUPPORT[harness].takes_gemini_key
        if takes or native is provider:
            google = MODEL_PROVIDERS[provider.value]
            return TeamCliRoute(harness, "gemini", google, "gemini")
    if native is provider:
        own = provider_for_harness(harness) or key_row
        if own is None or kind not in harness_credential_kinds(harness, provider):
            return None
        if kind is CredentialKind.OAUTH_SUBSCRIPTION:
            return TeamCliRoute(harness, "login", own, own.login_protocol)
        return TeamCliRoute(harness, "native", own, wire or own.login_protocol)
    if (cli := provider_for_harness(harness)) is not None and cli.native_models_only:
        return None
    if kind is CredentialKind.API_KEY and key_row is not None and wire is not None:
        return TeamCliRoute(harness, "byok", key_row, wire)
    # OpenRouter's direct route (`routes_openrouter_model`): the CLI holds the key.
    if (
        kind is CredentialKind.API_KEY
        and key_row is not None
        and provider is CredentialProvider.OPENROUTER
        and harness_accepts_provider(harness, provider.value)
        and harness_key_path_is_reachable(harness)
    ):
        return TeamCliRoute(harness, "direct", key_row, "chat_completions")
    return None


def team_cli_route(
    cli: str, provider: CredentialProvider, kind: CredentialKind
) -> TeamCliRoute:
    """The one way *cli* runs on a credential of this provider and kind. A program
    several harnesses install means the credential's own one, else the first of them."""
    harnesses = seat_harnesses(cli)
    if not harnesses:
        raise ValueError(f"{cli} is not a harness or a program one installs")
    own = [name for name in harnesses if native_credential_provider(name) is provider]
    route = _harness_route((own or harnesses)[0], provider, kind)
    if route is None:
        raise ValueError(f"{cli} has no team route for {provider} {kind}")
    return route


def provider_address(provider: CredentialProvider) -> str | None:
    """*provider*'s own API address without its version path, or None for one that
    publishes none."""
    from ge_core.adapters.provider_http_catalogs import GoogleModelsCatalog

    if provider is CredentialProvider.GOOGLE:
        return GoogleModelsCatalog.ENDPOINT.removesuffix("/v1beta/models")
    upstream = provider_upstream(provider)
    return upstream.api_base.removesuffix("/v1") if upstream else None


def team_owner_route(cli: str, model: str) -> TeamCliRoute:
    """How *cli* runs *model* on the platform's gateway, with no saved credential: the
    model's name gives the provider, a self-hosted one's included."""
    harness = next(iter(seat_harnesses(cli, model)), None)
    wire = _team_wire(harness) if harness else None
    native = provider_for_harness(harness) if harness else None
    if harness is None or wire is None or (native and native.native_models_only):
        raise ValueError(f"{cli} has no team route on the platform gateway")
    provider = (
        SELF_HOSTED_MODEL_PREFIX
        if is_self_hosted_model(model)
        else gateway_provider_for_model(model).id
    )
    return TeamCliRoute(harness, "byok", MODEL_PROVIDERS[provider], wire)


@dataclass(frozen=True)
class TeamCredential:
    """Role-specific evidence supplied by the caller, without credential material."""

    credential_id: UUID
    role: CredentialRole
    provider: CredentialProvider
    kind: CredentialKind
    route: str
    catalog: ModelCatalog = field(repr=False)


@dataclass(frozen=True)
class TeamModelChoice:
    """One compatible selection. This neither authorizes nor launches a client."""

    role: CredentialRole
    credential_id: UUID
    provider: CredentialProvider
    kind: CredentialKind
    route: str
    protocol: str
    harness: str | None
    version: str | None
    requested_model: str
    model: str
    effort: str | None
    channel: GatewayChannel | None


class TeamCatalogUnread(ValueError):
    """The selected credential's own model list is stale, failed or not its own."""


def _team_funding(
    credential: TeamCredential | None, selected: UUID | None, role: CredentialRole
) -> TeamCredential:
    """Require an explicit role binding and its own current catalog."""
    if (
        credential is None
        or selected is None
        or credential.role is not role
        or credential.credential_id != selected
    ):
        raise ValueError(f"expected the selected {role} credential")
    catalog = credential.catalog
    # Review #4357: USER_LISTED returns the selected sign-in ID even for OAuth
    # (model_catalogs._release_catalog). An unscoped host list cannot establish it.
    if (
        catalog.credential_id != selected
        or catalog.provider is not credential.provider
        or catalog.freshness is not CatalogFreshness.FRESH
        or catalog.reason is not None
    ):
        raise TeamCatalogUnread("expected a fresh catalog for the selected credential")
    return credential


def _team_catalog_model(
    funding: TeamCredential,
    provider: ModelProvider,
    version: str | None,
    model: str,
    effort: str | None,
    harness: str | None = None,
    *,
    authored: bool = False,
    allow_default_effort: bool = False,
) -> tuple[CatalogModel, str | None]:
    """Match the complete catalog ID, else a listed model with one of its tiers, which
    the seat must name when its harness can use them, unless it keeps its effort."""
    from ge_core.cli_listing import listing_provider_id, listing_row
    from ge_core.harbor.launch_options import (
        effort_option,
        harbor_takes_effort,
        takes_a_tier,
    )

    listing = listing_row(listing_provider_id(provider))
    own_list = listing if funding.route != "proxy" else None
    release = funding.catalog.listed_release
    if own_list is not None and own_list.per_version:
        mismatched = release is None or version not in (None, release)
    else:
        mismatched = release is not None
    if mismatched:
        raise ValueError("catalog does not match the selected executable version")
    if team_model_is_self_hosted(model):
        raise ValueError("self-hosted team models are unsupported")
    names = [
        (item, name)
        for item in funding.catalog.models
        for name in {item.provider_model_id, item.harbor_model_name}
    ]
    matches: list[tuple[CatalogModel, str | None]] = [
        (item, None) for item, name in names if name == model
    ] or [
        (item, level)
        for item, name in names
        for level in item.efforts
        if model == f"{name}-{level}"
    ]
    if authored and effort is not None and not matches:
        # A level the list lacks, written into the name.
        matches = [(i, effort) for i, name in names if model == f"{name}-{effort}"]
    if len(matches) != 1:
        raise ValueError("expected one exact team model in the credential catalog")
    ((item, tier),) = matches
    if (
        not item.available
        or not item.provider_model_id
        or (
            item.provider != funding.provider.value
            # A CLI's own list may name no provider (API ones before 2026-12-19): the
            # sign-in it was read with does.
            and not (
                item.provider is None
                and own_list is not None
                and provider.harness is not None
            )
        )
        or item.harbor_model_name != provider.harbor_model_name(item.provider_model_id)
        or team_model_is_self_hosted(item.provider_model_id)
    ):
        raise ValueError("unavailable or inconsistent team model")
    if authored:
        # What the command says, then the name; one Harbor cannot pass stops neither.
        # Review finding (an effort the command cannot take beats the name's) shown
        # invalid: `used_reasoning` drops that effort before a seat gets here.
        named = (level for level in (effort, tier) if level is not None)
        return item, next(
            (n for n in named if harness and harbor_takes_effort(harness, n)), None
        )
    if tier is not None and effort is not None and tier != effort:
        raise ValueError("model suffix conflicts with the selected effort")
    effort = tier if tier is not None else effort
    if allow_default_effort and effort is None:
        return item, None
    if item.efforts and effort not in item.efforts:
        gateway = funding.route in ("proxy", "byok")
        option = harness and effort_option(
            harness, funding.provider.value if gateway else None
        )
        if (
            effort is not None
            or harness is None
            or (option and takes_a_tier(option, item.efforts))
        ):
            raise ValueError("choose an explicit effort listed for this model")
    return item, effort


def _team_cli_choice(
    cli: str,
    version: str | None,
    requested: str | None,
    effort: str | None,
    funding: TeamCredential,
    options: Mapping[str, Any] = MappingProxyType({}),
    *,
    authored: bool = False,
    allow_default_effort: bool = False,
) -> TeamModelChoice:
    """Check a selected model, effort and options against this credential's own list. An
    *authored* seat's effort is never refused: one Harbor cannot pass is left out."""
    from ge_core.harbor.launch_options import (
        EFFORT_OPTION,
        admit_launch_options,
        catalog_choices_for,
    )

    route = team_cli_route(cli, funding.provider, funding.kind)
    if route.mode != funding.route:
        raise ValueError("unsupported team provider, credential kind or route")
    provider = route.catalog_provider
    if not isinstance(requested, str) or not requested:
        raise ValueError("team CLI requires an explicit model")
    if effort is not None and (not isinstance(effort, str) or not effort):
        raise ValueError("expected a named reasoning effort")
    if (
        route.mode == "gemini"
        and native_credential_provider(route.harness) is not CredentialProvider.GOOGLE
        and not requested.startswith("gemini-api://gemini-")
    ):
        raise ValueError("native Gemini requires a Gemini API model")
    if route.mode != "gemini" and requested.startswith("gemini-api://"):
        raise ValueError("native Gemini requires a Google key")
    model = requested.removeprefix("gemini-api://")
    if "{reasoning}" in model:
        if effort is None or not model.endswith("-{reasoning}"):
            raise ValueError("unsupported team model effort template")
        model = model.replace("{reasoning}", effort)
    item, effort = _team_catalog_model(
        funding,
        provider,
        version,
        model,
        effort,
        route.harness,
        authored=authored,
        allow_default_effort=allow_default_effort,
    )
    if not harness_admits_model(route.harness, item.provider_model_id):
        raise ValueError("model does not match the harness's native catalog")
    mediated = route.mode in ("proxy", "byok")
    channel = gateway_channel_for(route.harness) if mediated else None
    # OpenRouter's rule reads the whole name (`openrouter/vendor/model`), others the ID.
    if route.mode != "proxy" and not any(
        provider.admits_model(name)
        for name in (item.provider_model_id, item.harbor_model_name)
    ):
        raise ValueError("model does not match the selected provider")
    if effort is not None and not authored:
        admit_launch_options(
            route.harness,
            {EFFORT_OPTION: effort},
            catalog_choices=catalog_choices_for([item]),
            gateway_provider=funding.provider.value if mediated else None,
        )
    # As in an ordinary run, a proxy takes every option and the gateway only its own.
    admit_launch_options(
        route.harness,
        {name: value for name, value in options.items() if name != EFFORT_OPTION},
        catalog_choices=catalog_choices_for([item]),
        gateway_provider=funding.provider.value if route.mode == "byok" else None,
    )
    return TeamModelChoice(
        funding.role,
        funding.credential_id,
        funding.provider,
        funding.kind,
        route.mode,
        route.protocol,
        route.harness,
        version or funding.catalog.listed_release,
        requested,
        item.harbor_model_name if route.mode == "byok" else item.provider_model_id,
        effort,
        channel,
    )


def resolve_team_seat(
    member: Mapping[str, Any],
    selection: SeatChoice | None,
    *,
    version: str | None,
    credential: TeamCredential | None,
    allow_default_effort: bool = False,
) -> TeamModelChoice | None:
    """Check explicit effort against the seat's route and list. Inherited effort
    stays permissive. A launcher can keep default effort on an explicit pick."""
    if member.get("cli") == "script":
        if (
            selection is not None
            or credential is not None
            or member.get("model") is not None
            or member.get("reasoning") is not None
        ):
            raise ValueError("script seats cannot select a model or credential")
        return None
    funding = _team_funding(
        credential, selection.credential_id if selection else None, CredentialRole.AGENT
    )
    options: Mapping[str, Any] = {}
    authored = True
    if isinstance(selection, SeatOverride):
        member = selection.override.apply(dict(member))
        authored = selection.override.reasoning is None
    elif isinstance(selection, SeatTarget):
        authored = False
        if selection.compaction is not None:
            raise ValueError("unsupported team seat option")
        if (selection.gateway == "litellm") != (funding.route == "byok"):
            raise ValueError("seat gateway and credential route disagree")
        member = selection.runtime()
        options = selection.options
    return _team_cli_choice(
        member.get("cli", ""),
        version,
        member.get("model"),
        member.get("reasoning"),
        funding,
        options,
        authored=authored,
        allow_default_effort=allow_default_effort,
    )


def resolve_team_judge(
    judge: TeamJudge,
    *,
    version: str | None,
    credential: TeamCredential | None,
) -> TeamModelChoice:
    """Resolve the verifier from its own selectors, never a seat or a rubric default."""
    funding = _team_funding(credential, judge.credential_id, CredentialRole.JUDGE)
    selector = judge.env.get("REWARDKIT_JUDGE")
    provider = judge_provider_for_selector(selector)
    if (
        not selector
        or not provider
        or refused_job_env_selector_names(judge.env)
        or provider.credential_provider is not funding.provider
        or not provider.serves(ModelSurface.JUDGE)
    ):
        raise ValueError("unsupported team judge selector or credential")
    effort = judge.env.get(provider.judge_effort_env or "")
    if provider.harness:
        if funding.route == "byok":
            raise ValueError("a keyed judge requires its own gateway selector")
        return _team_cli_choice(
            provider.harness, version, judge.env.get("REWARDKIT_MODEL"), effort, funding
        )
    if (
        version is not None
        or funding.kind is not CredentialKind.API_KEY
        or funding.route != "byok"
        or own_key_judge_row(selector) is None
    ):
        raise ValueError("unsupported keyed team judge route")
    model = own_key_judge_model(selector)
    item, effort = _team_catalog_model(funding, provider, None, model, effort)
    if item.provider_model_id != model or (effort and effort not in item.efforts):
        raise ValueError("judge model or effort does not match the catalog")
    return TeamModelChoice(
        funding.role,
        funding.credential_id,
        funding.provider,
        funding.kind,
        funding.route,
        "chat_completions",
        None,
        None,
        selector,
        model,
        effort,
        None,
    )


def proxy_launch(
    harness: str, model: str, kwargs: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Give Harbor the CLI's transport and the exact model slug the proxy listed."""
    channel = gateway_channel_for(harness)
    return channel.harbor_model(model.rsplit("/", 1)[-1]), {
        **kwargs,
        **channel.agent_kwargs,
    }


#: How a harness on Gemini's own API receives the key and address of a team's hub.
_TEAM_GEMINI_CHANNEL = GatewayChannel(
    harbor_provider="gemini",
    harbor_model_prefix="google",
    reported_model_prefix=None,
    api_key_env="GEMINI_API_KEY",
    base_url_env="GOOGLE_GEMINI_BASE_URL",
    base_url_suffix="",
)


def team_seat_run(
    route: TeamCliRoute,
    model: str,
    *,
    upstream: str | None = None,
    effort: str | None = None,
    options: Mapping[str, Any] = MappingProxyType({}),
    version: str | None = None,
    digests: str | None = None,
) -> TeamSeatRun:
    """The agent entry an ordinary run of this pick gives Harbor. *upstream* is what
    the hub relays this seat to, or None for a seat that signs in itself."""
    from ge_core.harbor.harness_hosts import provider_hosts, run_hosts
    from ge_core.harbor.harness_releases import harness_release
    from ge_core.harbor.launch_options import EFFORT_OPTION, name_says_effort
    from ge_core.pinned_clis import UPDATE_OFF

    kwargs = dict(options)
    if effort is not None and not name_says_effort(route.harness, model, effort):
        kwargs[EFFORT_OPTION] = effort
    release = harness_release(route.harness)
    if release is not None and version is not None:
        kwargs[release.version_kwarg] = version
        if release.digests_kwarg is not None and digests is not None:
            kwargs[release.digests_kwarg] = digests
    env: dict[str, str] = {}
    if upstream is None:
        model_name = route.catalog_provider.harbor_model_name(model)
    else:
        gemini = route.mode == "gemini"
        channel = _TEAM_GEMINI_CHANNEL if gemini else gateway_channel_for(route.harness)
        model_name = channel.harbor_model(model)
        hub = "{base_url}"
        kwargs |= channel.agent_kwargs_for(base_url=hub, gateway_model=model)
        env = channel.runtime_env(key="{key}", base_url=hub)
    endpoints: tuple[str, ...] = (upstream,) if upstream else ()
    if not upstream and route.mode == "gemini":
        # Harbor's Antigravity row names no Google key, so no host would open for one.
        google = provider_hosts(frozenset(["google"]))
        endpoints = tuple(f"https://{host}" for host in google)
    hosts = run_hosts(route.harness, model_name, endpoints)
    relayed = urlsplit(upstream).hostname if upstream else None
    return TeamSeatRun(
        name=route.harness,
        model_name=model_name,
        kwargs=kwargs,
        env={**env, **UPDATE_OFF.get(route.harness, {})},
        extra_allowed_hosts=tuple(
            host for host in (hosts.inference if hosts else ()) if host != relayed
        ),
        setup_hosts=(*hosts.setup, *hosts.installers) if hosts else (),
    )


def recorded_gateway_channels(harness: str) -> tuple[GatewayChannel, ...]:
    """Every channel a stored run of this harness may carry: earlier pins' first,
    today's last. Fails closed like `gateway_channel_for`."""
    current = gateway_channel_for(harness)
    return (*PINNED_HARNESS_PROVIDER_SUPPORT[harness].earlier_gateway_channels, current)


def compaction_setting_for(harness: str) -> CompactionSetting | None:
    """This harness's compaction setting, or None when its row states none."""
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    return row.compaction if row is not None else None


def harness_takes_compaction(harness: str) -> bool:
    """Whether this harness's row states a compaction setting."""
    return compaction_setting_for(harness) is not None


def compaction_lands(harness: str, context_length: int | None) -> bool:
    """Whether this harness's setting makes it compact at 90% of that context length."""
    setting = compaction_setting_for(harness)
    return (
        setting is not None
        and context_length is not None
        and setting.lands(context_length)
    )


def harness_accepts_provider(harness: str, provider: str) -> bool:
    """Does pinned Harbor's ``harness`` actually run ``provider`` models?

    False for an unknown harness and for one whose gate could not be measured:
    the caller is deciding whether to offer a paid launch.  This answers the
    provider gate only -- see ``harness_key_path_is_reachable`` for whether the
    credential can reach the agent at all.
    """
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if row is None:
        return False
    if row.model_name_separator != HARBOR_MODEL_NAME_SEPARATOR:
        # The gate exists but no `provider/model` route name reaches it.
        return False
    return not harbor_provider_names(provider).isdisjoint(row.accepted_providers)


def direct_route_records_no_provider(harness: str) -> bool:
    """Is this an installed CLI the direct OpenRouter route runs? No GE port counts
    its calls into ``served_by_calls``, so only the gateway records its provider."""
    return (
        harness_accepts_provider(harness, "openrouter")
        and harness_key_path_is_reachable(harness)
        and custom_agent_binding(harness) is None
    )


#: Pinned Harbor's `provider_aliases()`, kept here so the roster needs no Harbor to read
#: a provider name; a pin move that changes the map fails the registry tests.
PINNED_PROVIDER_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "ai21_chat": "ai21",
        "anthropic_text": "anthropic",
        "bedrock": "amazon-bedrock",
        "cohere_chat": "cohere",
        "github_copilot": "github-copilot",
        "google": "gemini",
        "litellm_proxy": "openai",
        "llamaapi": "llama",
        "openai_responses": "openai-responses",
        "together_ai": "together",
        "vercel": "vercel_ai_gateway",
    }
)


def harbor_provider_names(provider: str) -> frozenset[str]:
    """Every name pinned Harbor reads as ``provider``: its own and each alias, so
    our `google` and Harbor 0.25's `gemini` are one provider."""
    aliases = PINNED_PROVIDER_ALIASES
    canonical = aliases.get(provider, provider)
    return frozenset(
        {canonical, *(alias for alias, name in aliases.items() if name == canonical)}
    )


def harness_is_credentialless(harness: str) -> bool:
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    return row is not None and row.routing_class is HarnessRoutingClass.CREDENTIALLESS


def credentialless_harnesses() -> frozenset[str]:
    return frozenset(
        harness
        for harness, row in PINNED_HARNESS_PROVIDER_SUPPORT.items()
        if row.routing_class is HarnessRoutingClass.CREDENTIALLESS
    )


def harness_key_path_is_reachable(harness: str) -> bool:
    """Can our credential channel deliver a provider key to this harness?

    Accepting the provider and receiving the key are separate facts, and a
    harness that fails the second dies at launch exactly as loudly as one that
    fails the first.  Fail closed on unknown and unmeasured.
    """
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if row is None:
        return False
    return row.key_resolution in PLATFORM_REACHABLE_KEY_RESOLUTIONS


def rederive_harness_provider_support() -> dict[str, HarnessProviderSupport]:
    """Re-extract every source-derived field from installed Harbor.
    ``provider_support_drift`` compares the facts; ``source_sha256`` is provenance.
    """
    rederived: dict[str, HarnessProviderSupport] = {}
    parsed_sources: dict[str, ast.Module] = {}
    parsed_methods: dict[Callable[..., object], ast.Module | None] = {}
    for harness, row in PINNED_HARNESS_PROVIDER_SUPPORT.items():
        binding = custom_agent_binding(harness)
        if binding is not None:
            agent_class = load_custom_agent_class(binding)
            source_sha256 = custom_agent_source_sha256(binding)
            support = _custom_provider_support(binding, source_sha256=source_sha256)
            if not _custom_routing_symbol_is_called(
                binding,
                agent_class=agent_class,
                source_sha256=source_sha256,
                parsed_methods=parsed_methods,
            ):
                support = replace(
                    support,
                    accepted_providers=frozenset(),
                    key_resolution=KeyResolution.UNDETERMINED,
                    gateway_protocol=GatewayProtocol.UNPROVEN,
                    gateway_channel=None,
                )
            rederived[harness] = support
            continue
        source = _module_source(row.module)
        rederived[harness] = replace(
            row,
            accepted_providers=_derive_accepted_providers(
                row, source, parsed_sources=parsed_sources
            ),
            key_resolution=_derive_key_resolution(
                row, source, parsed_sources=parsed_sources
            ),
            gateway_protocol=_derive_gateway_protocol(row, source),
            gateway_blocker=_derive_gateway_blocker(row, source),
            source_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        )
    return rederived


def installed_source_sha256(harness: str) -> str | None:
    """Digest of the installed agent source that a run of ``harness`` executes."""
    binding = custom_agent_binding(harness)
    if binding is not None:
        return custom_agent_source_sha256(binding)
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if row is None:
        return None
    source = _module_source(row.module)
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def provider_support_drift(
    rederived: Mapping[str, HarnessProviderSupport],
) -> tuple[str, ...]:
    """Harnesses whose re-derived provider facts differ from the table's."""
    pinned = PINNED_HARNESS_PROVIDER_SUPPORT
    return tuple(
        sorted(
            name
            for name in set(pinned) | set(rederived)
            if name not in pinned
            or name not in rederived
            or replace(rederived[name], source_sha256="")
            != replace(pinned[name], source_sha256="")
        )
    )


def _custom_provider_support(
    binding: CustomAgentBinding, *, source_sha256: str | None = None
) -> HarnessProviderSupport:
    """Build the source-bound provider support row for one custom agent binding."""
    return HarnessProviderSupport(
        harness=binding.name,
        module=binding.import_path.partition(":")[0],
        gate_kind=GateKind.EXPLICIT_OPENAI_HANDOFF,
        gate_symbol="DIRECT_MODEL_CONNECTION",
        accepted_providers=frozenset({"openai", "openrouter"}),
        branch_providers=frozenset(),
        evidence=(),
        model_name_separator=HARBOR_MODEL_NAME_SEPARATOR,
        source_sha256=(
            source_sha256
            if source_sha256 is not None
            else custom_agent_source_sha256(binding)
        ),
        note="Direct BaseAgent uses the shared scoped LiteLLM model connection.",
        key_symbol="scoped_model_kwargs",
        key_resolution=KeyResolution.MODEL_CONNECTION,
        routing_class=HarnessRoutingClass.SHARED_ROUTING,
        routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
        gateway_protocol=binding.gateway_protocol,
        gateway_channel=binding.gateway_channel,
        gateway_blocker=binding.admission_blocker,
        wire=binding.model_api_operation,
    )


def _custom_routing_symbol_is_called(
    binding: CustomAgentBinding,
    *,
    agent_class: type[object] | None = None,
    source_root: Path | None = None,
    source_sha256: str | None = None,
    parsed_methods: dict[Callable[..., object], ast.Module | None] | None = None,
) -> bool:
    """Confirm ``run`` reaches the declared model-routing seam."""
    if source_sha256 is None:
        root = source_root or Path(__file__).resolve().parents[1]
        # Validate the complete closure before inspecting the loaded entry point.
        custom_agent_source_sha256(binding, source_root=root)
    loaded = agent_class or load_custom_agent_class(binding)
    methods: dict[str, Callable[..., object]] = {}
    for owner in loaded.__mro__:
        for name, descriptor in owner.__dict__.items():
            if name in methods:
                continue
            candidate = (
                descriptor.__func__
                if isinstance(descriptor, (classmethod, staticmethod))
                else descriptor
            )
            if inspect.isfunction(candidate):
                methods[name] = cast("Callable[..., object]", candidate)

    pending = ["run"]
    visited: set[str] = set()
    while pending:
        method_name = pending.pop()
        if method_name in visited:
            continue
        visited.add(method_name)
        method = methods.get(method_name)
        if method is None:
            continue
        if parsed_methods is not None and method in parsed_methods:
            tree = parsed_methods[method]
            if tree is None:
                return False
        else:
            try:
                tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
            except (OSError, TypeError, IndentationError, SyntaxError):
                if parsed_methods is not None:
                    parsed_methods[method] = None
                return False
            if parsed_methods is not None:
                parsed_methods[method] = tree
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if (
                isinstance(function, ast.Name) and function.id == binding.routing_symbol
            ) or (
                isinstance(function, ast.Attribute)
                and function.attr == binding.routing_symbol
            ):
                return True
            if (
                isinstance(function, ast.Attribute)
                and isinstance(function.value, ast.Name)
                and function.value.id in {"self", "cls"}
            ):
                pending.append(function.attr)
    return False


# --- derivation ------------------------------------------------------------


def _module_source(module: str) -> str:
    """Read one agent module's source without importing it.

    Importing is what makes discovery expensive and order-dependent (several
    agent modules pull LiteLLM); the gate is a syntactic fact and does not
    need a live class.
    """
    import harbor

    root = Path(harbor.__path__[0])
    base = root.joinpath(*module.split(".")[1:])
    path = base.with_suffix(".py")
    if not path.exists():
        # Several agents are packages whose class lives in ``__init__``.
        path = base / "__init__.py"
    return path.read_text(encoding="utf-8")


def _parse_module_source(
    source: str, parsed_sources: dict[str, ast.Module] | None
) -> ast.Module:
    """Parse *source* once per `rederive_harness_provider_support()` call."""
    if parsed_sources is None:
        return ast.parse(source)
    tree = parsed_sources.get(source)
    if tree is None:
        tree = ast.parse(source)
        parsed_sources[source] = tree
    return tree


def _derive_accepted_providers(
    row: HarnessProviderSupport,
    source: str,
    *,
    parsed_sources: dict[str, ast.Module] | None = None,
) -> frozenset[str]:
    """Derive accepted providers for *row* from *source*, parsing at most once."""
    if any(fragment not in source for fragment in row.evidence):
        # A gate whose own source has moved is a gate we have not measured.
        return frozenset()
    derived: frozenset[str] | None
    match row.gate_kind:
        case GateKind.CONNECTION_DEFAULT_PROVIDER:
            derived = _connection_default_provider(
                _parse_module_source(source, parsed_sources)
            )
        case GateKind.RUN_REJECTS_OUTSIDE_SET:
            derived = _run_rejection_set(_parse_module_source(source, parsed_sources))
        case GateKind.CLASS_PROVIDER_SET | GateKind.PROVIDER_MAPPING_KEYS:
            derived = (
                None
                if row.gate_symbol is None
                else _string_members(
                    _assigned_value(
                        _parse_module_source(source, parsed_sources), row.gate_symbol
                    )
                )
            )
        case GateKind.EXPLICIT_OPENAI_HANDOFF:
            derived = frozenset({"openai"}) | _provider_membership_sets(
                _parse_module_source(source, parsed_sources)
            )
        case GateKind.EXPLICIT_ENDPOINT_HANDOFF:
            derived = frozenset()
        case _:
            # GateKind.UNDETERMINED, and any kind a future Harbor introduces.
            return frozenset()
    if derived is None:
        return frozenset()
    return derived | row.branch_providers


def _provider_membership_sets(tree: ast.AST) -> frozenset[str]:
    """Providers named by a ``provider in {...}`` test in the agent's source, the
    ones a handoff configures beyond OpenAI (opencode, 2026-10-22)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "provider"
            and any(isinstance(op, ast.In) for op in node.ops)
        ):
            for comparator in node.comparators:
                if isinstance(comparator, (ast.Set, ast.Tuple, ast.List)):
                    found.update(
                        element.value
                        for element in comparator.elts
                        if isinstance(element, ast.Constant)
                        and isinstance(element.value, str)
                    )
    return frozenset(found)


def _derive_key_resolution(
    row: HarnessProviderSupport,
    source: str,
    *,
    parsed_sources: dict[str, ast.Module] | None = None,
) -> KeyResolution:
    """Classify how ``row.key_symbol`` obtains the provider API key.

    Reads only that one function, because the mechanism an agent uses for an
    unrelated variable says nothing about the key.  ``grok-build`` resolves
    ``RUST_LOG`` through ``_get_env`` too; ``cline-cli`` calls ``os.environ``
    in ``install``.  Neither is the question.
    """
    if any(fragment not in source for fragment in row.evidence):
        return KeyResolution.UNDETERMINED
    if row.key_symbol is None:
        # A CLI that reads the container environment itself: the docstring
        # recipe is the measured fact, and it is covered by `row.evidence`.
        if row.key_resolution is KeyResolution.SCOPED_ENV:
            return KeyResolution.SCOPED_ENV
        return KeyResolution.UNDETERMINED
    parsed = _parse_module_source(source, parsed_sources)
    function = _find_function(parsed, row.key_symbol)
    if function is None:
        return KeyResolution.UNDETERMINED

    # Locals bound to `self.model_connection`, so `access.api_key` resolves.
    # The direct `self.model_connection.env` form is matched by `_roots_at`.
    aliases: set[str] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign) or not _is_model_connection(node.value):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                aliases.add(target.id)

    found: set[KeyResolution] = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "litellm_client_kwargs"
            and any(
                keyword.arg == "explicit_env"
                and isinstance(keyword.value, ast.Attribute)
                and isinstance(keyword.value.value, ast.Name)
                and keyword.value.value.id == "self"
                and keyword.value.attr == "_extra_env"
                for keyword in node.keywords
            )
        ):
            found.add(KeyResolution.MODEL_CONNECTION)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"_get_env", "_resolve_env"}
        ):
            found.add(KeyResolution.HARBOR_ENV)
        if isinstance(node, ast.Attribute):
            if node.attr in {"api_key", "env"} and _roots_at(node.value, aliases):
                found.add(KeyResolution.MODEL_CONNECTION)
            if (
                node.attr == "environ"
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            ):
                found.add(KeyResolution.OS_ENVIRON)

    # A reachable path anywhere in the key function is enough: `_resolve_env`
    # consults `extra_env` before `os.environ`, so our credential still wins.
    for candidate in (
        KeyResolution.MODEL_CONNECTION,
        KeyResolution.HARBOR_ENV,
        KeyResolution.OS_ENVIRON,
    ):
        if candidate in found:
            return candidate
    return KeyResolution.UNDETERMINED


def _derive_gateway_protocol(
    row: HarnessProviderSupport, source: str
) -> GatewayProtocol:
    if row.gateway_protocol is GatewayProtocol.UNPROVEN:
        return GatewayProtocol.UNPROVEN
    if any(fragment not in source for fragment in row.gateway_evidence):
        return GatewayProtocol.UNPROVEN
    if (
        row.gateway_protocol is GatewayProtocol.OPENAI_COMPATIBLE
        and not _openai_connection_supports_gateway_runtime()
    ):
        return GatewayProtocol.UNPROVEN
    if (
        row.gateway_protocol is GatewayProtocol.ANTHROPIC_COMPATIBLE
        and not _anthropic_connection_supports_gateway_runtime()
    ):
        return GatewayProtocol.UNPROVEN
    return row.gateway_protocol


def _derive_gateway_blocker(row: HarnessProviderSupport, source: str) -> str | None:
    """A blocker holds only while every fragment it cites is still in source."""
    if row.gateway_blocker is None:
        return None
    if any(fragment not in source for fragment in row.gateway_evidence):
        return None
    return row.gateway_blocker


def _openai_connection_supports_gateway_runtime() -> bool:
    from harbor.agents.agent_auth_resolution import PROVIDERS

    provider = PROVIDERS.get("openai")
    return bool(
        provider
        and "OPENAI_API_KEY" in provider.api_key_candidate_names
        and "OPENAI_BASE_URL" in provider.base_url_candidate_names
    )


def _anthropic_connection_supports_gateway_runtime() -> bool:
    from harbor.agents.agent_auth_resolution import PROVIDERS

    provider = PROVIDERS.get("anthropic")
    return bool(
        provider
        and "ANTHROPIC_API_KEY" in provider.api_key_candidate_names
        and "ANTHROPIC_BASE_URL" in provider.base_url_candidate_names
    )


def _is_model_connection(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "model_connection":
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "resolve_model_connection"
        and len(node.args) == 3
        and isinstance(node.args[2], ast.Attribute)
        and node.args[2].attr == "_resolve_env"
        and isinstance(node.args[2].value, ast.Name)
        and node.args[2].value.id == "self"
    )


def _roots_at(node: ast.expr, aliases: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in aliases
    return _is_model_connection(node)


def _find_function(
    tree: ast.Module, name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if "." in name:
        owner, method = name.split(".", 1)
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == owner:
                return next(
                    (
                        item
                        for item in cls.body
                        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                        and item.name == method
                    ),
                    None,
                )
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (
            node.name == name
        ):
            return node
    return None


def _statements(tree: ast.Module):
    """Module-level statements plus one level into class bodies."""
    for node in tree.body:
        yield node
        if isinstance(node, ast.ClassDef):
            yield from node.body


def _assigned_value(tree: ast.Module, symbol: str) -> ast.expr | None:
    for node in _statements(tree):
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == symbol:
                return node.value
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == symbol:
                    return node.value
    return None


def _string_members(value: ast.expr | None) -> frozenset[str] | None:
    """Keys of a dict literal, or elements of a set/frozenset/tuple/list."""
    if value is None:
        return None
    node: ast.expr = value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "frozenset"
        and len(node.args) == 1
        and not node.keywords
    ):
        node = node.args[0]
    items: list[ast.expr | None]
    if isinstance(node, ast.Dict):
        items = list(node.keys)
    elif isinstance(node, ast.Set | ast.Tuple | ast.List):
        items = list(node.elts)
    else:
        return None
    members: set[str] = set()
    for item in items:
        if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
            return None
        members.add(item.value)
    return frozenset(members)


def _connection_default_provider(tree: ast.Module) -> frozenset[str] | None:
    value = _assigned_value(tree, "MODEL_CONNECTION")
    if not isinstance(value, ast.Call):
        return None
    for keyword in value.keywords:
        if (
            keyword.arg == "default_provider"
            and isinstance(keyword.value, ast.Constant)
            and isinstance(keyword.value.value, str)
        ):
            return frozenset({keyword.value.value})
    return None


def _run_rejection_set(tree: ast.Module) -> frozenset[str] | None:
    """``if provider not in {...}: raise`` inside ``run()``."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name != "run":
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Compare):
                continue
            if len(inner.ops) != 1 or not isinstance(inner.ops[0], ast.NotIn):
                continue
            if not isinstance(inner.left, ast.Name) or inner.left.id != "provider":
                continue
            members = _string_members(inner.comparators[0])
            if members is not None:
                return members
    return None


# --- the pinned table ------------------------------------------------------


def _row(
    harness: str,
    module: str,
    gate_kind: GateKind,
    accepted: frozenset[str],
    note: str,
    *,
    gate_symbol: str | None = None,
    branch: frozenset[str] = frozenset(),
    evidence: tuple[str, ...] = (),
    separator: str = HARBOR_MODEL_NAME_SEPARATOR,
    key_symbol: str | None = None,
    key_resolution: KeyResolution = KeyResolution.UNDETERMINED,
    routing_class: HarnessRoutingClass = HarnessRoutingClass.UNPROVEN,
    routing_mechanism: HarnessRoutingMechanism = HarnessRoutingMechanism.UNDETERMINED,
    gateway_protocol: GatewayProtocol = GatewayProtocol.UNPROVEN,
    gateway_evidence: tuple[str, ...] = (),
    gateway_blocker: str | None = None,
    gateway_channel: GatewayChannel | None = None,
    earlier_gateway_channels: tuple[GatewayChannel, ...] = (),
    compaction: CompactionSetting | None = None,
    programs: tuple[str, ...] = (),
    wire: str | None = None,
    takes_gemini_key: bool = False,
) -> HarnessProviderSupport:
    """One harness's support row."""
    return HarnessProviderSupport(
        harness=harness,
        module=module,
        gate_kind=gate_kind,
        gate_symbol=gate_symbol,
        accepted_providers=accepted,
        branch_providers=branch,
        evidence=evidence,
        model_name_separator=separator,
        note=note,
        key_symbol=key_symbol,
        key_resolution=key_resolution,
        routing_class=routing_class,
        routing_mechanism=routing_mechanism,
        gateway_protocol=gateway_protocol,
        gateway_evidence=gateway_evidence,
        gateway_blocker=gateway_blocker,
        gateway_channel=gateway_channel,
        earlier_gateway_channels=earlier_gateway_channels,
        compaction=compaction,
        programs=programs,
        wire=wire,
        takes_gemini_key=takes_gemini_key,
    )


_OPENAI_CHANNEL = gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE)


def _openai_channel(**overrides: object) -> GatewayChannel:
    """The default OpenAI-compatible channel with harness-specific delivery."""
    return replace(_OPENAI_CHANNEL, **overrides)  # type: ignore[arg-type]


def _openrouter_named_channel(**overrides: object) -> GatewayChannel:
    """Harnesses whose openrouter branch is the endpoint seam: the model keeps
    its openrouter/ prefix and the gateway arrives under OpenRouter's names."""
    base = GatewayChannel(
        harbor_provider="openrouter",
        harbor_model_prefix=None,
        reported_model_prefix="openrouter",
        api_key_env="OPENROUTER_API_KEY",
        base_url_env="OPENROUTER_BASE_URL",
        base_url_suffix="/v1",
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


_UNDETERMINED_NOTE = (
    "No static provider gate in the pinned source; the accepted set cannot be "
    "measured, so no provider-selectable model is offered."
)

PINNED_HARNESS_PROVIDER_SUPPORT: dict[str, HarnessProviderSupport] = {
    row.harness: row
    for row in (
        _row(
            "oracle",
            "harbor.agents.oracle",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            routing_class=HarnessRoutingClass.CREDENTIALLESS,
            routing_mechanism=HarnessRoutingMechanism.CREDENTIALLESS,
        ),
        _row(
            "nop",
            "harbor.agents.nop",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            routing_class=HarnessRoutingClass.CREDENTIALLESS,
            routing_mechanism=HarnessRoutingMechanism.CREDENTIALLESS,
        ),
        _row(
            "acp",
            "harbor.agents.installed.acp",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=('env["ACP_RUNNER_REQUESTED_MODEL"] = self.model_name',),
            gateway_blocker=(
                "acp wraps a task-supplied ACP agent and forwards "
                "ACP_RUNNER_REQUESTED_MODEL to it; any gateway route belongs to "
                "that agent, not to Harbor's adapter."
            ),
        ),
        _row(
            "terminus-2",
            "harbor.agents.terminus_2.terminus_2",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            "Scoped model connection reaches the host-side model client.",
            branch=frozenset({"openai"}),
            evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "llm_kwargs, api_base = litellm_client_kwargs(",
                "self.model_connection,",
                "explicit_env=self._extra_env,",
                "api_base=self.options.api_base,",
            ),
            key_symbol="Terminus2.__init__",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "llm_kwargs, api_base = litellm_client_kwargs(",
                "self.model_connection,",
                "explicit_env=self._extra_env,",
                "api_base=self.options.api_base,",
            ),
            # Harbor's own argument: the free tokens below which it summarizes,
            # counted against the 1,000,000 Harbor assumes for a model it does not know.
            compaction=CompactionSetting(
                kwargs={"proactive_summarization_threshold": "{compact_free}"},
                assumed_window=1_000_000,
                most_context=1_111_111,
            ),
        ),
        _row(
            "claude-code",
            "harbor.agents.installed.claude_code",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"anthropic"}),
            (
                "MODEL_CONNECTION pins the provider, so the model-name prefix "
                "never selects one."
            ),
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="_resolve_auth_env",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SUBSCRIPTION_CLI,
            routing_mechanism=HarnessRoutingMechanism.EXTERNAL_CLI,
            gateway_protocol=GatewayProtocol.ANTHROPIC_COMPATIBLE,
            gateway_evidence=(
                'base_url_candidate_names=["ANTHROPIC_BASE_URL"],',
                '"ANTHROPIC_BASE_URL": (None if use_bedrock else '
                "access.execution_base_url),",
                'if "ANTHROPIC_BASE_URL" in env and "ANTHROPIC_MODEL" in env:',
            ),
            # Its compaction variable only: it compacts 33,000 below it (20,000 held
            # for output, 13,000 buffer), from 100,000 up to the 200,000 it assumes.
            compaction=CompactionSetting(
                env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "{compact_window}"},
                reserve=33_000,
                least_context=74_445,
                most_context=185_555,
            ),
            programs=("claude",),
        ),
        _row(
            "copilot-cli",
            "harbor.agents.installed.copilot_cli",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            "Scoped BYOK delivers the gateway endpoint, key, and full model ID.",
            branch=frozenset({"openai"}),
            evidence=(
                'env = {"COPILOT_PROVIDER_BASE_URL": byok}',
                '"COPILOT_PROVIDER_API_KEY",',
                "if (value := resolve_env(name)) is not None:",
                'self.model_name.split("/", 1)[-1]',
            ),
            key_symbol="_resolve_auth_env",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'base_url_destination_names={"default": "COPILOT_PROVIDER_BASE_URL"},',
                '"COPILOT_PROVIDER_API_KEY",',
                'self.model_name.split("/", 1)[-1]',
                'model_flag = f"--model={shlex.quote(model)}"',
            ),
            gateway_channel=_openai_channel(
                api_key_env="COPILOT_PROVIDER_API_KEY",
                base_url_env="COPILOT_PROVIDER_BASE_URL",
                extra_env={
                    "COPILOT_PROVIDER_TYPE": "openai",
                    "COPILOT_OFFLINE": "true",
                },
            ),
            # Its own compaction variable: a share of the 128,000 prompt tokens it
            # assumes, which must stay under its 0.95 blocking point.
            compaction=CompactionSetting(
                env={"COPILOT_BACKGROUND_COMPACTION_THRESHOLD": "{compact_share}"},
                assumed_window=128_000,
                most_context=135_111,
            ),
            programs=("copilot",),
        ),
        _row(
            "aider",
            "harbor.agents.installed.aider",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"anthropic", "openai"}),
            (
                "Aider hands the whole name to LiteLLM; the connection names OpenAI "
                "chat and Anthropic messages, with a key and endpoint for each."
            ),
            branch=frozenset({"anthropic", "openai"}),
            evidence=('params["api_key"] = access.api_key',),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'params["api_base"] = access.execution_base_url',
                'ModelApiFormat.OPENAI_CHAT_COMPLETIONS: "OPENAI_BASE_URL",',
                'f"{restore_flag}{extra_flags}--model={shlex.quote(model)} "',
                "model = litellm_model_name(",
            ),
            # Aider passes the whole name to LiteLLM, which routes `openai/<alias>`
            # to the endpoint as an OpenAI model named by the alias.
            gateway_channel=_openai_channel(
                extra_env={"OPENAI_API_BASE": "{base_url}"},
            ),
            # Harbor 0.24's aider dropped one segment, so its runs keep `openai/` twice.
            earlier_gateway_channels=(
                _openai_channel(
                    harbor_model_prefix="openai/openai",
                    extra_env={"OPENAI_API_BASE": "{base_url}"},
                ),
            ),
            # aider's own variable; it counts chat history only, so the whole prompt
            # is that plus its system prompt, repo map and files when it summarizes.
            compaction=CompactionSetting(
                env={"AIDER_MAX_CHAT_HISTORY_TOKENS": "{compact_at}"},
            ),
        ),
        _row(
            "cline-cli",
            "harbor.agents.installed.cline.cline",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset(
                {
                    "anthropic",
                    "cline",
                    "gemini",
                    "google",
                    "openai",
                    "openrouter",
                    "xai",
                }
            ),
            (
                "Cline accepts Harbor provider/model and legacy provider:model "
                "routes, preserving model suffixes such as :free."
            ),
            gate_symbol="PROVIDER_API_KEY_ENVS",
            evidence=("provider, model = self._parse_model_name(self.model_name)",),
            separator="/",
            key_symbol="_resolve_api_key",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_evidence=(
                "provider, model = self._parse_model_name(self.model_name)",
                'env["CLINE_BASE_URL"] = base_url',
                '--baseurl "$CLINE_BASE_URL"',
            ),
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            programs=("cline",),
        ),
        _row(
            "codex",
            "harbor.agents.installed.codex",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"openai"}),
            (
                "MODEL_CONNECTION pins the provider, so the model-name prefix "
                "never selects one. Fork f9065e32 strips only that prefix before "
                "--model, so an openrouter/<vendor>/<model> identity survives."
            ),
            evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "model = self._resolved_model_name()",
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SUBSCRIPTION_CLI,
            routing_mechanism=HarnessRoutingMechanism.EXTERNAL_CLI,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            # The base URL is a named provider (harbor-patches#38), so Codex compacts
            # locally; the built-in OpenAI one sends a compaction item gateways reject.
            gateway_evidence=(
                'env["OPENAI_BASE_URL"] = openai_base_url',
                '_GATEWAY_PROVIDER = "harbor_gateway"',
                'config["model_provider"] = _GATEWAY_PROVIDER',
                '"base_url": openai_base_url,',
                "model = self._resolved_model_name()",
            ),
            # Codex's own compaction key, written to config.toml by Harbor; Codex caps
            # it at 90% of the 272,000 it assumes for a model it does not know.
            compaction=CompactionSetting(
                kwargs={"config": {"model_auto_compact_token_limit": "{compact_at}"}},
                most_context=272_000,
            ),
            wire="responses",
        ),
        _row(
            "cortex-code",
            "harbor.agents.installed.cortex_code",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                "model = self._parse_model_name(self.model_name)[1]",
                'cenv.get("SNOWFLAKE_HOST")',
            ),
            gateway_blocker=(
                "cortex-code authenticates to a Snowflake account through "
                "SNOWFLAKE_HOST and keeps only the final model segment; there is no "
                "LLM endpoint seam."
            ),
            programs=("cortex",),
        ),
        _row(
            "cursor-cli",
            "harbor.agents.installed.cursor_cli",
            GateKind.UNDETERMINED,
            frozenset(),
            (
                "A Cursor sign-in is CURSOR_API_KEY or a login file. The slug "
                "after the first slash is --model. There is no gateway base URL."
            ),
            evidence=('if api_key := self._get_env("CURSOR_API_KEY"):',),
            key_symbol="run",
            key_resolution=KeyResolution.HARBOR_ENV,
            routing_class=HarnessRoutingClass.SUBSCRIPTION_CLI,
            routing_mechanism=HarnessRoutingMechanism.EXTERNAL_CLI,
            gateway_evidence=('if api_key := self._get_env("CURSOR_API_KEY"):',),
            gateway_blocker=(
                "cursor-cli requires CURSOR_API_KEY from the scoped agent environment "
                "and exposes no base-URL seam; the gateway cannot replace Cursor's "
                "control plane."
            ),
            programs=("cursor-agent",),
        ),
        _row(
            "gemini-cli",
            "harbor.agents.installed.gemini_cli",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"gemini"}),
            (
                "MODEL_CONNECTION pins the provider, so the model-name prefix "
                "never selects one."
            ),
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="_resolve_auth_env",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_evidence=(
                'base_url_candidate_names=["GOOGLE_GEMINI_BASE_URL"],',
                "model = self._short_model_name()",
            ),
            gateway_blocker=(
                "gemini-cli speaks Gemini generateContent through "
                "GOOGLE_GEMINI_BASE_URL and keeps only the final model segment; the "
                "platform gateway exposes OpenAI and Anthropic surfaces only."
            ),
            programs=("gemini",),
        ),
        _row(
            "antigravity-cli",
            "harbor.agents.installed.antigravity_cli",
            GateKind.UNDETERMINED,
            frozenset(),
            "Agy accepts an OpenAI wire protocol only through its gateway channel.",
            evidence=(
                "def _resolve_api_key",
                'if self._get_env("AGY_LLM_GATEWAY_URL")',
            ),
            key_symbol="_resolve_api_key",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SUBSCRIPTION_CLI,
            routing_mechanism=HarnessRoutingMechanism.EXTERNAL_CLI,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_channel=_openai_channel(
                api_key_env="AGY_LLM_GATEWAY_API_KEY",
                base_url_env="AGY_LLM_GATEWAY_URL",
                extra_env={"AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai"},
            ),
            gateway_evidence=(
                'env["AGY_LLM_GATEWAY_URL"] = base_url',
                'env["AGY_LLM_GATEWAY_API_KEY"] = self._resolve_api_key()',
            ),
            programs=("agy",),
            wire="openai",
            takes_gemini_key=True,
        ),
        _row(
            "antigravity-sdk",
            "harbor.agents.installed.antigravity_sdk",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"gemini"}),
            "Native Google API-key connection declared by Harbor.",
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_evidence=(
                "gemini_api_key = self.model_connection.api_key",
                "model_key = self._parse_model_name(self.model_name)[1]",
            ),
            gateway_blocker=(
                "antigravity-sdk requires GEMINI_API_KEY and keeps only the final "
                "model segment against Google's fixed Gemini endpoint."
            ),
        ),
        _row(
            "rovodev-cli",
            "harbor.agents.installed.rovodev_cli",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                'rovodev_user_api_token = self._get_env("ROVODEV_USER_API_TOKEN")',
            ),
            gateway_blocker=(
                "rovodev-cli authenticates to Atlassian with ROVODEV_USER_API_TOKEN "
                "from the scoped agent environment and ignores the model name; "
                "there is no endpoint seam."
            ),
            programs=("acli",),
        ),
        _row(
            "goose",
            "harbor.agents.installed.goose",
            GateKind.CLASS_PROVIDER_SET,
            frozenset(
                {"anthropic", "databricks", "google", "openai", "openrouter", "tetrate"}
            ),
            "run() raises for any provider outside the module's provider set.",
            gate_symbol="_GOOSE_PROVIDERS",
            evidence=('raise ValueError(f"Unsupported provider: {provider}")',),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                '"GOOSE_MODEL": model',
                '"GOOSE_PROVIDER": provider',
                "MODEL_CONNECTION = ModelConnectionSpec(",
            ),
            # goose's own compaction variable: a share of the 128,000 it assumes for a
            # model it does not know; a share of 1 or more turns its compaction off.
            compaction=CompactionSetting(
                env={"GOOSE_AUTO_COMPACT_THRESHOLD": "{compact_share}"},
                assumed_window=128_000,
                most_context=142_222,
            ),
        ),
        _row(
            "grok-build",
            "harbor.agents.installed.grok_build",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"anthropic", "openai", "openrouter"}),
            (
                "A non-xAI prefix with a known endpoint gets a generated model "
                "entry carrying its base_url, key variable and API backend; a "
                "native xAI slug is not measured here."
            ),
            branch=frozenset({"anthropic", "openai", "openrouter"}),
            evidence=(
                "if not access.candidate_base_url and provider not in PROVIDERS:",
                '"base_url": access.candidate_base_url,',
            ),
            key_symbol="_run_signed_in",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                '"base_url": access.candidate_base_url,',
                '"env_key": self._connection_key_name(),',
                '"api_backend": self._connection_backend(),',
            ),
            # Grok's OpenAI default is the Responses API; the gateway serves chat
            # completions.
            gateway_channel=_openai_channel(
                agent_kwargs={"model_api_format": "openai_chat_completions"}
            ),
            # Harbor 0.24 completed this partial `grok_config` entry itself.
            earlier_gateway_channels=(
                _openai_channel(
                    agent_kwargs={
                        "grok_config": {
                            "model": {
                                "{gateway_model}": {
                                    "base_url": "{base_url}",
                                    "api_backend": "chat_completions",
                                    "env_key": "OPENAI_API_KEY",
                                }
                            }
                        }
                    }
                ),
            ),
            # Its own compaction variable: a whole percent of the 200,000 it assumes,
            # so the trigger is up to 2,000 tokens before 90%.
            compaction=CompactionSetting(
                env={"GROK_AUTO_COMPACT_THRESHOLD_PERCENT": "{compact_percent}"},
                assumed_window=200_000,
                most_context=222_222,
            ),
            # A task may still name grok-build by the older `cursor-agent`.
            programs=("grok", "cursor-agent"),
        ),
        _row(
            "hermes",
            "harbor.agents.installed.hermes",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset(
                {
                    "anthropic",
                    "kimi",
                    "minimax",
                    "minimax-cn",
                    "openai",
                    "openrouter",
                    "zai",
                }
            ),
            (
                "Native providers use their own key; every other prefix routes "
                "through OpenRouter and run() raises without "
                "OPENROUTER_API_KEY."
            ),
            gate_symbol="_NATIVE_PROVIDERS",
            branch=frozenset({"openrouter"}),
            evidence=(
                'key_names = native[1] if native else ["OPENROUTER_API_KEY"]',
                'provider in _NATIVE_PROVIDERS or provider == "openrouter"',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_evidence=(
                'and access.base_url_source_name == "OPENAI_BASE_URL"',
                'hermes_provider_flag = "harbor-endpoint"',
            ),
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            # Its own token cap in config.yaml; the ratio beside it is raised so the
            # cap decides, up to the 256,000 it assumes when no probe answers.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {
                        "compression": {
                            "threshold_tokens": "{compact_at}",
                            "threshold": 0.95,
                        }
                    }
                },
                most_context=270_223,
            ),
        ),
        _row(
            "junie",
            "harbor.agents.installed.junie",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset({"anthropic", "google", "openai", "openrouter", "xai"}),
            (
                "Junie maps canonical BYO provider prefixes to dedicated key "
                "variables; aliases are accepted by Harbor but GE emits only "
                "canonical provider identities."
            ),
            gate_symbol="_PROVIDER_KEY_ENV",
            evidence=("native_provider = _PROVIDER_ALIASES.get(provider.lower())",),
            key_symbol="_build_auth_env",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_evidence=(
                'env["JUNIE_LLM_PROVIDER"] = provider',
                '"openrouter": ("JUNIE_OPENROUTER_API_KEY", ("OPENROUTER_API_KEY",)),',
            ),
            gateway_blocker=(
                "junie selects a provider by name and reads that provider's key; "
                "it exposes no base-URL seam, so the gateway cannot replace the "
                "provider endpoint."
            ),
        ),
        _row(
            "kimi-code",
            "harbor.agents.installed.kimi_code",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openrouter"}),
            (
                "The CLI reads KIMI_MODEL_BASE_URL and KIMI_MODEL_API_KEY from the "
                "container environment and receives the model name verbatim."
            ),
            branch=frozenset({"openrouter"}),
            evidence=(
                "--agent-env=KIMI_MODEL_BASE_URL",
                "--agent-env=KIMI_MODEL_API_KEY",
                'env["KIMI_MODEL_NAME"] = self.model_name if supplied else model',
            ),
            key_resolution=KeyResolution.SCOPED_ENV,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "--agent-env=KIMI_MODEL_BASE_URL",
                'env["KIMI_MODEL_NAME"] = self.model_name if supplied else model',
            ),
            gateway_channel=_openrouter_named_channel(
                api_key_env="KIMI_MODEL_API_KEY",
                base_url_env="KIMI_MODEL_BASE_URL",
                # Bound generation separately from the context window. Current
                # Kimi Code otherwise reserves the entire window for output.
                extra_env={"KIMI_MODEL_MAX_OUTPUT_SIZE": "16384"},
            ),
            # The same two keys in its config.toml, against the 262,144 it assumes
            # when no window is stated.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {
                        "loop_control": {
                            "compaction_trigger_ratio": 0.99,
                            "reserved_context_size": "{compact_free}",
                        }
                    }
                },
                assumed_window=262_144,
                most_context=288_358,
            ),
            programs=("kimi",),
        ),
        _row(
            "kimi-cli",
            "harbor.agents.installed.kimi_cli",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset(
                {
                    "anthropic",
                    "gemini",
                    "google",
                    "kimi",
                    "moonshot",
                    "openai",
                    "openrouter",
                }
            ),
            (
                "run() splits the model-name prefix and _build_config_json() "
                "raises for any provider absent from _PROVIDER_CONFIG; the "
                "openrouter entry carries its own base_url and "
                "OPENROUTER_API_KEY."
            ),
            gate_symbol="_PROVIDER_CONFIG",
            evidence=(
                "config_json = self._build_config_json(provider, model)",
                "f\"Unsupported provider '{provider}' for kimi-cli. \"",
            ),
            key_symbol="_resolve_api_key",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_evidence=(
                "self._extra_env[name]",
                "base_url = self.model_connection.candidate_base_url or "
                'pcfg["base_url"]',
                '"type": "openai_legacy"',
            ),
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            # Its own two loop-control keys: with the ratio at its maximum, the
            # reserve below the 131,072 Harbor states for the model decides.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {
                        "loop_control": {
                            "compaction_trigger_ratio": 0.99,
                            "reserved_context_size": "{compact_free}",
                        }
                    }
                },
                assumed_window=131_072,
                most_context=144_179,
            ),
            programs=("kimi",),
        ),
        _row(
            "langgraph",
            "harbor.agents.installed.langgraph",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                'raise ValueError(f"LangGraph config file not found: {config_path}")',
                "_FORWARDED_ENV_VARS = (",
            ),
            gateway_blocker=(
                "langgraph runs the agent's own LangGraph project (its "
                "project_path), which a trial launch does not supply; there is no "
                "generic gateway route."
            ),
        ),
        _row(
            "deerflow",
            "harbor.agents.installed.deerflow",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset(
                {"anthropic", "deepseek", "gemini", "google", "openai", "openrouter"}
            ),
            (
                "An explicit openrouter branch plus the native langchain "
                "integrations in _DIRECT_PROVIDERS; other prefixes fall back to "
                "an OpenAI-compatible client and are not measured here."
            ),
            gate_symbol="_DIRECT_PROVIDERS",
            branch=frozenset({"openrouter"}),
            evidence=('access.provider == "openrouter"',),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'access.provider == "openrouter"',
                '"openrouter_base_url",',
            ),
            # DeerFlow strips the openrouter/ segment before calling its
            # OpenAI-compatible client, so the gateway model carries it twice.
            gateway_channel=_openrouter_named_channel(
                harbor_model_prefix="openrouter",
                agent_kwargs={"openrouter_base_url": "{base_url}"},
            ),
            # Its own summarization trigger as a token count; no window is involved.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {
                        "summarization": {
                            "enabled": True,
                            "trigger": [{"type": "tokens", "value": "{compact_at}"}],
                        }
                    }
                },
            ),
        ),
        _row(
            "mini-swe-agent",
            "harbor.agents.installed.mini_swe_agent",
            GateKind.EXPLICIT_OPENAI_HANDOFF,
            frozenset({"openai"}),
            "The resolved connection supplies the model, key, and OpenAI base URL.",
            evidence=(
                'base_url_candidate_names=["OPENAI_BASE_URL", "OPENAI_API_BASE"],',
                'f"mini-swe-agent --yolo --model={shlex.quote(model_name)}',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'base_url_candidate_names=["OPENAI_BASE_URL", "OPENAI_API_BASE"],',
                'f"mini-swe-agent --yolo --model={shlex.quote(model_name)}',
            ),
        ),
        _row(
            "nemo-agent",
            "harbor.agents.installed.nemo_agent",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            (
                "llm_type=litellm hands LITELLM_API_KEY, LITELLM_BASE_URL, and the "
                "whole model name to the toolkit."
            ),
            branch=frozenset({"openai"}),
            evidence=(
                'api_key_env="LITELLM_API_KEY",',
                'base_url_env="LITELLM_BASE_URL",',
                'explicit = native_options.get("llm_type")',
            ),
            key_symbol="_resolve_env_value",
            key_resolution=KeyResolution.HARBOR_ENV,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'api_key_env="LITELLM_API_KEY",',
                'base_url_env="LITELLM_BASE_URL",',
            ),
            gateway_channel=_openai_channel(
                api_key_env="LITELLM_API_KEY",
                base_url_env="LITELLM_BASE_URL",
                # NAT's LiteLLM reads `openai/<alias>` as the alias on an OpenAI
                # endpoint, which is the gateway's exact model name.
                agent_kwargs={"llm_type": "litellm"},
            ),
            # Harbor 0.24 removed one prefix, so its runs keep `openai/` twice.
            earlier_gateway_channels=(
                _openai_channel(
                    api_key_env="LITELLM_API_KEY",
                    base_url_env="LITELLM_BASE_URL",
                    harbor_model_prefix="openai/openai",
                    agent_kwargs={"llm_type": "litellm"},
                ),
            ),
            programs=("nat",),
        ),
        _row(
            "swe-agent",
            "harbor.agents.installed.swe_agent",
            GateKind.EXPLICIT_OPENAI_HANDOFF,
            frozenset({"openai"}),
            "The resolved connection supplies an OpenAI model, key, and API base.",
            evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                'cmd_parts.append(shlex.quote(f"--agent.model.api_base={base_url}"))',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'cmd_parts.append(shlex.quote(f"--agent.model.api_base={base_url}"))',
            ),
            # The platform gateway meters these models. SWE-agent's bundled
            # price catalog does not know provider-qualified gateway aliases.
            gateway_channel=_openai_channel(
                agent_kwargs={"per_instance_cost_limit": "0", "total_cost_limit": "0"}
            ),
        ),
        _row(
            "opencode",
            "harbor.agents.installed.opencode",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"anthropic", "google", "openai"}),
            "The generated provider config carries the resolved base URL for each.",
            branch=frozenset({"anthropic", "google", "openai"}),
            evidence=(
                'provider = {"bedrock": "amazon-bedrock", "gemini": "google"}.get(',
                'generated.setdefault("options", {})["baseURL"] = '
                "connection.execution_base_url",
                'f"opencode --model={shlex.quote(self._opencode_model)} run '
                '--format=json "',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'generated.setdefault("options", {})["baseURL"] = '
                "connection.execution_base_url",
                '"npm": "@ai-sdk/openai-compatible",',
                '_CHAT_PROVIDER = "openai-chat"',
            ),
        ),
        _row(
            "mimo",
            "harbor.agents.installed.mimo",
            GateKind.EXPLICIT_OPENAI_HANDOFF,
            frozenset({"openai"}),
            "The generated OpenAI SDK supports Responses and a custom base URL.",
            evidence=(
                "providers = build_opencode_provider_config(",
                "base_url=self._execution_base_url,",
                'f"mimo --model={shlex.quote(self._execution_model_name())} run '
                '--format=json "',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "providers = build_opencode_provider_config(",
                "base_url=self._execution_base_url,",
            ),
            # Its `openai` provider id is bound to the Responses API.
            wire="responses",
            # Its own compaction variable: a share of the 1,000,000 it assumes for
            # a model it does not know.
            compaction=CompactionSetting(
                env={"MIMOCODE_COMPACTION_TRIGGER_RATIO": "{compact_share}"},
                assumed_window=1_000_000,
                most_context=1_111_111,
            ),
        ),
        _row(
            "mcode",
            "harbor.agents.installed.mcode",
            GateKind.EXPLICIT_OPENAI_HANDOFF,
            frozenset({"openai"}),
            (
                "The custom-provider command receives the resolved OpenAI base URL, "
                "model, and key environment."
            ),
            evidence=(
                'f" --base-url {shlex.quote(access.candidate_base_url)}"',
                'f" --model {shlex.quote(model_id)}"',
                'f" --api-key-env {shlex.quote(api_key_env)} < /dev/null"',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'f" --base-url {shlex.quote(access.candidate_base_url)}"',
                'f" --model {shlex.quote(model_id)}"',
            ),
        ),
        _row(
            "openclaw",
            "harbor.agents.installed.openclaw",
            GateKind.CLASS_PROVIDER_SET,
            frozenset({"anthropic", "google", "nvidia", "openai", "openrouter"}),
            ("_validate_provider() raises for anything outside the class set."),
            gate_symbol="_SUPPORTED_PROVIDERS",
            evidence=("if provider not in cls._SUPPORTED_PROVIDERS:",),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'prov["baseUrl"] = access.execution_base_url',
                'f"--model {shlex.quote(model_id if opaque_model else '
                "f'{provider}/{model_id}')} \"",
                'reasoning_effort: Annotated[str | None, Cli("--thinking")] = Field(',
            ),
            # OpenClaw defaults --thinking high, which it refuses for a model
            # it does not know; the gateway route runs with thinking off.
            gateway_channel=_openai_channel(agent_kwargs={"thinking": "off"}),
        ),
        _row(
            "openhands",
            "harbor.agents.installed.openhands",
            GateKind.EXPLICIT_OPENAI_HANDOFF,
            frozenset({"openai"}),
            "OpenHands receives the resolved LiteLLM model, key, and base URL.",
            evidence=(
                'env["LLM_API_KEY"] = connection.api_key',
                'env["LLM_BASE_URL"] = base_url',
                'env["LLM_MODEL"] = self.model_name',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'env["LLM_BASE_URL"] = base_url',
                'env["LLM_MODEL"] = self.model_name',
            ),
        ),
        _row(
            "openhands-sdk",
            "harbor.agents.installed.openhands_sdk",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            (
                "The SDK receives LLM_API_KEY, LLM_BASE_URL, and the LiteLLM model "
                "name verbatim."
            ),
            branch=frozenset({"openai"}),
            evidence=(
                'env["LLM_API_KEY"] = llm_api_key',
                'env["LLM_BASE_URL"] = llm_base_url',
                'env["LLM_MODEL"] = self.model_name',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'env["LLM_BASE_URL"] = llm_base_url',
                'env["LLM_MODEL"] = self.model_name',
            ),
            gateway_channel=_openai_channel(
                api_key_env="LLM_API_KEY", base_url_env="LLM_BASE_URL"
            ),
            # The SDK's summarizing condenser, built by Harbor's runner with this cap.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {"condenser": {"max_tokens": "{compact_at}"}}
                },
            ),
        ),
        _row(
            "pi",
            "harbor.agents.installed.pi",
            GateKind.EXPLICIT_OPENAI_HANDOFF,
            frozenset({"openai"}),
            (
                "A configured base URL becomes a Pi custom provider whose API is "
                "the model_api kwarg; the resolved key and model id pass verbatim."
            ),
            evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "endpoint = access.execution_base_url",
                'model_args = f"{provider_arg}--model {shlex.quote(model_id)} "',
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "endpoint = access.execution_base_url",
                '"Pi custom endpoints require the model_api agent argument"',
                "provider = _CUSTOM_PROVIDER",
            ),
            gateway_channel=_openai_channel(
                agent_kwargs={"model_api": "openai-completions"}
            ),
            # Its own reserve in settings.json: the free tokens left of the 128,000 it
            # assumes for a custom endpoint's model.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {
                        "compaction": {"reserveTokens": "{compact_free}"}
                    }
                },
                assumed_window=128_000,
                most_context=142_222,
            ),
        ),
        _row(
            "qwen-coder",
            "harbor.agents.installed.qwen_code",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"openai"}),
            (
                "MODEL_CONNECTION pins the provider, so the model-name prefix "
                "never selects one."
            ),
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                '--openai-api-key "$OPENAI_API_KEY"',
                '--openai-base-url "${OPENAI_BASE_URL:-https://api.openai.com/v1}"',
            ),
            # Its own threshold in settings.json: a share of the 200,000 it assumes,
            # capped 33,000 below that window.
            compaction=CompactionSetting(
                kwargs={
                    "agent_settings": {
                        "context": {"autoCompactThreshold": "{compact_share}"}
                    }
                },
                assumed_window=200_000,
                most_context=185_555,
            ),
            programs=("qwen",),
        ),
        _row(
            "devin",
            "harbor.agents.installed.devin",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                "return self._parse_model_name(self.model_name)[1]",
                'api_server_url = self._get_env("DEVIN_API_SERVER_URL")',
            ),
            gateway_blocker=(
                "devin is a hosted agent authenticated with DEVIN_API_KEY; "
                "DEVIN_API_SERVER_URL is its control plane and the model keeps only "
                "its final segment."
            ),
        ),
        _row(
            "trae-agent",
            "harbor.agents.installed.trae_agent",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset(
                {
                    "anthropic",
                    "azure",
                    "doubao",
                    "gemini",
                    "google",
                    "ollama",
                    "openai",
                    "openrouter",
                }
            ),
            "run() raises for any provider absent from _PROVIDER_MAP.",
            gate_symbol="_PROVIDER_MAP",
            evidence=(
                "and access.provider != provider_aliases().get(trae_provider, "
                "trae_provider)",
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                '**({"base_url": base_url} if base_url else {})',
                "access.execution_base_url,",
            ),
            programs=("trae-cli",),
            wire="responses",
        ),
        _row(
            "computer-1",
            "harbor.agents.computer_1.computer_1",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            "Scoped model connection reaches the host-side model client.",
            branch=frozenset({"openai"}),
            evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "llm_kwargs, api_base = litellm_client_kwargs(",
                "self.model_connection,",
                "explicit_env=self._extra_env,",
                "api_base=self.options.api_base,",
            ),
            key_symbol="Computer1.__init__",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "llm_kwargs, api_base = litellm_client_kwargs(",
                "self.model_connection,",
                "explicit_env=self._extra_env,",
                "api_base=self.options.api_base,",
            ),
        ),
        _row(
            "eve",
            "harbor.agents.installed.eve",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=('env["HARBOR_MODEL"] = self.model_name',),
            gateway_blocker=(
                "eve hands HARBOR_MODEL to a task-supplied Eve project, which "
                "chooses its own provider and endpoint."
            ),
        ),
        _row(
            "fabric",
            "harbor.agents.installed.fabric",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=("install Harbor with its fabric extra",),
            gateway_blocker=(
                "New in 0.25. fabric runs a task-supplied NeMo Fabric harness whose "
                "own config names the model endpoint, and needs Harbor's fabric "
                "extra, which this platform does not install."
            ),
        ),
        _row(
            "opencode-v2",
            "harbor.agents.installed.opencode_v2",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"anthropic", "google", "openai"}),
            "OpenCode's connection resolver feeds the V2 provider configuration.",
            branch=frozenset({"anthropic", "google", "openai"}),
            evidence=(
                "class OpenCodeV2(OpenCode):",
                "return super().resolve_model_connection_config(",
                "providers = build_opencode_provider_config(",
                'provider["settings"] = provider.pop("options")',
                "**self.model_connection.env,",
            ),
            key_symbol="_runtime_env",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "base_url=self._execution_base_url,",
                '"@ai-sdk/openai-compatible": '
                '"@opencode/ai/providers/openai-compatible",',
                'config["providers"] = converted',
            ),
            # Its `openai` provider id is bound to the Responses API.
            wire="responses",
        ),
        _row(
            "kiro-cli",
            "harbor.agents.installed.kiro_cli",
            GateKind.UNDETERMINED,
            frozenset(),
            "Kiro uses its own service and resolves only KIRO_API_KEY.",
            evidence=(
                'api_key_candidate_names=["KIRO_API_KEY"]',
                "api_key = self.model_connection.api_key",
                'env = {"KIRO_API_KEY": self._require_api_key()}',
            ),
            key_symbol="_require_api_key",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            gateway_evidence=('base_url_destination_names={"default": None},',),
            gateway_blocker=(
                "Kiro CLI sends every model through Kiro's own service with "
                "KIRO_API_KEY, and its connection sets no base URL."
            ),
        ),
        _row(
            "copilot-sdk",
            "harbor.agents.installed.copilot_sdk",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                '("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")',
                'env["COPILOT_GITHUB_TOKEN"] = token',
            ),
            gateway_blocker=(
                "New in 0.29. copilot-sdk signs in with a GitHub token; Harbor's "
                "adapter resolves no model endpoint or provider key for it."
            ),
        ),
        _row(
            "deepseek-harness",
            "harbor.agents.installed.deepseek_harness",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                'api_key_destination_names={"default": "DSH_HARBOR_API_KEY"},',
            ),
            gateway_blocker=(
                "New in 0.29. deepseek-harness takes an endpoint and a key, but no "
                "gateway trial has proven its route yet."
            ),
        ),
        _row(
            "zcode",
            "harbor.agents.installed.zcode",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=(
                '"apiKey": connection.api_key,',
                '"baseUrl": endpoint,',
            ),
            gateway_blocker=(
                "New in 0.29. zcode takes an endpoint and a key, but no gateway trial "
                "has proven its route yet."
            ),
        ),
        _row(
            "code-puppy",
            "harbor.agents.installed.code_puppy",
            GateKind.PROVIDER_MAPPING_KEYS,
            frozenset({"anthropic", "openai", "openai-responses", "gemini"}),
            (
                "New in 0.24. Providers in _NATIVE_PROVIDERS use Code Puppy's own "
                "model types; any other provider needs a custom endpoint base URL, "
                "so only the mapped providers are offered."
            ),
            gate_symbol="_NATIVE_PROVIDERS",
            evidence=("_NATIVE_PROVIDERS: dict[str, tuple[str, str]] = {",),
            key_symbol="_build_model_definition",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_evidence=("endpoint = connection.execution_base_url",),
            gateway_blocker=(
                "code-puppy reaches a custom endpoint through its own base_url "
                "option; no retained smoke run proves the platform gateway yet."
            ),
        ),
        _row(
            "fx-dev",
            "harbor.agents.installed.fx",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"vercel_ai_gateway"}),
            (
                "New in 0.24: fx from the dev channel. FxDev subclasses Fx and "
                "inherits its MODEL_CONNECTION, so the row reads fx's source."
            ),
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_evidence=('default_provider="vercel_ai_gateway",',),
            gateway_blocker=(
                "fx-dev pins provider vercel_ai_gateway, whose pinned Harbor "
                "access declares no base-URL variable."
            ),
        ),
        _row(
            "muse-code",
            "harbor.agents.installed.muse_code",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"meta"}),
            (
                "New in 0.24. MODEL_CONNECTION pins provider meta, so the "
                "model-name prefix never selects one."
            ),
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_evidence=('base_url_candidate_names=["MUSE_CODE_BASE_URL"],',),
            gateway_blocker=(
                "muse-code speaks Meta's API through MUSE_CODE_BASE_URL; no "
                "retained smoke run proves the platform gateway yet."
            ),
            programs=("muse",),
        ),
        _row(
            "strands",
            "harbor.agents.installed.strands",
            GateKind.UNDETERMINED,
            frozenset(),
            _UNDETERMINED_NOTE,
            gateway_evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            gateway_blocker=(
                "strands runs a task-supplied Strands factory, which chooses its "
                "own model provider and endpoint."
            ),
        ),
        _row(
            "fx",
            "harbor.agents.installed.fx",
            GateKind.CONNECTION_DEFAULT_PROVIDER,
            frozenset({"vercel_ai_gateway"}),
            (
                "New in the fork's upstream base. MODEL_CONNECTION pins the "
                "provider, so the model-name prefix never selects one; "
                "`vercel_ai_gateway` is not a provider this platform holds "
                "credentials for, so the row records the gate without offering "
                "anything through it."
            ),
            evidence=("MODEL_CONNECTION = ModelConnectionSpec(",),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_evidence=('default_provider="vercel_ai_gateway",',),
            gateway_blocker=(
                "fx pins provider vercel_ai_gateway, whose pinned Harbor access "
                "declares no base-URL variable."
            ),
        ),
        _row(
            "dspy-rlm",
            "harbor.agents.dspy_rlm",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            "Scoped model connection reaches the host-side model client.",
            branch=frozenset({"openai"}),
            evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "kwargs, api_base = litellm_client_kwargs(",
                "self._resolve_model_connection(model_name),",
                "explicit_env=self._extra_env,",
                "return dspy.LM(",
            ),
            key_symbol="DspyRlmAgent._build_lm",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.SHARED_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.RESOLVED_MODEL_CONNECTION,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                "MODEL_CONNECTION = ModelConnectionSpec(",
                "kwargs, api_base = litellm_client_kwargs(",
                "self._resolve_model_connection(model_name),",
                "explicit_env=self._extra_env,",
                "return dspy.LM(",
            ),
        ),
        _row(
            "vibe",
            "harbor.agents.installed.vibe",
            GateKind.EXPLICIT_ENDPOINT_HANDOFF,
            frozenset({"openai"}),
            (
                "The generic backend speaks OpenAI through OPENAI_BASE_URL and "
                "strips only Harbor's leading provider segment."
            ),
            branch=frozenset({"openai"}),
            evidence=(
                'provider["api_style"] = "openai"',
                '"OPENAI_BASE_URL"',
                "return self._parse_model_name(self.model_name)[1]",
            ),
            key_symbol="run",
            key_resolution=KeyResolution.MODEL_CONNECTION,
            routing_class=HarnessRoutingClass.ADAPTER_ROUTING,
            routing_mechanism=HarnessRoutingMechanism.AGENT_ENV,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            gateway_evidence=(
                'provider["api_style"] = "openai"',
                '"OPENAI_BASE_URL"',
                "return self._parse_model_name(self.model_name)[1]",
            ),
            gateway_channel=_openai_channel(extra_env={"VIBE_BACKEND": "generic"}),
            # Vibe's own compaction variable, a token count; its 200,000 is only
            # the default when unset.
            compaction=CompactionSetting(
                env={"VIBE_AUTO_COMPACT_THRESHOLD": "{compact_at}"},
            ),
        ),
    )
}
PINNED_HARNESS_PROVIDER_SUPPORT.update(
    (binding.name, _custom_provider_support(binding))
    for binding in CUSTOM_AGENT_BINDINGS
)
