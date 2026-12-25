"""Plugin launch decisions: who may launch, which pick fits which CLI, and what each
refusal says, with the registry seams faked."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisTarget, PluginLaunch
from ge_api.services import plugin_runs
from ge_api.services.plugin_runs import (
    NO_OWN_CREDENTIAL,
    PluginPick,
    PluginRunRefused,
    _check_role,
    _effort,
    _refusal,
    check_pick_credential,
    launch_levels,
    launch_refusal,
    own_pick_refused,
    picked_model,
    picks_through_gateway,
    plugin_launch,
    refuse_keyless_own_picks,
    switch_refusal,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role

MEMBER = Principal(user_id="member", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)


def _plugin(
    *,
    conversational: bool = False,
    external: bool = False,
    own_picks: bool = False,
    roles=(),
    name: str = "review",
    version: str = "1.0.0",
    targets: tuple[str, ...] = ("analysis",),
):
    """A plugin manifest as the launch decisions read it."""
    return SimpleNamespace(
        name=name,
        version=version,
        targets=targets,
        role_names=tuple(spec.name for spec in roles) or ("lead",),
        manifest=SimpleNamespace(
            conversational=conversational,
            external=external,
            own_picks=own_picks,
            roles=tuple(roles),
            skill=None,
        ),
    )


def _pick(agent="claude", model="m", credential_id="credential"):
    """A pick with each field filled unless one is named None."""
    return PluginPick(agent, model, credential_id)


def test_the_launch_switch_refuses_off_and_admin_only_cards() -> None:
    """Off refuses everyone; admins-only refuses a member and admits an admin;
    everyone admits a member."""
    assert switch_refusal(PluginLaunch.OFF, ADMIN) == "off"
    assert switch_refusal(PluginLaunch.ADMINS, MEMBER) == "admins_only"
    assert switch_refusal(PluginLaunch.ADMINS, ADMIN) is None
    assert switch_refusal(PluginLaunch.EVERYONE, MEMBER) is None


def test_a_launch_refusal_says_the_switch_before_any_pick() -> None:
    """The switch's refusal wins over an incomplete pick and is said in the words the
    card shows; a complete pick under a letting switch has no refusal."""
    complete = {"lead": _pick()}

    assert launch_refusal(PluginLaunch.OFF, {}, MEMBER) == (
        "an admin has switched this plugin off"
    )
    assert launch_refusal(PluginLaunch.ADMINS, {}, MEMBER) == (
        "an admin has limited this plugin to admins"
    )
    assert launch_refusal(PluginLaunch.EVERYONE, {}, MEMBER) is None
    empty = {"lead": PluginPick(None, None, None)}
    assert launch_refusal(PluginLaunch.EVERYONE, empty, MEMBER) == (
        "choose your own CLI, model and credential in Settings, Plugins"
    )
    assert launch_refusal(PluginLaunch.ADMINS, empty, ADMIN) == (
        "an admin has not chosen this plugin's CLI, model and credential"
    )
    assert launch_refusal(PluginLaunch.EVERYONE, complete, MEMBER) is None


def test_an_incomplete_pick_is_the_savers_or_the_admins_to_finish() -> None:
    """Under everyone a missing field is the caller's to choose; under an admin switch
    it is the admin's setup, and the switch still answers first."""
    empty = {"lead": PluginPick(None, None, None)}

    assert _refusal(PluginLaunch.EVERYONE, empty, MEMBER) == "not_picked"
    assert _refusal(PluginLaunch.ADMINS, empty, ADMIN) == "not_set_up"
    assert _refusal(PluginLaunch.OFF, empty, ADMIN) == "off"
    assert _refusal(PluginLaunch.EVERYONE, {"lead": _pick()}, MEMBER) is None


def test_a_pick_naming_a_cli_must_bring_its_own_credential() -> None:
    """An own pick that names no credential would run on the owner's key, so saving it
    is refused; naming no CLI saves as the inherited pick."""
    refuse_keyless_own_picks([_pick(), PluginPick(None, None, None)])
    with pytest.raises(
        PluginRunRefused, match="never run on the owner's keys"
    ) as refused:
        refuse_keyless_own_picks([PluginPick("claude", "m", None)])
    assert refused.value.code == "own_credential_required"
    assert str(refused.value) == NO_OWN_CREDENTIAL


def test_an_own_pick_exists_only_where_everyone_may_launch() -> None:
    """A card open to everyone takes the caller's own pick; off and admins-only say
    why they do not, with the code its control repairs by."""
    assert own_pick_refused(PluginLaunch.EVERYONE) is None
    refused = own_pick_refused(PluginLaunch.OFF)
    assert refused is not None and refused.code == "off"
    limited = own_pick_refused(PluginLaunch.ADMINS)
    assert limited is not None and limited.code == "admins_only"


def test_the_cli_effort_is_a_saved_option_or_none() -> None:
    """A saved pick says its effort as text; no options, no effort, or an empty one
    names none."""
    assert _effort({"reasoning_effort": "high"}) == "high"
    assert _effort({"reasoning_effort": 3}) == "3"
    assert _effort({}) is None
    assert _effort(None) is None
    assert _effort({"reasoning_effort": ""}) is None


def test_a_plugin_launch_reads_its_saved_switch_before_its_default() -> None:
    """A saved row's switch stands; a never-saved chat plugin or external plugin starts
    limited to admins, and an ordinary one open to everyone."""
    saved = SimpleNamespace(launch=PluginLaunch.EVERYONE)

    assert plugin_launch(_plugin(conversational=True), saved) == PluginLaunch.EVERYONE
    assert plugin_launch(_plugin(conversational=True), None) == PluginLaunch.ADMINS
    assert plugin_launch(_plugin(external=True), None) == PluginLaunch.ADMINS
    assert plugin_launch(_plugin(), None) == PluginLaunch.EVERYONE


def test_an_external_plugin_offers_no_open_switch() -> None:
    """An external plugin hands its pick to a runner as its admin, so its card offers
    admins-only and off; an in-app plugin offers all three."""
    assert launch_levels(_plugin(external=True)) == (
        PluginLaunch.ADMINS,
        PluginLaunch.OFF,
    )
    assert launch_levels(_plugin()) == (
        PluginLaunch.EVERYONE,
        PluginLaunch.ADMINS,
        PluginLaunch.OFF,
    )


def test_a_round_needs_a_contributor_while_other_targets_do_not() -> None:
    """A round's report lands on a leaderboard, so only an admin or contributor may
    launch it; other targets launch for any caller."""
    observer = Principal(user_id="lab", role=Role.LAB)
    assert plugin_runs._round_forbidden(AnalysisTarget.ROUND, observer) is True
    assert plugin_runs._round_forbidden(AnalysisTarget.ROUND, ADMIN) is False
    assert plugin_runs._round_forbidden(AnalysisTarget.ROUND, MEMBER) is False
    assert plugin_runs._round_forbidden(AnalysisTarget.JOBS, observer) is False


def test_a_role_admits_only_a_pinned_cli_the_plugin_allows(monkeypatch) -> None:
    """A named CLI must be pinned and listed for the role; no CLI, or a role with no
    listed harnesses, admits anything."""
    found = _plugin(roles=[SimpleNamespace(name="review", harnesses=("alpha", "beta"))])
    pinned = {
        "alpha": SimpleNamespace(name="alpha"),
        "beta": None,
        "gamma": SimpleNamespace(name="gamma"),
    }
    monkeypatch.setattr(plugin_runs, "pinned_cli", pinned.get)

    _check_role(found, "review", None)
    _check_role(found, "other", "gamma")
    _check_role(found, "review", "alpha")
    with pytest.raises(PluginRunRefused, match="gamma cannot take the review role"):
        _check_role(found, "review", "gamma")
    with pytest.raises(PluginRunRefused, match="beta cannot take the review role"):
        _check_role(found, "review", "beta")
    no_harnesses = _plugin(roles=[SimpleNamespace(name="review", harnesses=())])
    _check_role(no_harnesses, "review", "gamma")


def test_a_sign_in_must_be_its_own_providers_and_an_api_key_routes(
    monkeypatch,
) -> None:
    """None runs; a sign-in runs only on its CLI's own provider and kinds; an API key
    is admitted only when the gateway has a route for it."""
    provider = SimpleNamespace(
        credential_provider="anthropic",
        credential_kinds=(CredentialKind.OAUTH_SUBSCRIPTION,),
    )
    monkeypatch.setattr(plugin_runs, "provider_for_harness", lambda agent: provider)

    def credential(kind, provider_name):
        """A stored credential of one kind at one provider."""
        return SimpleNamespace(kind=kind, provider=provider_name)

    check_pick_credential("claude", None)
    check_pick_credential(
        "claude", credential(CredentialKind.OAUTH_SUBSCRIPTION, "anthropic")
    )
    strict = SimpleNamespace(credential_provider="anthropic", credential_kinds=())
    monkeypatch.setattr(plugin_runs, "provider_for_harness", lambda agent: strict)
    with pytest.raises(PluginRunRefused, match="own provider's sign-in"):
        check_pick_credential(
            "claude", credential(CredentialKind.OAUTH_SUBSCRIPTION, "anthropic")
        )
    monkeypatch.setattr(plugin_runs, "provider_for_harness", lambda agent: provider)
    with pytest.raises(PluginRunRefused, match="own provider's sign-in"):
        check_pick_credential(
            "claude", credential(CredentialKind.OAUTH_SUBSCRIPTION, "openai")
        )
    monkeypatch.setattr(plugin_runs, "provider_for_harness", lambda agent: None)
    with pytest.raises(PluginRunRefused, match="own provider's sign-in"):
        check_pick_credential(
            "claude", credential(CredentialKind.OAUTH_SUBSCRIPTION, "anthropic")
        )
    with pytest.raises(PluginRunRefused, match="own provider's sign-in"):
        check_pick_credential(
            "claude", credential(CredentialKind.ADMIN_KEY, "anthropic")
        )

    monkeypatch.setattr(
        plugin_runs, "own_key_gateway_pair", lambda agent, name: (None, None)
    )
    with pytest.raises(PluginRunRefused, match="has no API-key gateway route"):
        check_pick_credential(
            "claude", credential(CredentialKind.API_KEY, "openrouter")
        )


def test_an_api_key_routes_only_when_the_upstream_and_channel_both_exist(
    monkeypatch,
) -> None:
    """A key is admitted with its upstream row and the CLI's channel; a missing one is
    refused naming the CLI's sign-in or the provider the gateway cannot call."""
    credential = SimpleNamespace(kind=CredentialKind.API_KEY, provider="openrouter")
    row = SimpleNamespace(upstream=SimpleNamespace(litellm_provider="openrouter"))

    monkeypatch.setattr(
        plugin_runs, "own_key_gateway_pair", lambda agent, name: (None, None)
    )
    with pytest.raises(PluginRunRefused, match="takes a sign-in only"):
        check_pick_credential("claude", credential)

    monkeypatch.setattr(
        plugin_runs, "own_key_gateway_pair", lambda agent, name: (None, object())
    )
    monkeypatch.setattr(plugin_runs, "provider_display_name", lambda name: "OpenRouter")
    with pytest.raises(PluginRunRefused, match="cannot call OpenRouter API keys"):
        check_pick_credential("claude", credential)

    monkeypatch.setattr(
        plugin_runs, "own_key_gateway_pair", lambda agent, name: (row, object())
    )
    check_pick_credential("claude", credential)


def test_a_pick_goes_through_the_gateway_only_off_its_own_provider(
    monkeypatch,
) -> None:
    """An API key from another provider is a gateway route; the CLI's own provider key
    and every sign-in are plain routes, and no credential is none."""
    provider = SimpleNamespace(credential_provider="anthropic")
    monkeypatch.setattr(plugin_runs, "provider_for_harness", lambda agent: provider)

    def credential(kind, provider_name):
        """A stored credential of one kind at one provider."""
        return SimpleNamespace(kind=kind, provider=provider_name)

    assert picks_through_gateway("claude", None) is False
    assert (
        picks_through_gateway(
            "claude", credential(CredentialKind.OAUTH_SUBSCRIPTION, "x")
        )
        is False
    )
    assert (
        picks_through_gateway(
            "claude", credential(CredentialKind.API_KEY, "openrouter")
        )
        is True
    )
    assert (
        picks_through_gateway("claude", credential(CredentialKind.API_KEY, "anthropic"))
        is False
    )
    assert (
        picks_through_gateway(None, credential(CredentialKind.API_KEY, "openrouter"))
        is True
    )


def test_an_own_key_pick_uses_the_catalogs_name_and_keeps_another(monkeypatch) -> None:
    """A sign-in or a key without an own-key row keeps the saved pick; a key with one
    stores the catalog's name and serves the CLI its own id."""
    sign_in = SimpleNamespace(
        kind=CredentialKind.OAUTH_SUBSCRIPTION, provider="anthropic"
    )
    api_key = SimpleNamespace(kind=CredentialKind.API_KEY, provider="openrouter")

    assert picked_model("model", None, sign_in) == plugin_runs.PickedModel(
        "model", "model", None
    )
    assert picked_model("model", "picked", sign_in) == plugin_runs.PickedModel(
        "model", "picked", "picked"
    )
    monkeypatch.setattr(plugin_runs, "gateway_provider", lambda credential: None)
    assert picked_model("model", None, api_key) == plugin_runs.PickedModel(
        "model", "model", None
    )
    assert picked_model("model", "picked", api_key) == plugin_runs.PickedModel(
        "model", "picked", "picked"
    )

    own_key = SimpleNamespace(harbor_model_prefix="bridge")
    monkeypatch.setattr(plugin_runs, "gateway_provider", lambda credential: own_key)
    monkeypatch.setattr(
        plugin_runs, "own_key_model", lambda row, name: f"bridge/{name}-v2"
    )
    assert picked_model("model", None, api_key) == plugin_runs.PickedModel(
        "bridge/model-v2", "model-v2", "model-v2"
    )
    monkeypatch.setattr(plugin_runs, "own_key_model", lambda row, name: None)
    assert picked_model("model", "picked", api_key) == plugin_runs.PickedModel(
        "model", "picked", "picked"
    )


def test_load_refuses_a_deployment_with_no_plugins_and_a_bad_folder(
    monkeypatch,
) -> None:
    """No plugin root is its own refusal; a folder the loader rejects and the one it
    accepts both keep its code."""
    from ge_core.run_plugins import PluginManifestError

    monkeypatch.setattr(plugin_runs, "plugins_root", lambda: None)
    with pytest.raises(PluginRunRefused, match="ships no plugins") as none:
        plugin_runs.load("review")
    assert none.value.code == "unknown_plugin"

    monkeypatch.setattr(plugin_runs, "plugins_root", lambda: "/plugins")

    def broken(name, root):
        """The loader's refusal for a bad folder."""
        raise PluginManifestError("review: no manifest")

    monkeypatch.setattr(plugin_runs, "plugin", broken)
    with pytest.raises(PluginRunRefused, match="no manifest") as bad:
        plugin_runs.load("review")
    assert bad.value.code == "unknown_plugin"

    sentinel = object()
    monkeypatch.setattr(plugin_runs, "plugin", lambda name, root: sentinel)
    assert plugin_runs.load("review") is sentinel


async def test_a_missing_pick_credential_is_the_savers_or_the_admins(
    monkeypatch,
) -> None:
    """No credential is the caller's pick under everyone and the admin's setup under an
    admin switch; an inactive owner hears whose credential to replace."""

    async def active(*_user_ids):
        """Every account still resolves."""
        return True

    async def inactive(*_user_ids):
        """An account behind the credential no longer resolves."""
        return False

    monkeypatch.setattr(plugin_runs, "parties_active", active)
    assert (
        await plugin_runs.pick_credential_refusal(None, PluginLaunch.EVERYONE, None)
        == "choose your own CLI, model and credential in Settings, Plugins"
    )
    assert (
        await plugin_runs.pick_credential_refusal(None, PluginLaunch.ADMINS, None)
        == "an admin has not chosen this plugin's CLI, model and credential"
    )
    assert (
        await plugin_runs.pick_credential_refusal(
            None, PluginLaunch.EVERYONE, SimpleNamespace(user_id="u")
        )
        is None
    )

    monkeypatch.setattr(plugin_runs, "parties_active", inactive)
    assert await plugin_runs.pick_credential_refusal(
        None, PluginLaunch.EVERYONE, SimpleNamespace(user_id="u")
    ) == (
        "your credential for this plugin is not usable; replace it in Settings, Plugins"
    )
    assert (
        await plugin_runs.pick_credential_refusal(
            None, PluginLaunch.ADMINS, SimpleNamespace(user_id="u")
        )
        == "the analysis credential is not usable; an admin must replace it"
    )


async def test_parties_are_active_only_when_every_account_resolves(monkeypatch) -> None:
    """A missing id or an account that no longer resolves makes the party inactive."""

    async def resolved(_session, user_id):
        """Every named account except the removed one resolves."""
        return None if user_id == "gone" else object()

    monkeypatch.setattr(
        plugin_runs.DatabasePrincipalRepository, "read_principal", resolved
    )
    assert await plugin_runs.parties_active(None, "a", "b") is True
    assert await plugin_runs.parties_active(None, "a", None) is False
    assert await plugin_runs.parties_active(None, "a", "gone") is False


async def test_an_override_must_belong_to_the_credentials_owner() -> None:
    """No overlay keeps the run; an overlay and credential with different owners are
    refused in one sentence a caller can act on."""
    session = AsyncMock()
    owner = SimpleNamespace(owner_id="owner")

    session.get.side_effect = [None, SimpleNamespace(user_id="owner")]
    assert await plugin_runs._override_credential_refusal(session, None, "c") is None
    session.get.side_effect = [owner, SimpleNamespace(user_id="owner")]
    assert await plugin_runs._override_credential_refusal(session, "o", "c") is None
    session.get.side_effect = [
        SimpleNamespace(owner_id="other"),
        SimpleNamespace(user_id="owner"),
    ]
    assert await plugin_runs._override_credential_refusal(session, "o", "c") == (
        "private plugin overrides must belong to the credential owner"
    )
    session.get.side_effect = [owner, None]
    assert await plugin_runs._override_credential_refusal(session, "o", "c") == (
        "private plugin overrides must belong to the credential owner"
    )


async def test_launch_options_carry_the_plugins_targets_and_its_refusal(
    monkeypatch,
) -> None:
    """A launch form lists the plugin's name, version and targets, and says why it
    refuses with the switch or the caller's own pick."""

    async def picks(*_args, **_kwargs):
        """A complete pick the caller has saved."""
        return {"lead": _pick()}

    found = _plugin(targets=("analysis", "round"))
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    monkeypatch.setattr(plugin_runs, "launch_picks", picks)
    session = AsyncMock()
    session.get.return_value = None
    options = await plugin_runs.launch_options(session, MEMBER, "review")
    assert (options.plugin, options.version, options.targets, options.refusal) == (
        "review",
        "1.0.0",
        ("analysis", "round"),
        None,
    )

    async def empty(*_args, **_kwargs):
        """A pick the caller has not finished."""
        return {"lead": PluginPick(None, None, None)}

    monkeypatch.setattr(plugin_runs, "launch_picks", empty)
    refused = await plugin_runs.launch_options(session, MEMBER, "review")
    assert refused.refusal == "not_picked"


def test_a_settings_row_becomes_a_pick_and_a_missing_row_an_empty_one() -> None:
    """A saved row's CLI, model, credential, options and picked name become the pick;
    no row is the empty pick."""
    assert plugin_runs.pick_of(None) == PluginPick(None, None, None)
    row = SimpleNamespace(
        agent="claude",
        model="m",
        credential_id="credential",
        agent_options={"reasoning_effort": "high"},
        picked_model="m-v2",
    )
    assert plugin_runs.pick_of(row) == PluginPick(
        "claude", "m", "credential", {"reasoning_effort": "high"}, "m-v2"
    )


async def test_saved_picks_read_each_role_in_manifest_order() -> None:
    """A plugin with roles answers one pick per role in manifest order, an unsaved role
    empty; a plugin without roles reads its one settings row."""
    found = _plugin(
        roles=(
            SimpleNamespace(name="lead", harnesses=("claude",)),
            SimpleNamespace(name="judge", harnesses=("codex",)),
        )
    )
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(
            role="judge",
            agent="codex",
            model="m",
            credential_id="c",
            agent_options={},
            picked_model=None,
        )
    ]
    assert await plugin_runs.saved_picks(session, found, None) == {
        "lead": PluginPick(None, None, None),
        "judge": PluginPick("codex", "m", "c"),
    }

    row = SimpleNamespace(
        agent="claude",
        model="m",
        credential_id="c",
        agent_options={},
        picked_model=None,
    )
    plain = AsyncMock()
    assert await plugin_runs.saved_picks(plain, _plugin(), row) == {
        plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c")
    }


async def test_own_picks_group_by_plugin_and_role() -> None:
    """A caller's saved own picks are keyed by plugin and then role."""
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(plugin="a", role="lead"),
        SimpleNamespace(plugin="a", role="judge"),
        SimpleNamespace(plugin="b", role="lead"),
    ]

    grouped = await plugin_runs.own_plugin_picks(session, "user", ["a", "b", "c"])

    assert {name: sorted(roles) for name, roles in grouped.items()} == {
        "a": ["judge", "lead"],
        "b": ["lead"],
        "c": [],
    }


async def test_launch_picks_are_the_callers_own_only_under_everyone(
    monkeypatch,
) -> None:
    """A card open to everyone runs the caller's own picks; another switch runs the
    card's saved picks."""

    async def saved(*_args, **_kwargs):
        """The card's saved picks."""
        return {"lead": _pick()}

    async def own(*_args, **_kwargs):
        """The caller's own saved picks."""
        return {"review": {"lead": _own_row("lead")}}

    monkeypatch.setattr(plugin_runs, "saved_picks", saved)
    monkeypatch.setattr(plugin_runs, "own_plugin_picks", own)
    found = _plugin()

    everyone = await plugin_runs.launch_picks(AsyncMock(), found, None, MEMBER)
    assert everyone == {
        "lead": PluginPick(
            "claude", "m", "credential", {"reasoning_effort": "high"}, "m-v2"
        )
    }
    admins = await plugin_runs.launch_picks(
        AsyncMock(), found, SimpleNamespace(launch=PluginLaunch.ADMINS), MEMBER
    )
    assert admins == {"lead": PluginPick("claude", "m", "credential")}


def _own_row(role: str):
    """A caller's own saved pick row for *role*."""
    return SimpleNamespace(
        plugin="review",
        role=role,
        agent="claude",
        model="m",
        credential_id="credential",
        agent_options={"reasoning_effort": "high"},
        picked_model="m-v2",
    )


async def test_analysis_picks_take_the_first_role_from_the_analysis_row() -> None:
    """The first role's frozen pick is the analysis row's own columns; every later
    role's is its role-pick row."""
    found = _plugin(
        roles=(
            SimpleNamespace(name="lead", harnesses=("claude",)),
            SimpleNamespace(name="judge", harnesses=("codex",)),
        )
    )
    analysis = SimpleNamespace(
        analysis_id="a",
        agent="claude",
        model="m1",
        picked_model="m1-v2",
        effort="high",
        credential_id="c1",
    )
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(
            role="judge",
            agent="codex",
            model="m2",
            picked_model=None,
            effort=None,
            credential_id="c2",
        )
    ]

    picks = await plugin_runs.analysis_picks(session, analysis, found)

    assert picks["lead"] == plugin_runs.FrozenPick(
        "claude", "m1", "m1-v2", "high", "c1"
    )
    assert picks["judge"] == plugin_runs.FrozenPick("codex", "m2", None, None, "c2")


def test_a_cli_that_cannot_run_plugins_is_refused_by_name(monkeypatch) -> None:
    """A CLI outside the plugin runtime is refused naming those that are in it; no CLI
    asks for no route."""
    monkeypatch.setattr(plugin_runs, "plugin_clis", lambda **_: ("claude", "codex"))
    plugin_runs._check_route(None, None, skill_files=())
    plugin_runs._check_route("claude", None, skill_files=())
    with pytest.raises(PluginRunRefused, match="cannot run plugins yet; choose claude"):
        plugin_runs._check_route("cursor", None, skill_files=())


@pytest.mark.parametrize("harness", ["opencode", "pi"])
def test_a_cli_only_a_runner_installs_is_admitted_for_an_external_plugin_alone(
    harness: str,
) -> None:
    """The app's images hold neither CLI, so a plugin the app runs refuses them."""
    plugin_runs._check_route(harness, None, skill_files=(), external=True)
    with pytest.raises(PluginRunRefused, match="cannot run plugins yet"):
        plugin_runs._check_route(harness, None, skill_files=())


@pytest.mark.parametrize("kind", [CredentialKind.API_KEY, CredentialKind.API_PROXY])
@pytest.mark.parametrize(
    ("harness", "config"),
    [
        ("opencode", ".config/opencode/opencode.json"),
        ("pi", ".pi/agent/models.json"),
    ],
)
async def test_opencode_and_pi_are_ordered_on_a_key_or_a_proxy(
    monkeypatch, harness, config, kind
) -> None:
    """The order writes the CLI's model config at the credential's address, and the
    secret itself is never in that file."""
    credential = SimpleNamespace(
        kind=kind,
        provider=CredentialProvider.OPENAI,
        user_id=ADMIN.user_id,
        label="work",
        proxy_models=["gpt-6-luna"],
        proxy_url="https://proxy.example",
        tailnet_id=None,
        secret_ref="vault/cli",
    )
    found = _plugin(
        external=True,
        name="open-code-review",
        roles=[SimpleNamespace(name="reviewer", harnesses=("codex", harness))],
    )
    monkeypatch.setattr(
        plugin_runs, "read_credential", AsyncMock(return_value=credential)
    )
    monkeypatch.setattr(plugin_runs, "published_skill_files", lambda found: ())
    pick = PluginPick(
        harness, "openai/gpt-6-luna", "credential", {"reasoning_effort": "xhigh"}
    )
    session = AsyncMock()
    given = await plugin_runs._checked_picks(
        session, ADMIN, found, PluginPick(None, None, None), {"reviewer": pick}
    )
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    monkeypatch.setattr(plugin_runs, "saved_picks", AsyncMock(return_value=given))
    monkeypatch.setattr(
        plugin_runs,
        "credential_health",
        lambda row: next(iter(plugin_runs.RUNNABLE_HEALTH)),
    )
    session.get.side_effect = [SimpleNamespace(launch=PluginLaunch.ADMINS), credential]
    monkeypatch.setattr(
        plugin_runs,
        "read_current_secret",
        AsyncMock(return_value=("vault/cli", "client-secret")),
    )

    order = await plugin_runs.external_order(
        session,
        AsyncMock(),
        ADMIN,
        "open-code-review",
        gateway_base_url="https://gateway.example",
    )

    proxied = kind is CredentialKind.API_PROXY
    assert (order.harness, order.model, order.effort) == (
        harness,
        "gpt-6-luna",
        "xhigh",
    )
    assert order.key_env == (None if proxied else "OPENAI_API_KEY")
    assert order.env.get("OPENAI_API_KEY") == ("client-secret" if proxied else None)
    assert set(order.files) == {config}
    written = json.loads(order.files[config])
    provider = (written.get("provider") or written["providers"])["ge-gateway"]
    address = "https://proxy.example" if proxied else "https://gateway.example/k/work"
    base_url = provider.get("baseUrl") or provider["options"]["baseURL"]
    assert base_url == f"{address}{'' if proxied else '/gpt-6-luna'}/v1"
    assert "gpt-6-luna" in json.dumps(provider["models"])
    assert "client-secret" not in order.files[config]


async def test_each_role_pick_is_checked_against_its_role_and_credential(
    monkeypatch,
) -> None:
    """An unknown role and a role-by-role plugin's one pick are refused; every known
    role's pick is checked for its credential and harness and returned."""
    found = _plugin(roles=(SimpleNamespace(name="lead", harnesses=("claude",)),))
    credential = SimpleNamespace(
        kind=CredentialKind.OAUTH_SUBSCRIPTION, provider="anthropic"
    )
    reads: list[tuple[str, str]] = []
    checked = []

    async def read(_session, *, credential_id, user_id):
        """The caller's own credential, recorded with who asked for it."""
        reads.append((credential_id, user_id))
        return credential

    monkeypatch.setattr(plugin_runs, "read_credential", read)
    monkeypatch.setattr(
        plugin_runs,
        "_check_route",
        lambda agent, found_credential, **_: checked.append(
            ("route", agent, found_credential)
        ),
    )
    monkeypatch.setattr(
        plugin_runs, "_check_role", lambda *args: checked.append(("role", *args))
    )
    session = AsyncMock()

    with pytest.raises(PluginRunRefused, match="has no role judge"):
        await plugin_runs._checked_picks(
            session,
            MEMBER,
            found,
            PluginPick(None, None, None),
            {"judge": _pick()},
        )
    with pytest.raises(PluginRunRefused, match="picked role by role"):
        await plugin_runs._checked_picks(session, MEMBER, found, _pick(), None)

    given = await plugin_runs._checked_picks(
        session, MEMBER, found, PluginPick(None, None, None), {"lead": _pick()}
    )
    assert given == {"lead": _pick()}
    assert reads == [("credential", MEMBER.user_id)]
    assert checked == [
        ("route", "claude", credential),
        ("role", found, "lead", "claude"),
    ]


async def test_a_pick_is_written_onto_its_settings_row() -> None:
    """The five fields a pick carries land on the row (CLI, model, credential, options,
    picker's model name) with its key's route flag."""
    from ge_api.db.tables import PluginSettings

    row = PluginSettings(plugin="review")
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(
        kind=CredentialKind.API_KEY, provider="openrouter"
    )
    await plugin_runs._write_pick(
        session,
        row,
        PluginPick("codex", "m2", "credential", {"reasoning_effort": "high"}, "m2-v2"),
    )
    assert (row.agent, row.model, row.credential_id) == (
        "codex",
        "m2",
        "credential",
    )
    assert (row.agent_options, row.picked_model) == (
        {"reasoning_effort": "high"},
        "m2-v2",
    )
    assert row.via_gateway is True


async def test_every_role_gets_an_own_pick_row_even_when_unset() -> None:
    """A save writes one own-pick row per role of the plugin, an unset role empty."""
    found = _plugin(
        roles=(
            SimpleNamespace(name="lead", harnesses=("claude",)),
            SimpleNamespace(name="judge", harnesses=("codex",)),
        )
    )
    session = AsyncMock()

    await plugin_runs._write_own_picks(
        session,
        "user",
        found,
        {
            "lead": PluginPick(
                "claude", "m", "credential", {"reasoning_effort": "high"}, "m-v2"
            )
        },
    )

    assert session.execute.await_count == 2
    params = [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
    ]
    assert [
        (
            item["role"],
            item["agent"],
            item["model"],
            item["credential_id"],
            item["agent_options"],
            item["picked_model"],
        )
        for item in params
    ] == [
        ("lead", "claude", "m", "credential", {"reasoning_effort": "high"}, "m-v2"),
        ("judge", None, None, None, {}, None),
    ]


@pytest.mark.parametrize("name", ["code-review", "open-code-review"])
async def test_external_proxy_pick_and_order(monkeypatch, name) -> None:
    """Both review cards keep the effort and give the runner its direct CLI route."""
    credential = SimpleNamespace(
        kind=CredentialKind.API_PROXY,
        provider=CredentialProvider.OPENAI,
        user_id=ADMIN.user_id,
        label="work",
        proxy_models=["gpt-6-luna"],
        proxy_url="https://proxy.example",
        tailnet_id=None,
        secret_ref="vault/cli",
    )
    found = _plugin(
        external=True,
        name=name,
        roles=[SimpleNamespace(name="reviewer", harnesses=("codex",))],
    )
    monkeypatch.setattr(
        plugin_runs, "read_credential", AsyncMock(return_value=credential)
    )
    monkeypatch.setattr(plugin_runs, "published_skill_files", lambda found: ())
    pick = PluginPick(
        "codex", "openai/gpt-6-luna", "credential", {"reasoning_effort": "xhigh"}
    )
    session = AsyncMock()
    given = await plugin_runs._checked_picks(
        session, ADMIN, found, PluginPick(None, None, None), {"reviewer": pick}
    )
    assert given["reviewer"].credential_id == "credential"
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    monkeypatch.setattr(plugin_runs, "saved_picks", AsyncMock(return_value=given))
    monkeypatch.setattr(
        plugin_runs,
        "credential_health",
        lambda row: next(iter(plugin_runs.RUNNABLE_HEALTH)),
    )
    session.get.side_effect = [SimpleNamespace(launch=PluginLaunch.ADMINS), credential]
    store = AsyncMock()
    monkeypatch.setattr(
        plugin_runs,
        "read_current_secret",
        AsyncMock(return_value=("vault/cli", "client-secret")),
    )
    order = await plugin_runs.external_order(
        session, store, ADMIN, name, gateway_base_url=None
    )
    assert (order.model, order.effort, order.key_env) == (
        "gpt-6-luna",
        "xhigh",
        None,
    )
    assert order.env["OPENAI_API_KEY"] == "client-secret"
    assert "https://proxy.example/v1" in order.files[".codex/config.toml"]
    store.get.assert_not_awaited()
