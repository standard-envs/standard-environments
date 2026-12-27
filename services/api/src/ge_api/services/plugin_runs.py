"""In-app plugin runs: who may launch each plugin and whose pick it runs on, and the
launch that queues an analysis for the worker in a pinned CLI's container, no Harbor."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.comparison_limits import (
    COMPARISON_FILES,
    MAX_COMPARISON_INPUT_BYTES,
    encode_comparison_snapshot,
)
from ge_api.db.base import current_deployment
from ge_api.db.tables import (
    Analysis,
    AnalysisEvent,
    AnalysisJob,
    AnalysisRolePick,
    AnalysisSource,
    AnalysisTrial,
    CompletedRound,
    JobSeatCredential,
    PluginRoleSettings,
    PluginRunGatewayRoute,
    PluginSettings,
    SkillOverlay,
    UserCredential,
    UserPluginCredential,
    UserPluginPick,
)
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.access_looks import mark_access_looks
from ge_api.services.analyses import (
    AnalysisRefused,
    AnalysisTargetMissing,
    AnalysisTargetSpec,
    analysis_facts,
    find_analysis_file,
    may_cancel,
    place_round,
    read_analysis_file,
    read_recommendations,
    recommendation_followup_error,
    require_comparison_metrics,
    resolve_target,
)
from ge_api.services.api_proxy import (
    ProxyUse,
    gateway_provider,
    proxy_address,
    proxy_key,
    proxy_provider,
    upstream_name,
)
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialPreflight,
    CredentialUnusable,
    credential_health,
    lock_credential_admission_scope,
    preflight_lead,
    read_credential,
    read_current_secret,
    refresh_subscription_credential_if_due,
    unusable_reason,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.jobs import (
    JobSubmissionRefused,
    ModelAdmission,
    OwnKeyPrice,
    admit_own_key_price,
    own_key_request_cost,
    validate_models_for_selected_credential,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.task_tree import TaskFileNotFound
from ge_api.settings import ApiSettings
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.model_providers import (
    ModelProvider,
    own_key_judge_model,
    own_key_judge_row,
    own_key_model,
    provider_for_harness,
)
from ge_cli_core.models.model_shapes import login_deployment_alias
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    team_cli_route,
    team_owner_route,
)
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialRole,
    agent_secret,
    provider_display_name,
)
from ge_core.models.service_providers import service_credential_kinds
from ge_core.pinned_clis import pinned_cli, plugin_harnesses_for
from ge_core.plugin_exec import gateway_channel, gateway_env, gateway_file_texts
from ge_core.ports.gateway_route import (
    GATEWAY_PROTOCOL_DEFINITIONS,
    GatewayChannel,
    GatewayProtocol,
    GatewayRouteLifecycle,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import SpendRefused
from ge_core.ports.model_gateway import ModelCatalog
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import (
    DEFAULT_ROLE,
    JUDGE_ROLE,
    Plugin,
    PluginManifestError,
    load_plugins,
    plugin,
    plugins_root,
    published_skill_files,
    role_route_id,
    seat_role,
)

#: The CLIs that can run a plugin: pinned rows that carry run instructions.


def plugin_clis(
    *, conversational: bool, skill_files: tuple[str, ...], external: bool = False
) -> tuple[str, ...]:
    """Match settings choices and admission to the plugin's runtime requirements."""
    from ge_core.conversation import conversation_clis

    if conversational:
        return conversation_clis()
    return plugin_harnesses_for(skill_files, external=external)


#: A plugin run uses its picker's own sign-in or API key; no platform or OpenRouter
#: route. An API key the gateway can call reaches its provider through the gateway.
PLUGIN_CREDENTIAL_KINDS = (CredentialKind.OAUTH_SUBSCRIPTION, *GATEWAY_KINDS)


class PluginRunRefused(RuntimeError):
    """The launch cannot run; `code` is what a launch control shows."""

    def __init__(self, message: str, *, code: str, detail: str | None = None) -> None:
        """A refusal saying *message*, with the *code* the control maps to a repair and
        the *detail* only an admin's notice names (which credential and why)."""
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class LaunchOptions:
    """What a launch control may offer the caller for one plugin."""

    plugin: str
    version: str
    targets: tuple[str, ...]
    refusal: str | None


def load(name: str) -> Plugin:
    """The shipped plugin called *name*."""
    root = plugins_root()
    if root is None:
        raise PluginRunRefused(
            "this deployment ships no plugins", code="unknown_plugin"
        )
    try:
        return plugin(name, root)
    except PluginManifestError as exc:
        raise PluginRunRefused(str(exc), code="unknown_plugin") from exc


def plugin_launch(found: Plugin, row: PluginSettings | None) -> PluginLaunch:
    """Who may launch *found*: its saved switch, or the default of one never saved."""
    if row is not None:
        return PluginLaunch(row.launch)
    if found.manifest.conversational or found.manifest.external:
        return PluginLaunch.ADMINS
    return PluginLaunch.EVERYONE


def launch_levels(found: Plugin) -> tuple[PluginLaunch, ...]:
    """The switch values *found*'s card offers: one that hands an admin's pick to a
    runner as that admin is never open to everyone."""
    if found.manifest.external and not found.manifest.own_picks:
        return (PluginLaunch.ADMINS, PluginLaunch.OFF)
    return tuple(PluginLaunch)


def switch_refusal(launch: PluginLaunch, principal: Principal) -> str | None:
    """Why the *launch* switch alone refuses *principal*, whatever is picked; None when
    it lets them in. A chat already running answers to this and its frozen pick."""
    if launch == PluginLaunch.OFF:
        return "off"
    if launch == PluginLaunch.ADMINS and not principal.is_admin:
        return "admins_only"
    return None


def _refusal(
    launch: PluginLaunch,
    picks: Mapping[str, PluginPick],
    principal: Principal,
) -> str | None:
    """Why *principal* may not launch under the *launch* switch and the plugin's role
    *picks*; None when they may."""
    switched = switch_refusal(launch, principal)
    if switched is not None:
        return switched
    if not all(
        pick.agent and pick.model and pick.credential_id for pick in picks.values()
    ):
        return "not_picked" if launch == PluginLaunch.EVERYONE else "not_set_up"
    return None


def _round_forbidden(kind: AnalysisTarget, principal: Principal) -> bool:
    """A round's report lands on its leaderboard: only contributors may launch one."""
    return kind == AnalysisTarget.ROUND and not (
        principal.is_admin or principal.role is Role.CONTRIBUTOR
    )


logger = logging.getLogger(__name__)

#: What a launcher hears about an unusable analysis credential they do not own.
_UNUSABLE = "the analysis credential is not usable; an admin must replace it"
#: What a launcher hears about their own unusable credential.
_OWN_UNUSABLE = (
    "your credential for this plugin is not usable; replace it in Settings, Plugins"
)

#: Why an API-key run is refused where the deployment cannot route it.
_NO_GATEWAY = (
    "an API key reaches a plugin's CLI only through the gateway, and this "
    "deployment has none set up or user-funded routing is off"
)

#: The code of a launch the prepaid gate refused; it answers 402 (ADR-0046).
BALANCE_EXHAUSTED = "balance_exhausted"

_REFUSALS = {
    "off": "an admin has switched this plugin off",
    "admins_only": "an admin has limited this plugin to admins",
    "not_set_up": "an admin has not chosen this plugin's CLI, model and credential",
    "not_picked": "choose your own CLI, model and credential in Settings, Plugins",
    "external": "this plugin runs outside the app; nothing launches it here",
}


def launch_refusal(
    launch: PluginLaunch, picks: Mapping[str, PluginPick], principal: Principal
) -> str | None:
    """Why *principal* may not launch under the *launch* switch and *picks*, in the
    words every plugin uses; None when they may."""
    code = _refusal(launch, picks, principal)
    return _REFUSALS[code] if code is not None else None


#: An own pick naming a CLI but no credential is the platform key's route, which runs
#: no plugin (`_refusal` wants a credential), so the save refuses it.
NO_OWN_CREDENTIAL = (
    "choose a sign-in or API key of your own; plugins never run on the owner's keys"
)


async def pick_credential_refusal(
    session: AsyncSession, launch: PluginLaunch, credential: UserCredential | None
) -> str | None:
    """Why a launch on a saved pick's *credential* is refused, in a plugin launch's
    words: it is gone, or its owner is no longer an active account."""
    own = launch == PluginLaunch.EVERYONE
    if credential is None:
        return _REFUSALS["not_picked" if own else "not_set_up"]
    if not await parties_active(session, credential.user_id):
        return _OWN_UNUSABLE if own else _UNUSABLE
    return None


def refuse_keyless_own_picks(picks: Iterable[PluginPick]) -> None:
    """Refuse saving an own pick that names a CLI with no credential of its own."""
    if any(pick.agent is not None and pick.credential_id is None for pick in picks):
        raise PluginRunRefused(NO_OWN_CREDENTIAL, code="own_credential_required")


def own_pick_refused(launch: PluginLaunch) -> PluginRunRefused | None:
    """Why no one may save a pick of their own under *launch*: only Everyone takes
    one."""
    if launch == PluginLaunch.EVERYONE:
        return None
    code = "off" if launch == PluginLaunch.OFF else "admins_only"
    return PluginRunRefused(_REFUSALS[code], code=code)


def _effort(options: Mapping[str, Any] | None) -> str | None:
    """The CLI effort a saved pick's options name, if any."""
    effort = (options or {}).get("reasoning_effort")
    return str(effort) if effort else None


async def parties_active(session: AsyncSession, *user_ids: str | None) -> bool:
    """Whether every account a run acts for still resolves as a principal does: present,
    active and not tombstoned."""
    for user_id in user_ids:
        if user_id is None:
            return False
        if await DatabasePrincipalRepository.read_principal(session, user_id) is None:
            return False
    return True


def _picked_for(
    picks: Mapping[str, PluginPick],
    credential: UserCredential | None,
    reason: str,
) -> str:
    """*reason* with the roles whose pick holds *credential*, for an admin's notice;
    it names the credential by label and never reads its material."""
    roles = [
        role
        for role, pick in picks.items()
        if credential is not None and pick.credential_id == credential.credential_id
    ]
    return f"{reason} (picked for {', '.join(roles)})" if roles else reason


async def _override_credential_refusal(
    session: AsyncSession, overlay_id: UUID | None, credential_id: UUID
) -> str | None:
    """Private replacement instructions require the credential owner's own overlay."""
    if overlay_id is None:
        return None
    overlay = await session.get(SkillOverlay, overlay_id)
    credential = await session.get(UserCredential, credential_id)
    if overlay is None or credential is None or overlay.owner_id != credential.user_id:
        return "private plugin overrides must belong to the credential owner"
    return None


async def queued_run_refusal(
    session: AsyncSession, analysis: Analysis, name: str
) -> str | None:
    """Why a queued run of plugin *name* may no longer start, by the launch's own rules
    read again now; None when it may. Settings stop a run but never change its pick."""
    launcher = (
        await DatabasePrincipalRepository.read_principal(session, analysis.submitted_by)
        if analysis.submitted_by
        else None
    )
    if launcher is None:
        return "the run's launcher is suspended"
    found = load(name)
    row = await session.get(PluginSettings, name)
    launch = plugin_launch(found, row)
    own = launch == PluginLaunch.EVERYONE
    queued = await analysis_picks(session, analysis, found)
    # A person's later change to their own pick is no reason to stop this run; a role
    # declared since it was queued has no frozen pick, and that is.
    picks = (
        {
            role: PluginPick(frozen.agent, frozen.model, frozen.credential_id)
            if (frozen := queued.get(role))
            else PluginPick(None, None, None)
            for role in found.role_names
        }
        if own
        else await saved_picks(session, found, row)
    )
    refusal = _refusal(launch, picks, launcher)
    if refusal is not None:
        return _REFUSALS[refusal]
    if _round_forbidden(analysis.target_kind, launcher):
        return "analyzing a round requires the contributor role"
    for role, saved in picks.items():
        credential_id = queued[role].credential_id if role in queued else None
        if credential_id is None or saved.credential_id != credential_id:
            return "an admin withdrew the credential this run was queued with"
        if own:
            credential = await session.get(UserCredential, credential_id)
            if credential is None or credential.user_id != launcher.user_id:
                return (
                    "this run was queued on someone else's credential; launch it again"
                )
        refusal = await _override_credential_refusal(
            session, analysis.skill_overlay_id, credential_id
        )
        if refusal is not None:
            return refusal
    return None


async def launch_options(
    session: AsyncSession, principal: Principal, name: str
) -> LaunchOptions:
    """The plugin's targets, and why *principal* may not launch it, if they may not."""
    found = load(name)
    refusal: str | None = "external"
    if found.manifest.own_picks:
        # With no pick saved it runs on the person's defaults: only the switch refuses.
        # Review note: not `external`, since a refinement's admission asks this.
        row = await session.get(PluginSettings, name)
        refusal = switch_refusal(plugin_launch(found, row), principal)
    elif not found.manifest.external:
        row = await session.get(PluginSettings, name)
        picks = await launch_picks(session, found, row, principal)
        refusal = _refusal(plugin_launch(found, row), picks, principal)
    return LaunchOptions(found.name, found.version, found.targets, refusal)


@dataclass(frozen=True)
class PluginPick:
    """The CLI, model, credential and options saved for a plugin's runs."""

    agent: str | None
    model: str | None
    credential_id: UUID | None
    agent_options: Mapping[str, Any] = field(default_factory=dict)
    picked_model: str | None = None


def pick_of(
    row: PluginSettings | PluginRoleSettings | UserPluginPick | None,
) -> PluginPick:
    """The pick a settings row saved; a role never saved has an empty one."""
    if row is None:
        return PluginPick(None, None, None)
    return PluginPick(
        row.agent,
        row.model,
        row.credential_id,
        dict(row.agent_options),
        row.picked_model,
    )


async def saved_picks(
    session: AsyncSession, found: Plugin, row: PluginSettings | None
) -> dict[str, PluginPick]:
    """Each of the plugin's roles' saved pick, in manifest order; a plugin with no roles
    has its one pick in its settings row."""
    if not found.manifest.roles:
        return {DEFAULT_ROLE: pick_of(row)}
    saved = {
        role.role: role
        for role in await session.scalars(
            sa.select(PluginRoleSettings).where(PluginRoleSettings.plugin == found.name)
        )
    }
    return {name: pick_of(saved.get(name)) for name in found.role_names}


async def own_plugin_picks(
    session: AsyncSession, user_id: str, names: Sequence[str]
) -> dict[str, dict[str, UserPluginPick]]:
    """*user_id*'s own saved picks for the named plugins, by plugin and then role."""
    picks: dict[str, dict[str, UserPluginPick]] = {name: {} for name in names}
    for row in await session.scalars(
        sa.select(UserPluginPick).where(
            UserPluginPick.user_id == user_id, UserPluginPick.plugin.in_(names)
        )
    ):
        picks[row.plugin][row.role] = row
    return picks


async def own_plugin_service_credentials(
    session: AsyncSession, user_id: str, plugins: Sequence[Plugin]
) -> dict[str, dict[str, UUID | None]]:
    """Read this account's references for the cards' current service slots."""
    slots = {
        found.name: {slot.name for slot in found.manifest.service_credentials}
        for found in plugins
        if found.manifest.service_credentials
    }
    picks: dict[str, dict[str, UUID | None]] = {name: {} for name in slots}
    if slots:
        for row in await session.scalars(
            sa.select(UserPluginCredential).where(
                UserPluginCredential.user_id == user_id,
                UserPluginCredential.plugin.in_(slots),
            )
        ):
            if row.slot in slots[row.plugin]:
                picks[row.plugin][row.slot] = row.credential_id
    return picks


async def launch_picks(
    session: AsyncSession,
    found: Plugin,
    row: PluginSettings | None,
    principal: Principal,
) -> dict[str, PluginPick]:
    """The role picks a launch by *principal* runs on, in manifest order: their own on
    a plugin open to everyone, the card's saved pick otherwise."""
    if plugin_launch(found, row) != PluginLaunch.EVERYONE:
        return await saved_picks(session, found, row)
    own = await own_plugin_picks(session, principal.user_id, [found.name])
    return {name: pick_of(own[found.name].get(name)) for name in found.role_names}


@dataclass(frozen=True)
class FrozenPick:
    """A role's pick as its launch froze it on the analysis."""

    agent: str | None
    model: str | None
    picked_model: str | None
    effort: str | None
    credential_id: UUID | None


async def analysis_picks(
    session: AsyncSession, analysis: Analysis, found: Plugin
) -> dict[str, FrozenPick]:
    """Each role's pick a launch froze: the first role's are the analysis row's own
    columns, every later role's a row of `analysis_role_picks`."""
    picks = {
        found.role_names[0]: FrozenPick(
            analysis.agent,
            analysis.model,
            analysis.picked_model,
            analysis.effort,
            analysis.credential_id,
        )
    }
    for later in await session.scalars(
        sa.select(AnalysisRolePick).where(
            AnalysisRolePick.analysis_id == analysis.analysis_id
        )
    ):
        picks[later.role] = FrozenPick(
            later.agent,
            later.model,
            later.picked_model,
            later.effort,
            later.credential_id,
        )
    return picks


# Review (PR 1640), shown not to hold: a revoked later-role key stops a launched run.
# `revoke_credential` cancels every queued analysis naming the key in any role, and a
# launched run stays `queued` until it files (`test_revoking_a_later_roles_credential`).
async def extra_role_payers(
    session: AsyncSession, analysis_id: UUID
) -> list[str | None]:
    """The owner of the credential each later role of a run pays with; None for one
    whose credential is gone, which `parties_active` counts as inactive."""
    return list(
        await session.scalars(
            sa.select(UserCredential.user_id)
            .select_from(AnalysisRolePick)
            .outerjoin(
                UserCredential,
                UserCredential.credential_id == AnalysisRolePick.credential_id,
            )
            .where(AnalysisRolePick.analysis_id == analysis_id)
        )
    )


def _check_role(found: Plugin, role: str, agent: str | None) -> None:
    """Refuse a harness the plugin's manifest does not allow for *role*."""
    allowed = next(
        (spec.harnesses for spec in found.manifest.roles if spec.name == role), ()
    )
    if agent is None or not allowed:
        return
    rows = {row.name for name in allowed if (row := pinned_cli(name)) is not None}
    chosen = pinned_cli(agent)
    if chosen is None or chosen.name not in rows:
        raise PluginRunRefused(
            f"{agent} cannot take the {role} role; choose {', '.join(allowed)}",
            code="role_harness",
        )


def plugin_gateway_channel(agent: str, *, proxy: bool = False) -> GatewayChannel | None:
    """The gateway channel *agent*'s pinned CLI reads an API key from; None for a CLI
    that takes a sign-in only."""
    row = pinned_cli(agent)
    if row is None or not row.run or (row.run.proxy_only and not proxy):
        return None
    return gateway_channel(row.run)


def own_key_gateway_pair(
    agent: str, credential: UserCredential
) -> tuple[ModelProvider | None, GatewayChannel | None]:
    """Resolve the same upstream and CLI channel for the picker and admission."""
    return gateway_provider(credential), plugin_gateway_channel(agent)


def _gateway_pair(
    agent: str, credential: UserCredential
) -> tuple[ModelProvider, GatewayChannel]:
    """The key's own-key row (the upstream) and the harness's gateway channel (its own
    protocol); a refusal names the one that is missing."""
    own_key, channel = own_key_gateway_pair(agent, credential)
    if channel is None:
        raise PluginRunRefused(
            f"{agent} takes a sign-in only; it has no API-key gateway route",
            code="route_not_offered",
        )
    if own_key is None:
        raise PluginRunRefused(
            f"the gateway cannot call {provider_display_name(credential.provider)} "
            "API keys",
            code="route_not_offered",
        )
    return own_key, channel


def _check_route(
    agent: str | None,
    credential: UserCredential | None,
    *,
    skill_files: tuple[str, ...],
    conversational: bool = False,
    external: bool = False,
) -> None:
    """Refuse a CLI with no run instructions, or a credential it cannot run with: a
    sign-in of its own provider, or an API key the gateway can call."""
    if credential is not None and service_credential_kinds(credential.provider):
        raise PluginRunRefused(
            f"{provider_display_name(credential.provider)} is a service credential "
            "and cannot run plugins",
            code="route_not_offered",
        )
    if agent is None:
        return
    allowed = plugin_clis(
        conversational=conversational, skill_files=skill_files, external=external
    )
    if agent not in allowed:
        raise PluginRunRefused(
            f"{agent} cannot run plugins yet; choose {', '.join(allowed)}",
            code="cli_cannot_run",
        )
    check_pick_credential(agent, credential)


def check_pick_credential(agent: str, credential: UserCredential | None) -> None:
    """Match a proxy to the CLI's endpoint settings and a vendor key to its gateway."""
    if credential is None:
        return
    if credential.kind is CredentialKind.API_PROXY:
        if plugin_gateway_channel(agent, proxy=True) is None:
            raise PluginRunRefused(
                f"{agent} only supports sign-in", code="route_not_offered"
            )
        return
    if credential.kind is CredentialKind.API_KEY:
        _gateway_pair(agent, credential)
        return
    provider = provider_for_harness(agent)
    if (
        credential.kind not in PLUGIN_CREDENTIAL_KINDS
        or provider is None
        or credential.provider != provider.credential_provider
        or credential.kind not in provider.credential_kinds
    ):
        raise PluginRunRefused(
            f"{agent} runs on its own provider's sign-in, or on an API key the "
            "gateway can call",
            code="route_not_offered",
        )


def picks_through_gateway(agent: str | None, credential: UserCredential | None) -> bool:
    """Whether the picker offers this pick as a gateway route: an API key that is not
    the harness's own provider's (`agents` lists the native one as a plain route)."""
    if (
        credential is None
        or credential.kind is not CredentialKind.API_KEY
        or service_credential_kinds(credential.provider)
    ):
        return False
    provider = provider_for_harness(agent) if agent else None
    return provider is None or credential.provider != provider.credential_provider


async def _route_flag(session: AsyncSession, pick: PluginPick) -> bool:
    """`picks_through_gateway` for *pick*'s key, stored beside it for Zero readers."""
    if pick.credential_id is None:
        return False
    credential = await session.get(UserCredential, pick.credential_id)
    return picks_through_gateway(pick.agent, credential)


@dataclass(frozen=True)
class PickedModel:
    """A saved pick as a run freezes it: the name the catalog check reads, the CLI's
    own model id (what the run's key serves), and the id to store beside the name."""

    name: str
    cli_model: str
    stored: str | None


def picked_model(
    model: str, picked: str | None, credential: UserCredential
) -> PickedModel:
    """A pick as the key's own-key row names it, as a job's does (`own_key_model`); the
    picker saves a gateway selection id (`_own_key_choices`). Others are kept."""
    own_key = (
        proxy_provider(credential)
        if credential.kind is CredentialKind.API_PROXY
        else gateway_provider(credential)
    )
    named = own_key_model(own_key, picked or model) if own_key else None
    if own_key is None or named is None:
        return PickedModel(model, picked or model, picked)
    cli_model = named.removeprefix(f"{own_key.harbor_model_prefix}/")
    return PickedModel(named, cli_model, cli_model)


async def _checked_picks(
    session: AsyncSession,
    principal: Principal,
    found: Plugin,
    pick: PluginPick,
    roles: Mapping[str, PluginPick] | None,
    *,
    targeted: bool = False,
) -> dict[str, PluginPick]:
    """The pick a save names for each role, once each credential is *principal*'s own
    and fits its CLI and role. A plugin with roles takes *roles*; others, *pick*."""
    given = dict(roles or {})
    if unknown := sorted(set(given) - {spec.name for spec in found.manifest.roles}):
        raise PluginRunRefused(
            f"{found.name} has no role {unknown[0]}", code="unknown_role"
        )
    if found.manifest.roles and pick != PluginPick(None, None, None):
        raise PluginRunRefused(f"{found.name} is picked role by role", code="role_pick")
    if not targeted:
        given = given or {DEFAULT_ROLE: pick}
    for role, saved in given.items():
        credential = None
        if saved.credential_id is not None:
            credential = await read_credential(
                session, credential_id=saved.credential_id, user_id=principal.user_id
            )
        _check_route(
            saved.agent,
            credential,
            conversational=found.manifest.conversational,
            skill_files=published_skill_files(found),
            external=found.manifest.external,
        )
        _check_role(found, role, saved.agent)
    return given


async def _write_own_picks(
    session: AsyncSession,
    user_id: str,
    found: Plugin,
    given: Mapping[str, PluginPick],
    *,
    replace_all: bool = True,
) -> None:
    """Save *given* as *user_id*'s own picks, one row per role of the plugin: an upsert,
    since two first saves have no row to lock."""
    moment = datetime.now(UTC)
    for role in found.role_names:
        if not replace_all and role not in given:
            continue
        pick = given.get(role, PluginPick(None, None, None))
        values = {
            "agent": pick.agent,
            "model": pick.model,
            "credential_id": pick.credential_id,
            "agent_options": dict(pick.agent_options),
            "picked_model": pick.picked_model,
            "via_gateway": await _route_flag(session, pick),
            "updated_at": moment,
        }
        await session.execute(
            insert(UserPluginPick)
            .values(user_id=user_id, plugin=found.name, role=role, **values)
            .on_conflict_do_update(
                index_elements=["user_id", "plugin", "role"], set_=values
            )
        )


async def _save_service_credential_picks(
    session: AsyncSession,
    user_id: str,
    found: Plugin,
    picks: Mapping[str, UUID | None],
) -> None:
    """Validate the owner's vault choices and write or clear the named slots."""
    slots = {slot.name: slot.provider for slot in found.manifest.service_credentials}
    if not slots:
        raise PluginRunRefused(
            "this plugin has no service credential slots", code="no_service_slots"
        )
    if unknown := sorted(picks.keys() - slots.keys()):
        raise PluginRunRefused(
            f"{found.name} has no service credential slot {unknown[0]}",
            code="unknown_service_slot",
        )
    for name, credential_id in picks.items():
        if credential_id is None:
            continue
        credential = await read_credential(
            session, credential_id=credential_id, user_id=user_id
        )
        service = slots[name]
        if (
            credential.provider != service.credential_provider
            or credential.kind not in service.credential_kinds
            or credential_health(credential) not in RUNNABLE_HEALTH
        ):
            raise PluginRunRefused(
                "choose an available credential for this service",
                code="service_credential_unavailable",
            )
    for name, credential_id in sorted(picks.items()):
        if credential_id is None:
            await session.execute(
                sa.delete(UserPluginCredential).where(
                    UserPluginCredential.user_id == user_id,
                    UserPluginCredential.plugin == found.name,
                    UserPluginCredential.slot == name,
                )
            )
        else:
            await session.execute(
                insert(UserPluginCredential)
                .values(
                    user_id=user_id,
                    plugin=found.name,
                    slot=name,
                    credential_id=credential_id,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "plugin", "slot"],
                    set_={"credential_id": credential_id},
                )
            )


async def save_own_pick(
    session: AsyncSession,
    principal: Principal,
    name: str,
    *,
    pick: PluginPick,
    roles: Mapping[str, PluginPick] | None = None,
    service_credential_picks: Mapping[str, UUID | None] | None = None,
) -> None:
    """Save *principal*'s own pick for a plugin open to everyone, the only kind that
    takes one; each credential must be their own."""
    found = load(name)
    launch = plugin_launch(found, await session.get(PluginSettings, name))
    if (refused := own_pick_refused(launch)) is not None:
        raise refused
    targeted = service_credential_picks is not None
    given = await _checked_picks(
        session, principal, found, pick, roles, targeted=targeted
    )
    refuse_keyless_own_picks(given.values())
    if service_credential_picks is not None:
        await _save_service_credential_picks(
            session, principal.user_id, found, service_credential_picks
        )
    if given:
        await _write_own_picks(
            session, principal.user_id, found, given, replace_all=not targeted
        )


async def save_settings(
    session: AsyncSession,
    principal: Principal,
    name: str,
    *,
    launch: PluginLaunch | None,
    pick: PluginPick,
    roles: Mapping[str, PluginPick] | None = None,
    service_credential_picks: Mapping[str, UUID | None] | None = None,
) -> PluginSettings | None:
    """An admin's settings for *name*, on credentials of their own. On Everyone, or
    leaving it for Off or with no pick, the pick is theirs and the shared one stays."""
    found = load(name)
    if launch is not None and launch not in launch_levels(found):
        raise PluginRunRefused(
            f"{found.manifest.title} cannot be set to {launch.value}",
            code="launch_not_offered",
        )
    targeted = service_credential_picks is not None
    given = await _checked_picks(
        session, principal, found, pick, roles, targeted=targeted
    )
    if found.manifest.own_picks:
        refuse_keyless_own_picks(given.values())
    if service_credential_picks is not None:
        await _save_service_credential_picks(
            session, principal.user_id, found, service_credential_picks
        )
    if launch is None:
        if given:
            await _write_own_picks(
                session, principal.user_id, found, given, replace_all=False
            )
        return await session.get(PluginSettings, name)
    row = await session.get(PluginSettings, name, with_for_update=True)
    # An Everyone card shows the saver's own pick: Off saves that pick as theirs, and
    # only an actual pick replaces the shared one the card was not showing.
    picked = any(item != PluginPick(None, None, None) for item in given.values())
    own = (
        found.manifest.own_picks  # which has no shared one
        or launch == PluginLaunch.EVERYONE
        or (
            plugin_launch(found, row) == PluginLaunch.EVERYONE
            and (launch == PluginLaunch.OFF or not picked)
        )
    )
    if row is None:
        row = PluginSettings(plugin=name)
        session.add(row)
    row.launch = launch
    row.updated_by = principal.user_id
    row.updated_at = datetime.now(UTC)
    # A chat on this plugin stops at its next look if the new switch or picks refuse it.
    # Review finding shown invalid: skipping a save that changes nothing would copy the
    # poll's access rule here, and the cost is one recheck per live chat (production has
    # held 15 Task QA sessions ever, read 2026-10-30).
    await mark_access_looks(session, chats=TaskQaSession.plugin == name)
    await session.flush()
    if own:
        if given:
            await _write_own_picks(
                session, principal.user_id, found, given, replace_all=not targeted
            )
        return row
    if not found.manifest.roles:
        await _write_pick(session, row, pick)
    await session.flush()
    for spec in found.manifest.roles:
        saved_role = await session.get(
            PluginRoleSettings, (name, spec.name), with_for_update=True
        )
        if saved_role is None:
            saved_role = PluginRoleSettings(plugin=name, role=spec.name)
            session.add(saved_role)
        await _write_pick(
            session, saved_role, given.get(spec.name, PluginPick(None, None, None))
        )
        saved_role.updated_at = row.updated_at
    await session.flush()
    return row


@dataclass(frozen=True)
class ExternalOrder:
    """What an external plugin's runner is handed: the card's pick, and how the picked
    CLI is given its credential (variables, files in its HOME, and its key variable)."""

    harness: str
    model: str
    effort: str | None
    credential: CredentialKind
    env: Mapping[str, str]
    files: Mapping[str, str]
    #: The variable the runner fills with its own SE key; None for a sign-in.
    key_env: str | None


async def external_order(
    session: AsyncSession,
    store: SecretStore,
    principal: Principal,
    name: str,
    *,
    gateway_base_url: str | None,
) -> ExternalOrder:
    """The card's pick for an external plugin's runner, called as the admin whose
    credential it is: a sign-in as its CLI reads it, or an API key's gateway address."""
    found = load(name)
    if not found.manifest.external or found.manifest.own_picks:
        raise PluginRunRefused(
            f"{found.manifest.title} has no order", code="not_external"
        )
    row = await session.get(PluginSettings, name)
    if plugin_launch(found, row) == PluginLaunch.OFF:
        raise PluginRunRefused(_REFUSALS["off"], code="off")
    pick = (await saved_picks(session, found, row))[found.role_names[0]]
    cli = pinned_cli(pick.agent or "")
    credential = (
        await session.get(UserCredential, pick.credential_id)
        if pick.credential_id
        else None
    )
    if not pick.model or cli is None or cli.run is None or credential is None:
        raise PluginRunRefused(
            "pick a CLI, model and credential in Settings, Plugins", code="not_set_up"
        )
    if credential.user_id != principal.user_id:
        raise PluginRunRefused(
            "this card's credential belongs to the admin who saved it; ask with "
            "their SE key",
            code="not_yours",
        )
    # A sign-in past its expiry is rotated before its health is read, as a job's
    # preflight does (`preflight_refresh`); a revoked one is refused by the refresh.
    if (credential.provider, credential.kind) in REFRESHABLE:
        try:
            credential = (
                await refresh_subscription_credential_if_due(
                    session,
                    store,
                    credential_id=credential.credential_id,
                    user_id=credential.user_id,
                    within=preflight_lead(credential),
                )
                or credential
            )
        except (
            OAuthRefreshRefused,
            OAuthRefreshUnavailable,
            CredentialUnusable,
        ) as exc:
            raise PluginRunRefused(_OWN_UNUSABLE, code="credential_unusable") from exc
    if credential_health(credential) not in RUNNABLE_HEALTH:
        raise PluginRunRefused(_OWN_UNUSABLE, code="credential_unusable")
    effort = _effort(pick.agent_options)
    model = picked_model(pick.model, pick.picked_model, credential).cli_model
    if credential.kind in (CredentialKind.API_KEY, CredentialKind.API_PROXY):
        key_env = cli.run.api_key_env
        if credential.kind is CredentialKind.API_PROXY:
            if model not in (credential.proxy_models or ()):
                raise PluginRunRefused(
                    "The proxy no longer lists this model", code="credential_unusable"
                )
            address = proxy_address(credential)
            ref, stored = await read_current_secret(session, store, credential)
            if ref != credential.secret_ref:
                raise PluginRunRefused(_OWN_UNUSABLE, code="credential_unusable")
            assert key_env is not None
            extra = {
                key_env: proxy_key(
                    credential, stored, ProxyUse("review", name, (model,))
                )
            }
            key_env = None
        else:
            if gateway_base_url is None:
                raise PluginRunRefused(_NO_GATEWAY, code="gateway_required")
            address = f"{gateway_base_url.rstrip('/')}/k/{credential.label}/{model}"
            extra = {}
        return ExternalOrder(
            cli.run.harbor_agent or cli.name,
            model,
            effort,
            credential.kind,
            {**gateway_env(cli.run, base_url=address, model=model), **extra},
            gateway_file_texts(cli.run, base_url=address, model=model),
            key_env,
        )
    # Reviewed 2026-11-12 (pre-push review): a login the runner's CLI rotates is not
    # written back here. The platform refreshes first, so the runner starts on a fresh
    # token; whether its CLI still rewrites the file is measured when the workflows
    # start asking, and the write-back ships with them (TM-36).
    _, stored = await read_current_secret(session, store, credential)
    secret = agent_secret(cli.run, credential.provider, credential.kind, stored)
    env = {cli.run.signin_env: secret} if cli.run.signin_env else {}
    files = {} if env or cli.signin_file is None else {cli.signin_file: secret}
    return ExternalOrder(
        cli.run.harbor_agent or cli.name,
        model,
        effort,
        credential.kind,
        env,
        files,
        None,
    )


async def _write_pick(
    session: AsyncSession,
    row: PluginSettings | PluginRoleSettings,
    pick: PluginPick,
) -> None:
    """Save *pick* on a settings row."""
    row.agent = pick.agent
    row.model = pick.model
    row.credential_id = pick.credential_id
    row.agent_options = dict(pick.agent_options)
    row.picked_model = pick.picked_model
    row.via_gateway = await _route_flag(session, pick)


async def _validate_comparison(
    session: AsyncSession,
    storage: ObjectStorage,
    sources: list[Analysis],
    baseline_analysis_id: UUID,
) -> None:
    """Check source byte budgets inside the route admission slot."""
    declared = 0
    for source in sources:
        if source.status != AnalysisStatus.READY:
            continue
        for path in COMPARISON_FILES:
            found = await find_analysis_file(session, storage, source, path)
            declared += found.size_bytes if found else 0
        if declared > MAX_COMPARISON_INPUT_BYTES:
            raise AnalysisRefused(
                "comparison inputs exceed 32 MiB; select fewer reports"
            )
    snapshots = []
    actual = 0
    for source in sources:
        await require_comparison_metrics(session, storage, source)
        if source.status != AnalysisStatus.READY:
            continue
        files = {}
        for path in COMPARISON_FILES:
            try:
                content = (
                    await read_analysis_file(session, storage, source, path)
                ).content
            except TaskFileNotFound as exc:
                raise AnalysisRefused(f"comparison source is missing {path}") from exc
            actual += len(content.encode("utf-8"))
            if actual > MAX_COMPARISON_INPUT_BYTES:
                raise AnalysisRefused(
                    "comparison inputs exceed 32 MiB; select fewer reports"
                )
            files[path] = content
        snapshots.append(
            {
                "analysis_id": str(source.analysis_id),
                "manifest_digest": source.manifest_digest,
                "round_revision": source.round_revision,
                "membership_digest": source.membership_digest,
                "files": files,
            }
        )
    try:
        await asyncio.to_thread(
            encode_comparison_snapshot,
            str(baseline_analysis_id),
            snapshots,
            max_bytes=MAX_COMPARISON_INPUT_BYTES,
        )
    except ValueError as exc:
        raise AnalysisRefused(str(exc)) from exc


async def launch_plugin_run(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    spec: AnalysisTargetSpec,
    principal: Principal,
    name: str,
    *,
    catalogs: ModelCatalogService | None,
    previous_analysis_id: UUID | None = None,
) -> Analysis:
    """Queue one run of plugin *name* over *spec* on the pick `launch_picks` names; the
    worker runs it. The caller's run on the same target still queued is returned."""
    found = load(name)
    if found.manifest.conversational:
        raise PluginRunRefused(
            f"Open {found.manifest.title} to start a conversation",
            code="unsupported_target",
        )
    if found.manifest.external:
        raise PluginRunRefused(_REFUSALS["external"], code="external")
    if spec.kind.value not in found.targets:
        raise PluginRunRefused(
            f"{name} does not read a {spec.kind.value}", code="unsupported_target"
        )
    row = await session.get(PluginSettings, name)
    launch = plugin_launch(found, row)
    picks = await launch_picks(session, found, row, principal)
    refusal = _refusal(launch, picks, principal)
    if refusal is not None:
        raise PluginRunRefused(_REFUSALS[refusal], code=refusal)
    own = launch == PluginLaunch.EVERYONE
    unusable = _OWN_UNUSABLE if own else _UNUSABLE
    if _round_forbidden(spec.kind, principal):
        raise PluginRunRefused(
            "analyzing a round requires the contributor role", code="forbidden"
        )
    try:
        target = await resolve_target(session, spec, principal)
    except AnalysisTargetMissing as exc:
        raise PluginRunRefused(str(exc), code="target_missing") from exc
    credentials: dict[str, UserCredential] = {}
    # Review (PR 827), by design: on Admins only, saving their own credential is the
    # owner's consent to sponsor admins' runs; a role change does not withdraw it, and
    # revoking the credential stops queued and running analyses.
    for role, saved in picks.items():
        credential = await session.get(UserCredential, saved.credential_id)
        if credential is None:
            code = "not_picked" if own else "not_set_up"
            raise PluginRunRefused(
                _REFUSALS[code],
                code=code,
                detail=f"the credential picked for {role} no longer exists",
            )
        _check_route(saved.agent, credential, skill_files=published_skill_files(found))
        _check_role(found, role, saved.agent)
        if not await parties_active(session, credential.user_id):
            owner = (
                f"the account that owns credential {credential.label!r} is not active"
            )
            raise PluginRunRefused(
                unusable,
                code="credential_unusable",
                detail=_picked_for(picks, credential, owner),
            )
        credentials[role] = credential
    previous = (
        await session.get(Analysis, previous_analysis_id)
        if previous_analysis_id
        else None
    )
    if previous_analysis_id is not None:
        facts = await analysis_facts(session, [previous] if previous else [], principal)
        if (
            previous is None
            or previous.analysis_id not in facts.readable
            or previous.status != AnalysisStatus.READY
        ):
            raise PluginRunRefused(
                "previous analysis is unavailable", code="target_missing"
            )
    if previous is not None and (
        error := recommendation_followup_error(spec, previous)
    ):
        raise PluginRunRefused(error, code="same_run")
    from ge_api.services.skill_refinement import active_plugin_overlay

    overlay_id = await active_plugin_overlay(
        session, principal, found.name, found.version
    )
    active = await _active_launch(
        session,
        spec,
        principal,
        found.name,
        previous_analysis_id,
        overlay_id=overlay_id,
    )
    if active is not None:
        return active
    try:
        organization_id = await admit_launch(session, user_id=principal.user_id)
    except SpendRefused as exc:
        raise PluginRunRefused(str(exc), code=BALANCE_EXHAUSTED) from exc
    if spec.kind is AnalysisTarget.COMPARISON:
        assert isinstance(target, list)
        sources = []
        for source in target:
            assert isinstance(source, Analysis)
            sources.append(source)
        assert spec.baseline_analysis_id is not None
        try:
            await _validate_comparison(
                session, services.storage, sources, spec.baseline_analysis_id
            )
        except AnalysisRefused as exc:
            raise PluginRunRefused(str(exc), code="target_missing") from exc
    if previous is not None:
        try:
            await read_recommendations(session, services.storage, previous)
        except AnalysisRefused as exc:
            raise PluginRunRefused(str(exc), code="target_missing") from exc
    admitted: dict[str, PickedModel] = {}
    gateway_routes: list[PluginRunGatewayRoute] = []
    analysis_id = uuid4()
    distinct = {item.credential_id: item for item in credentials.values()}
    checked: UserCredential | None = None
    try:
        for item in distinct.values():
            checked = item
            health = credential_health(item)
            if health not in RUNNABLE_HEALTH:
                raise CredentialUnusable(unusable_reason(item, health))
            await CredentialPreflight(
                session,
                services.secrets,
                user_id=item.user_id,
                enabled=services.settings.secrets.live_probe,
            )([item.credential_id])
        for role, saved in picks.items():
            checked = credentials[role]
            admitted[role], frozen = await admit_role(
                session,
                services,
                api,
                catalogs,
                role=role,
                saved=saved,
                credential=credentials[role],
                run_id=analysis_id,
            )
            if frozen is not None:
                gateway_routes.append(frozen)
    except (CredentialUnusable, JobSubmissionRefused) as exc:
        # The launcher may not own the credential, so it gets a fixed message; the
        # detail is logged and carried for an admin's notice.
        logger.warning("plugin run credential check refused: %s", exc)
        reason = str(exc)
        # A probe that rejects the key marks it revoked first, so the first refusal
        # reads as every later launch's does and a trigger tells one incident once.
        if checked is not None and (
            (health := credential_health(checked)) not in RUNNABLE_HEALTH
        ):
            reason = unusable_reason(checked, health)
        raise PluginRunRefused(
            unusable,
            code="credential_unusable",
            detail=_picked_for(picks, checked, reason),
        ) from exc
    # As `submit_task_job`: the network checks run unlocked, then a revoke and this
    # queueing serialize; each row is read again under the lock, in id order.
    for item in sorted(distinct.values(), key=lambda item: item.credential_id):
        await lock_credential_admission_scope(
            session, credential_id=item.credential_id, shared=True
        )
        await session.refresh(item)
        if (health := credential_health(item)) not in RUNNABLE_HEALTH:
            raise PluginRunRefused(
                unusable,
                code="credential_unusable",
                detail=_picked_for(picks, item, unusable_reason(item, health)),
            )
        refusal = await _override_credential_refusal(
            session, overlay_id, item.credential_id
        )
        if refusal:
            owner = f"the account that owns credential {item.label!r} does not own"
            raise PluginRunRefused(
                refusal,
                code="credential_unusable",
                detail=_picked_for(picks, item, f"{owner} the active private override"),
            )
    from ge_api.services.analyses import target_owner_only

    first, *later = picks

    analysis = Analysis(
        owner_only=target_owner_only(target)
        or overlay_id is not None
        or (previous is not None and previous.owner_only)
        or spec.kind == AnalysisTarget.REFINEMENT,
        skill_overlay_id=overlay_id,
        analysis_id=analysis_id,
        target_kind=spec.kind,
        group_id=spec.group_id,
        producer=f"{found.name}@{found.version}",
        model=admitted[first].name,
        agent=picks[first].agent,
        picked_model=admitted[first].stored,
        effort=_effort(picks[first].agent_options),
        credential_id=credentials[first].credential_id,
        submitted_by=principal.user_id,
        organization_id=organization_id,
        status=AnalysisStatus.QUEUED,
        previous_analysis_id=previous_analysis_id,
        baseline_analysis_id=spec.baseline_analysis_id,
        public_inputs=(
            previous.public_inputs and previous.target_kind == AnalysisTarget.ROUND
        )
        if previous
        else True,
    )
    if overlay_id is not None or spec.kind in (
        AnalysisTarget.COMPARISON,
        AnalysisTarget.REFINEMENT,
        AnalysisTarget.EVENT,
    ):
        analysis.public_inputs = False
    if isinstance(target, CompletedRound):
        place_round(analysis, target, None)
    session.add(analysis)
    await session.flush()
    if spec.kind is AnalysisTarget.EVENT:
        assert spec.event_key is not None and spec.event_verdict is not None
        session.add(
            AnalysisEvent(
                analysis_id=analysis.analysis_id,
                plugin=found.name,
                event_key=spec.event_key,
                verdict=dict(spec.event_verdict),
                issue=spec.event_issue,
            )
        )
    # Review (PR 1614), shown not to fail: a key edited between pricing and the lock
    # leaves an old `credential_secret_ref`, and worker activation prices it again.
    session.add_all(gateway_routes)
    session.add_all(
        AnalysisRolePick(
            analysis_id=analysis.analysis_id,
            role=role,
            agent=picks[role].agent,
            model=admitted[role].name,
            picked_model=admitted[role].stored,
            effort=_effort(picks[role].agent_options),
            credential_id=credentials[role].credential_id,
        )
        for role in later
    )
    session.add_all(
        AnalysisJob(analysis_id=analysis.analysis_id, job_id=job_id)
        for job_id in spec.job_ids
    )
    session.add_all(
        AnalysisTrial(analysis_id=analysis.analysis_id, trial_id=trial_id)
        for trial_id in spec.trial_ids
    )
    session.add_all(
        AnalysisSource(analysis_id=analysis.analysis_id, source_analysis_id=source_id)
        for source_id in spec.analysis_ids
    )
    await session.flush()
    from ge_api.services.live_changes import notify_benchmark_analyses

    await notify_benchmark_analyses(session, analysis_ids=[analysis.analysis_id])
    return analysis


def _listed_id(served: Mapping[str, ModelCatalog], pick: PickedModel) -> str:
    """The id *pick*'s list gives its model, by whichever name it was picked."""
    return next(
        (
            model.provider_model_id
            for catalog in served.values()
            for model in catalog.models
            if pick.name in (model.provider_model_id, model.harbor_model_name)
        ),
        pick.cli_model,
    )


async def admit_role(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService | None,
    *,
    role: str,
    saved: PluginPick,
    credential: UserCredential,
    run_id: UUID,
    by_id: bool = False,
) -> tuple[PickedModel, PluginRunGatewayRoute | None]:
    """One role's pick as its run would use it, and its frozen gateway route (None for a
    sign-in). *by_id* takes the list's own id too, and tells the CLI that one."""
    assert saved.agent and saved.model
    # Review (PR 827), edge case: `picked_model` is the same catalog choice's CLI id
    # (settings `pickFromRequest`); only a hand-built admin request splits them.
    pick = picked_model(saved.model, saved.picked_model, credential)
    served = await validate_models_for_selected_credential(
        session,
        models=[pick.name],
        selected={CredentialRole.AGENT: credential},
        catalogs=api.credential_model_catalogs,
        service=catalogs,
        agents=[saved.agent],
        by_id=by_id,
    )
    if by_id:
        pick = replace(pick, cli_model=_listed_id(served, pick))
    route = await freeze_gateway_route(
        session,
        services,
        catalogs,
        credential,
        run_id=run_id,
        cli=saved.agent,
        cli_model=pick.cli_model,
        role=role,
    )
    return pick, route


async def freeze_gateway_route(
    session: AsyncSession,
    services: Services,
    catalogs: ModelCatalogService | None,
    credential: UserCredential,
    *,
    run_id: UUID,
    cli: str,
    cli_model: str,
    role: str = DEFAULT_ROLE,
) -> PluginRunGatewayRoute | None:
    """The run's own-key gateway route for *role*, priced now; None for a sign-in. An
    API key reaches a CLI only through the gateway, so it is refused where none can."""
    if credential.kind is CredentialKind.API_PROXY and cli_model not in (
        credential.proxy_models or ()
    ):
        raise JobSubmissionRefused("The selected proxy model is unavailable")
    if credential.kind not in GATEWAY_KINDS:
        return None
    lifecycle = services.gateway_route_lifecycle
    if (
        lifecycle is None
        or catalogs is None
        or not services.settings.cheaperinference_byok_enabled
    ):
        raise PluginRunRefused(_NO_GATEWAY, code="gateway_required")
    row, channel = _gateway_pair(cli, credential)
    # The CLI runs the provider's own id, so that id is what the key must serve.
    price = await admit_own_key_price(
        session, catalogs, row, credential, model_id=cli_model
    )
    harness = pinned_cli(cli)
    assert harness is not None and harness.run is not None
    protocol = (
        PINNED_HARNESS_PROVIDER_SUPPORT[harness.run.harbor_agent].gateway_protocol
        if harness.run.proxy_only and harness.run.harbor_agent
        else next(
            protocol
            for protocol, definition in GATEWAY_PROTOCOL_DEFINITIONS.items()
            if definition == channel
        )
    )
    return _own_key_route(
        lifecycle,
        row,
        credential,
        price,
        run_id=run_id,
        role=role,
        model_id=cli_model,
        served_model=cli_model,
        protocol=protocol,
    )


def seat_gateway_model(
    binding: Mapping[str, Any], key: UserCredential
) -> tuple[ModelProvider, str, GatewayProtocol]:
    """Match a frozen team binding to the key's provider and the harness's wire."""
    route = team_cli_route(binding["harness"], key.provider, key.kind)
    row = route.catalog_provider
    protocol = PINNED_HARNESS_PROVIDER_SUPPORT[route.harness].gateway_protocol
    # Review #4381: resolve_team_seat turns bare BYOK picks into Harbor names.
    # The persisted binding must match that same name on admission and adoption.
    model = binding["model"]
    if (
        binding["route"] != "byok"
        or route.mode != "byok"
        or binding["provider"] != key.provider.value
        or binding["kind"] != key.kind.value
        or binding["protocol"] != route.protocol
        or protocol not in GATEWAY_PROTOCOL_DEFINITIONS
        or row.upstream is None
        or own_key_model(row, model) != model
    ):
        raise ValueError("the seat has no matching gateway route")
    model_id = model.partition("/")[2]
    return row, model_id, protocol


def owner_seat_route(binding: Mapping[str, Any]) -> dict[str, Any]:
    """The route columns a seat with no saved key takes from its frozen *binding*: the
    gateway serves its model from the entry an ordinary run's key names."""
    route = team_owner_route(binding["harness"], binding["model"])
    provider = route.catalog_provider.credential_provider
    protocol = PINNED_HARNESS_PROVIDER_SUPPORT[route.harness].gateway_protocol
    if (
        binding["route"] != route.mode
        or binding["kind"] is not None
        or provider is None
        or binding["provider"] != provider.value
        or binding["protocol"] != route.protocol
        or protocol not in GATEWAY_PROTOCOL_DEFINITIONS
    ):
        raise ValueError("the seat has no matching gateway route")
    # A binding from before self-hosted seats has no record: its model is its entry.
    entry = binding.get("self_hosted", {}).get("entry", binding["model"])
    return {
        "credential_id": None,
        "provider": provider,
        "model": binding["model"],
        "protocol": protocol.value,
        "upstream_model": binding["model"],
        "deployment_alias": entry,
    }


@dataclass(frozen=True, slots=True)
class SeatGateway:
    """Gateway and catalog reads shared by one team submission or agent retry."""

    lifecycle: GatewayRouteLifecycle | None
    catalogs: ModelCatalogService | None
    admission: ModelAdmission | None
    #: Whether saved keys may go through the gateway; a seat with none needs no switch.
    own_keys: bool = True

    async def freeze(
        self, session: AsyncSession, seat: JobSeatCredential
    ) -> PluginRunGatewayRoute | None:
        """Freeze a gateway seat under its own role, leaving other transports alone;
        only a saved key's route is priced here."""
        binding = seat.binding
        if not binding or binding.get("route") != "byok":
            return None
        role = seat_role(seat.seat_name)
        route_id = role_route_id(seat.job_id, role)
        if seat.credential_id is None:
            if self.lifecycle is None:
                raise JobSubmissionRefused("LiteLLM gateway is not configured")
            return PluginRunGatewayRoute(
                run_id=seat.job_id,
                role=role,
                route_id=route_id,
                gateway_id=self.lifecycle.gateway_id,
                key_alias=f"ge-job-{route_id}",
                cli_model=binding["model"],
                secret_ref=self.lifecycle.secret_ref(route_id),
                **owner_seat_route(binding),
            )
        if self.lifecycle is None or self.catalogs is None or not self.own_keys:
            raise JobSubmissionRefused(_NO_GATEWAY)
        key = await session.get(UserCredential, seat.credential_id)
        if key is None:
            raise JobSubmissionRefused("the seat credential no longer exists")
        row, model_id, protocol = seat_gateway_model(binding, key)
        price = await admit_own_key_price(
            session,
            self.catalogs,
            row,
            key,
            model_id=model_id,
            admission=self.admission,
        )
        return _own_key_route(
            self.lifecycle,
            row,
            key,
            price,
            run_id=seat.job_id,
            role=role,
            model_id=model_id,
            served_model=binding["model"],
            protocol=protocol,
        )


async def freeze_judge_route(
    session: AsyncSession,
    services: Services,
    catalogs: ModelCatalogService | None,
    credential: UserCredential,
    *,
    job_id: UUID,
    selector: str,
) -> PluginRunGatewayRoute:
    """A job grader's own-key route, priced now: the gateway serves the name RewardKit
    calls under `openai/`, on a key of its own, so the agent's spend stays separate."""
    lifecycle = services.gateway_route_lifecycle
    if (
        lifecycle is None
        or catalogs is None
        or not services.settings.cheaperinference_byok_enabled
    ):
        raise PluginRunRefused(_NO_GATEWAY, code="gateway_required")
    row = own_key_judge_row(selector)
    if (
        row is None
        or row.upstream is None
        or credential.kind not in GATEWAY_KINDS
        or credential.provider is not row.credential_provider
    ):
        raise PluginRunRefused(
            "this judge route needs an API key of its own provider",
            code="route_not_offered",
        )
    model_id = own_key_judge_model(selector)
    price = await admit_own_key_price(
        session, catalogs, row, credential, model_id=model_id
    )
    return _own_key_route(
        lifecycle,
        row,
        credential,
        price,
        run_id=job_id,
        role=JUDGE_ROLE,
        model_id=model_id,
        served_model=selector.removeprefix("openai/"),
        protocol=GatewayProtocol.OPENAI_COMPATIBLE,
    )


def _own_key_route(
    lifecycle: GatewayRouteLifecycle,
    row: ModelProvider,
    credential: UserCredential,
    price: OwnKeyPrice,
    *,
    run_id: UUID,
    role: str,
    model_id: str,
    served_model: str,
    protocol: GatewayProtocol,
) -> PluginRunGatewayRoute:
    """The route row for one own-key model: *model_id* is the provider's name for it,
    *served_model* the name its caller sends the gateway."""
    upstream_model = upstream_name(row, model_id)
    route_id = role_route_id(run_id, role)
    return PluginRunGatewayRoute(
        run_id=run_id,
        role=role,
        route_id=route_id,
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{route_id}",
        model=f"{row.harbor_model_prefix}/{model_id}",
        cli_model=served_model,
        protocol=protocol.value,
        secret_ref=lifecycle.secret_ref(route_id),
        credential_id=credential.credential_id,
        provider=credential.provider,
        upstream_model=upstream_model,
        deployment_alias=login_deployment_alias(
            credential.credential_id, upstream_model
        ),
        request_cost_known=True,
        **route_price(price),
    )


def route_price(price: OwnKeyPrice) -> dict[str, Any]:
    """The route columns a fresh *price* sets: what the run's key bills at, and the
    stored key that price was admitted for."""
    return {
        "credential_secret_ref": price.credential_secret_ref,
        "input_cost_per_token": price.input_cost_per_token,
        "output_cost_per_token": price.output_cost_per_token,
        "cache_read_input_token_cost": price.cache_read_input_token_cost,
        "cache_creation_input_token_cost": price.cache_creation_input_token_cost,
        "request_cost": own_key_request_cost(price.model.price),
        "catalog_endpoint": price.catalog_endpoint,
        "catalog_observed_at": price.catalog_observed_at,
    }


async def _active_launch(
    session: AsyncSession,
    spec: AnalysisTargetSpec,
    principal: Principal,
    name: str,
    previous_analysis_id: UUID | None = None,
    *,
    overlay_id: UUID | None = None,
) -> Analysis | None:
    """The caller's queued launch of plugin *name* on exactly *spec*, locked so two
    clicks cannot both start one; a second click returns it. An event's key is unique
    to its plugin, so its run is returned in any status, for any caller."""
    if spec.kind == AnalysisTarget.EVENT:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"plugin-run:{name}:event:{spec.event_issue or spec.event_key}"},
        )
        same_event = sa.and_(
            AnalysisEvent.plugin == name,
            AnalysisEvent.event_key == spec.event_key,
        )
        # Review (2026-11-09): a joining email's key is not stored, by design. Once the
        # run ends, a redelivered notice goes back through the intake, which judges each
        # email from the issue log before any launch, so a run starts only if needed.
        same_issue_running = sa.and_(
            AnalysisEvent.plugin == name,
            AnalysisEvent.issue == spec.event_issue,
            Analysis.status == AnalysisStatus.QUEUED,
        )
        return await session.scalar(
            sa.select(Analysis)
            .join(AnalysisEvent, AnalysisEvent.analysis_id == Analysis.analysis_id)
            .where(
                sa.or_(same_event, same_issue_running)
                if spec.event_issue
                else same_event
            )
            .order_by(Analysis.created_at)
            .limit(1)
        )
    # Review (Sonnet, 2026-10-11), by design: no per-user or global cap on runs. The
    # principal chose uncapped launches; the admin limits use with the launch switch.
    target = spec.refinement_id or spec.round_id or spec.group_id
    named = (
        str(target)
        if target
        else ",".join(sorted(map(str, spec.analysis_ids or spec.job_ids)))
    )
    if spec.trial_ids:
        named += ":" + ",".join(map(str, spec.trial_ids))
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"plugin-run:{name}:{principal.user_id}:{spec.kind}:{named}"},
    )
    if spec.kind == AnalysisTarget.REFINEMENT:
        from ge_api.db.tables.skill_refinements import SkillRefinement

        refinement = await session.get(SkillRefinement, spec.refinement_id)
        linked = (
            await session.get(Analysis, refinement.analysis_id)
            if refinement and refinement.analysis_id
            else None
        )
        if linked and linked.status in {
            AnalysisStatus.FAILED,
            AnalysisStatus.CANCELLED,
        }:
            raise PluginRunRefused(
                "Create a revision to run refinement again", code="refinement_finished"
            )
        return linked
    queued = (
        Analysis.producer.startswith(f"{name}@"),
        Analysis.submitted_by == principal.user_id,
        Analysis.target_kind == spec.kind,
        Analysis.round_id.is_not_distinct_from(spec.round_id),
        Analysis.group_id.is_not_distinct_from(spec.group_id),
        Analysis.status == AnalysisStatus.QUEUED,
        Analysis.skill_overlay_id.is_not_distinct_from(overlay_id),
        Analysis.previous_analysis_id.is_not_distinct_from(previous_analysis_id),
        Analysis.baseline_analysis_id.is_not_distinct_from(spec.baseline_analysis_id),
        # An unstamped match from an older API is adopted, not launched again.
        sa.or_(
            Analysis.deployment == current_deployment(),
            Analysis.deployment.is_(None),
        ),
    )
    candidates = await session.scalars(
        sa.select(Analysis).where(*queued).order_by(Analysis.created_at.desc())
    )
    rows = list(candidates)
    if not rows:
        return None
    jobs: dict[UUID, set[UUID]] = {row.analysis_id: set() for row in rows}
    trials: dict[UUID, set[UUID]] = {row.analysis_id: set() for row in rows}
    # One read for every candidate's jobs and trial set, tagged by which it is.
    links = await session.execute(
        sa.union_all(
            sa.select(
                AnalysisJob.analysis_id, AnalysisJob.job_id, sa.literal(False)
            ).where(AnalysisJob.analysis_id.in_(jobs)),
            sa.select(
                AnalysisTrial.analysis_id, AnalysisTrial.trial_id, sa.literal(True)
            ).where(AnalysisTrial.analysis_id.in_(jobs)),
        )
    )
    for analysis_id, linked, is_trial in links:
        (trials if is_trial else jobs)[analysis_id].add(linked)
    if spec.kind == AnalysisTarget.COMPARISON:
        links = await session.execute(
            sa.select(
                AnalysisSource.analysis_id, AnalysisSource.source_analysis_id
            ).where(AnalysisSource.analysis_id.in_(jobs))
        )
        for analysis_id, source_id in links:
            jobs[analysis_id].add(source_id)
    wanted = set(spec.analysis_ids or spec.job_ids)
    for row in rows:
        if jobs[row.analysis_id] != wanted or trials[row.analysis_id] != set(
            spec.trial_ids
        ):
            continue
        # Only the returned run is locked, so a probe's revoke can cancel the others;
        # one that left the match while unlocked is passed over.
        match = await session.scalar(
            sa.select(Analysis)
            .where(Analysis.analysis_id == row.analysis_id, *queued)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if match is None:
            continue
        if match.deployment is None and match.execution is None:
            match.deployment = current_deployment()  # this stack's worker now starts it
        return match
    return None


async def plugin_settings(
    session: AsyncSession,
) -> list[tuple[Plugin, PluginSettings | None]]:
    """Every shipped plugin with its admin settings, None for one never saved."""
    root = plugins_root()
    if root is None:
        return []
    found = load_plugins(root)
    rows = {
        row.plugin: row
        for row in await session.scalars(
            sa.select(PluginSettings).where(
                PluginSettings.plugin.in_([item.name for item in found])
            )
        )
    }
    return [(item, rows.get(item.name)) for item in found]


async def plugin_role_settings(
    session: AsyncSession, names: Sequence[str]
) -> dict[str, dict[str, PluginRoleSettings]]:
    """The saved role picks of the named plugins, by plugin and then role."""
    saved: dict[str, dict[str, PluginRoleSettings]] = {name: {} for name in names}
    for row in await session.scalars(
        sa.select(PluginRoleSettings).where(PluginRoleSettings.plugin.in_(names))
    ):
        saved[row.plugin][row.role] = row
    return saved


async def cancel_plugin_run(
    session: AsyncSession, analysis: Analysis, principal: Principal
) -> Analysis:
    """Mark *analysis* cancelled for its launcher or an admin; the worker's run sees
    the status and stops its execution."""
    if not may_cancel(analysis, principal):
        raise PluginRunRefused("only its launcher may cancel a run", code="forbidden")
    locked = await session.scalar(
        sa.select(Analysis)
        .where(Analysis.analysis_id == analysis.analysis_id)
        .with_for_update()
    )
    if locked is None or locked.status != AnalysisStatus.QUEUED:
        raise PluginRunRefused("this analysis is not running", code="not_running")
    locked.status = AnalysisStatus.CANCELLED
    locked.ended_at = datetime.now(UTC)
    await session.flush()
    return locked
