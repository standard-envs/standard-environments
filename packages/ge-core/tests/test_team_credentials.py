"""Offline hosted team choices using account, key and proxy listings."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from ge_cli_core.team import SeatCredential, SeatTarget, TeamJudge
from ge_core.harbor import provider_support as support
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)

SEAT = UUID(int=1)
JUDGE = UUID(int=2)
KEY = CredentialKind.API_KEY
LOGIN = CredentialKind.OAUTH_SUBSCRIPTION
PROXY = CredentialKind.API_PROXY


def _funding(provider, kind, route, model, tiers=(), *, release=None, judge=False):
    """Give one role a listing scoped to its own selected credential."""
    key = JUDGE if judge else SEAT
    source = CredentialProvider(provider)
    item = CatalogModel(
        model,
        f"{provider}/{model}",
        model,
        provider=provider if release is None else None,
        efforts=tiers,
        default_effort=tiers[0] if tiers and provider != "antigravity" else None,
    )
    catalog = ModelCatalog(
        source,
        key,
        "stored",
        CatalogFreshness.FRESH,
        (item,),
        datetime(2026, 12, 22, tzinfo=UTC),
        None,
        None,
        provider_total=1,
        listed_release=release,
    )
    return support.TeamCredential(
        key,
        CredentialRole.JUDGE if judge else CredentialRole.AGENT,
        source,
        kind,
        route,
        catalog,
        {
            "openai": "responses",
            "anthropic": "messages",
            "antigravity": "openai",
            "xai": "chat_completions",
            "deepseek": "chat_completions",
        }.get(provider)
        if kind is PROXY
        else None,
    )


def _seat(cli, model, version, funding, effort=None):
    """Keep the authored seat and choose a credential without replacing its command."""
    return support.resolve_team_seat(
        {"name": "lead", "cli": cli, "model": model, "reasoning": effort},
        SeatCredential(credential_id=SEAT),
        version=version,
        credential=funding,
    )


@pytest.mark.parametrize(
    "cli,version,provider,kind,route,model,tiers,effort,harness,wire,args",
    [
        (
            "claude",
            "2.1.348",
            "anthropic",
            KEY,
            "native",
            "claude-opus-5-5",
            (),
            "high",
            "claude-code",
            "messages",
            ("--effort", "high"),
        ),
        (
            "claude",
            "2.1.348",
            "anthropic",
            PROXY,
            "proxy",
            "claude-opus-5-5",
            ("medium", "high"),
            "high",
            "claude-code",
            "messages",
            ("--effort", "high"),
        ),
        (
            "claude-code",
            "2.1.348",
            "anthropic",
            LOGIN,
            "login",
            "claude-opus-5-5",
            (),
            None,
            "claude-code",
            "messages",
            (),
        ),
        (
            "codex",
            "0.178.0",
            "openai",
            LOGIN,
            "login",
            "gpt-5.6-sol",
            ("medium", "high"),
            "high",
            "codex",
            "responses",
            ("-c", "model_reasoning_effort=high"),
        ),
        (
            "agy",
            "1.4.2",
            "antigravity",
            LOGIN,
            "login",
            "gemini-3.8-flash",
            ("low", "high"),
            "high",
            "antigravity-cli",
            "antigravity",
            ("--effort", "high"),
        ),
        (
            "cursor-agent",
            "2.0.21",
            "xai",
            LOGIN,
            "login",
            "grok-4.7",
            ("high", "max"),
            "max",
            "grok-build",
            "responses",
            ("--reasoning-effort", "max"),
        ),
        (
            "grok-build",
            "2.0.21",
            "xai",
            PROXY,
            "proxy",
            "grok-4.7",
            ("high",),
            "high",
            "grok-build",
            "chat_completions",
            ("--reasoning-effort", "high"),
        ),
        (
            "pi",
            "1.10.0",
            "deepseek",
            PROXY,
            "proxy",
            "deepseek-flash",
            ("high", "max"),
            "max",
            "pi",
            "chat_completions",
            ("--thinking", "max"),
        ),
    ],
)
def test_explicit_cli_options(
    cli, version, provider, kind, route, model, tiers, effort, harness, wire, args
):
    """Choose the correct executable, transport and flag for the selected account."""
    release = version if cli in ("codex", "agy") else None
    funding = _funding(provider, kind, route, model, tiers, release=release)
    choice = _seat(cli, model, version, funding, effort)
    assert (choice.harness, choice.version, choice.protocol) == (harness, version, wire)
    assert (choice.model, choice.effort, choice.effort_args) == (model, effort, args)
    assert choice.credential_id == SEAT and choice.route == route


def test_distinguish_native_gemini_from_aggregated_agy_tiers():
    """Keep Gemini's native ID intact and split a folded login alias only once."""
    slug = "gemini-3.8-flash-high"
    google = _funding("google", KEY, "gemini", slug)
    native = _seat("agy", "gemini-api://" + slug, "1.4.2", google)
    assert (native.protocol, native.model, native.effort_args) == ("gemini", slug, ())
    versioned = replace(google.catalog, listed_release="1.4.2")
    with pytest.raises(ValueError, match="version"):
        _seat(
            "agy", "gemini-api://" + slug, "1.4.2", replace(google, catalog=versioned)
        )
    login = _funding(
        "antigravity",
        LOGIN,
        "login",
        "gemini-3.8-flash",
        ("low", "high"),
        release="1.4.2",
    )
    folded = _seat("agy", slug, "1.4.2", login)
    assert (folded.model, folded.effort) == ("gemini-3.8-flash", "high")
    unversioned = replace(login.catalog, listed_release=None)
    with pytest.raises(ValueError, match="version"):
        _seat("agy", slug, "1.4.2", replace(login, catalog=unversioned))
    with pytest.raises(ValueError, match="effort"):
        _seat("agy", slug, "1.4.2", login, "low")
    with pytest.raises(ValueError, match="Gemini"):
        _seat("agy", "gemini-api://" + slug, "1.4.2", login)


def test_grok_alias_selects_the_exact_tier():
    """An embedded level selects the same base and flag as a separate input."""
    login = _funding("xai", LOGIN, "login", "grok-4.7", ("high", "max"))
    choice = _seat("cursor-agent", "grok-4.7-{reasoning}", "2.0.21", login, "max")
    assert choice.model == "grok-4.7"
    assert choice.effort_args == ("--reasoning-effort", "max")


def test_gateway_replacement_keeps_the_exact_model_and_effort():
    """A catalog replacement drops the original model, command and CLI."""
    key = _funding("deepseek", KEY, "byok", "deepseek-flash", ("high", "max"))
    target = SeatTarget(
        harness="pi",
        provider_model_id="deepseek/deepseek-flash",
        credential_id=SEAT,
        gateway="litellm",
        options={"reasoning_effort": "max"},
    )
    choice = support.resolve_team_seat(
        {"cli": "claude", "model": "old", "command": "old {model}"},
        target,
        version="1.10.0",
        credential=key,
    )
    assert choice is not None and choice.channel is not None
    assert choice.model == "deepseek/deepseek-flash"
    assert choice.effort_args == ("--thinking", "max")
    assert choice.channel.agent_kwargs == {"model_api": "openai-completions"}


@pytest.mark.parametrize("version", [None, "", "latest", "*", "0.178.1", "0.178"])
def test_unknown_executable_release(version):
    """Even a valid model cannot authorize an unreviewed binary."""
    key = _funding("openai", KEY, "native", "gpt-5.6-sol", release="0.178.0")
    with pytest.raises(ValueError, match="version"):
        _seat("codex", "gpt-5.6-sol", version, key)


@pytest.mark.parametrize(
    "change",
    [
        {"credential_id": JUDGE},
        {"role": CredentialRole.JUDGE},
        {"provider": CredentialProvider.ANTHROPIC},
        {"kind": LOGIN},
        {"kind": CredentialKind.ADMIN_KEY},
        {"route": "proxy"},
        {"route": "unknown"},
    ],
)
def test_incompatible_seat_credential(change):
    """A seat cannot use a judge grant or silently change payment mode."""
    key = _funding("openai", KEY, "native", "gpt-5.6-sol", release="0.178.0")
    with pytest.raises(ValueError):
        _seat("codex", "gpt-5.6-sol", "0.178.0", replace(key, **change))


@pytest.mark.parametrize(
    "change",
    [
        {"credential_id": JUDGE},
        {"provider": CredentialProvider.ANTHROPIC},
        {"freshness": CatalogFreshness.STALE},
        {"listed_release": "0.177.0"},
        {"listed_release": None},
        {"models": ()},
    ],
)
def test_catalog_cannot_be_swapped_or_assumed(change):
    """The exact selected credential and release must offer the model."""
    key = _funding("openai", KEY, "native", "gpt-5.6-sol", release="0.178.0")
    with pytest.raises(ValueError):
        _seat(
            "codex",
            "gpt-5.6-sol",
            "0.178.0",
            replace(key, catalog=replace(key.catalog, **change)),
        )


@pytest.mark.parametrize("catalog_id", [None, JUDGE])
def test_login_requires_the_selected_credential_id(catalog_id):
    """A host listing or a different sign-in cannot stand in for a hosted login."""
    login = _funding("openai", LOGIN, "login", "gpt-5.6-sol", release="0.178.0")
    catalog = replace(login.catalog, credential_id=catalog_id)
    with pytest.raises(ValueError, match="catalog"):
        _seat("codex", "gpt-5.6-sol", "0.178.0", replace(login, catalog=catalog))


def test_refuse_ambiguous_unavailable_and_mismatched_rows():
    """Matching the last segment of an unrelated model cannot authorize it."""
    key = _funding("openai", PROXY, "proxy", "gpt-5.6-sol")
    (row,) = key.catalog.models
    for rows in (
        (row, row),
        (
            replace(
                row, availability_reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE
            ),
        ),
        (replace(row, provider="anthropic"),),
        (replace(row, harbor_model_name="other/gpt-5.6-sol"),),
    ):
        with pytest.raises(ValueError):
            _seat(
                "codex",
                "gpt-5.6-sol",
                "0.178.0",
                replace(key, catalog=replace(key.catalog, models=rows)),
            )


@pytest.mark.parametrize("effort", [None, "max", "off"])
def test_effort_must_match_catalog_and_cli(effort):
    """Do not promote a catalog default or expose an unsupported CLI level."""
    key = _funding("openai", PROXY, "proxy", "gpt-5.6-sol", ("medium", "off"))
    with pytest.raises(ValueError, match="effort"):
        _seat("codex", "gpt-5.6-sol", "0.178.0", key, effort)


def test_script_never_receives_a_model_or_grant():
    """A script needs neither a version nor a credential."""
    member = {"name": "observer", "cli": "script", "command": "observe"}
    assert (
        support.resolve_team_seat(member, None, version=None, credential=None) is None
    )
    with pytest.raises(ValueError, match="script"):
        support.resolve_team_seat(
            {**member, "model": "gpt-5.6-sol"}, None, version=None, credential=None
        )
    key = _funding("openai", PROXY, "proxy", "gpt-5.6-sol")
    with pytest.raises(ValueError, match="script"):
        support.resolve_team_seat(member, None, version=None, credential=key)


def test_judge_is_a_separate_selection():
    """A CLI verifier needs its own model, role and credential."""
    env = {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.6-sol",
        "CODEX_MODEL_EFFORT": "high",
    }
    judge = TeamJudge(env=env, credential_id=JUDGE)
    funding = _funding("openai", PROXY, "proxy", "gpt-5.6-sol", ("high",), judge=True)
    choice = support.resolve_team_judge(judge, version="0.178.0", credential=funding)
    assert (choice.credential_id, choice.effort, choice.protocol) == (
        JUDGE,
        "high",
        "responses",
    )
    for invalid in (
        None,
        replace(funding, role=CredentialRole.AGENT),
        replace(funding, credential_id=SEAT),
    ):
        with pytest.raises(ValueError):
            support.resolve_team_judge(judge, version="0.178.0", credential=invalid)
    with pytest.raises(ValueError):
        support.resolve_team_judge(
            TeamJudge(env=env), version="0.178.0", credential=funding
        )


def test_keyed_judge_keeps_its_routed_model_and_tier():
    """A verifier uses the judge selector vocabulary independently of seat flags."""
    env = {
        "REWARDKIT_JUDGE": "openai/byok/deepseek/deepseek-flash",
        "REWARDKIT_JUDGE_EFFORT": "high",
    }
    key = _funding("deepseek", KEY, "byok", "deepseek-flash", ("high",), judge=True)
    choice = support.resolve_team_judge(
        TeamJudge(env=env, credential_id=JUDGE), version=None, credential=key
    )
    assert (choice.model, choice.effort) == ("deepseek-flash", "high")


@pytest.mark.parametrize("protocol", [None, "messages", "chat_completions"])
def test_proxy_requires_the_reviewed_protocol(protocol):
    """Listing a Codex model does not prove Responses support."""
    proxy = _funding("openai", PROXY, "proxy", "gpt-5.6-sol")
    with pytest.raises(ValueError, match="protocol"):
        _seat("codex", "gpt-5.6-sol", "0.178.0", replace(proxy, protocol=protocol))


@pytest.mark.parametrize(
    "options",
    [
        {"context_window": 128000},
        {"compaction": True},
        {"max_turns": 10},
        {"reasoning_effort": True},
    ],
)
def test_replacement_rejects_unmapped_options(options):
    """Do not silently discard a requested knob or coerce a boolean to a tier."""
    key = _funding("deepseek", KEY, "byok", "deepseek-flash", ("high",))
    target = SeatTarget(
        harness="pi",
        credential_id=SEAT,
        provider_model_id="deepseek/deepseek-flash",
        gateway="litellm",
        options=options,
    )
    with pytest.raises(ValueError, match="option|effort"):
        support.resolve_team_seat(
            {"cli": "pi"}, target, version="1.10.0", credential=key
        )


@pytest.mark.parametrize(
    "model",
    ["sh-deadbeef-model", "self-hosted/gpt-5.6-sol", "openai/sh-deadbeef-model"],
)
def test_reserved_model_is_not_a_proxy_selection(model):
    """Even a matching proxy listing cannot authorize a reserved selector."""
    proxy = _funding("openai", PROXY, "proxy", model)
    with pytest.raises(ValueError, match="self-hosted"):
        _seat("codex", model, "0.178.0", proxy)


def test_reject_wrong_executable_even_with_its_own_fresh_catalog():
    """The provider in the listing must also fit the selected harness."""
    cursor = _funding("cursor", LOGIN, "login", "grok-4.7")
    with pytest.raises(ValueError, match="provider"):
        _seat("cursor-agent", "grok-4.7", "2.0.21", cursor)
    deepseek = _funding("deepseek", LOGIN, "login", "deepseek-flash")
    with pytest.raises(ValueError, match="provider"):
        _seat("pi", "deepseek-flash", "1.10.0", deepseek)


def test_agy_proxy_is_not_a_gemini_key():
    """Keep the OpenAI channel separate from native Gemini even for the same slug."""
    slug = "gemini-3.8-flash"
    proxy = _funding("antigravity", PROXY, "proxy", slug, ("low", "high"))
    choice = _seat("agy", slug, "1.4.2", proxy, "low")
    assert choice.channel.extra_env == {"AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai"}
    with pytest.raises(ValueError, match="Gemini"):
        _seat("agy", "gemini-api://" + slug, "1.4.2", proxy, "low")


def test_judge_does_not_fill_an_implicit_level_or_use_a_run_only_cli():
    """Judge capability is narrower than seat capability."""
    judge = TeamJudge(
        env={"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.6-sol"},
        credential_id=JUDGE,
    )
    funding = _funding("openai", PROXY, "proxy", "gpt-5.6-sol", ("medium",), judge=True)
    with pytest.raises(ValueError, match="effort"):
        support.resolve_team_judge(judge, version="0.178.0", credential=funding)
    with pytest.raises(ValueError, match="supported judge"):
        TeamJudge(env={"REWARDKIT_JUDGE": "grok"}, credential_id=JUDGE)


@pytest.mark.parametrize(
    "cli,version,provider,model",
    [
        ("claude-code", "2.1.348", "anthropic", "claude-opus-5-5"),
        ("codex", "0.178.0", "openai", "gpt-5.6-sol"),
    ],
)
def test_native_key_cannot_silently_take_a_gateway_route(cli, version, provider, model):
    """Mirror the native key priority in jobs._own_key_row_for."""
    target = SeatTarget(
        harness=cli,
        provider_model_id=f"{provider}/{model}",
        credential_id=SEAT,
        gateway="litellm",
    )
    with pytest.raises(ValueError, match="route"):
        support.resolve_team_seat(
            {"cli": cli},
            target,
            version=version,
            credential=_funding(provider, KEY, "byok", model),
        )


@pytest.mark.parametrize(
    "provider,kind,mode,cli,version,slug",
    [
        ("openai", PROXY, "proxy", "codex", "0.178.0", "gpt-5.6-sol"),
        ("deepseek", KEY, "byok", "pi", "1.10.0", "deepseek-flash"),
    ],
)
def test_provider_listing_needs_model_provider(
    provider, kind, mode, cli, version, slug
):
    """A provider-scoped HTTP listing must carry the provider on its model."""
    key = _funding(provider, kind, mode, slug)
    (item,) = key.catalog.models
    missing = replace(key.catalog, models=(replace(item, provider=None),))
    with pytest.raises(ValueError, match="model"):
        _seat(cli, slug, version, replace(key, catalog=missing))


def test_explicit_agy_gateway_uses_the_openai_channel():
    """The gateway choice has a separate provider and channel from a Gemini key."""
    key = _funding("openai", KEY, "byok", "gpt-5.6-sol")
    target = SeatTarget(
        harness="antigravity-cli",
        credential_id=SEAT,
        provider_model_id="openai/gpt-5.6-sol",
        gateway="litellm",
    )
    choice = support.resolve_team_seat(
        {"cli": "agy"}, target, version="1.4.2", credential=key
    )
    assert choice is not None and choice.channel is not None
    assert choice.model == "openai/gpt-5.6-sol"
    assert choice.channel.extra_env == {"AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai"}
    assert choice.effort_args == ()
    with pytest.raises(ValueError, match="gateway"):
        support.resolve_team_seat(
            {"cli": "agy"},
            target.model_copy(update={"gateway": None}),
            version="1.4.2",
            credential=key,
        )
