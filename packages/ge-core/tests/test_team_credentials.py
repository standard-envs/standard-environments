"""Offline hosted team choices using account, key and proxy listings."""

import re
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest
from harbor.agents.factory import AgentFactory
from harbor.models.agent.name import AgentName

from ge_cli_core.team import SeatCredential, SeatTarget, TeamJudge
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.cli_listing import model_from_json
from ge_core.harbor import provider_support as support
from ge_core.models.credential import (
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)
from ge_core.ports.runner import JobSpec

SEAT = UUID(int=1)
JUDGE = UUID(int=2)
KEY = CredentialKind.API_KEY
LOGIN = CredentialKind.OAUTH_SUBSCRIPTION
PROXY = CredentialKind.API_PROXY


def _proxied(harness):
    """A provider whose proxy *harness* takes, with a model of it, or None."""
    for provider, model in (
        (CredentialProvider.OPENAI, "gpt-6-luna"),
        (CredentialProvider.ANTHROPIC, "claude-opus-5"),
        (CredentialProvider.DEEPSEEK, "deepseek-flash"),
    ):
        try:
            support.team_cli_route(harness, provider, PROXY)
        except ValueError:
            continue
        return provider, model
    return None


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
    )


def _seat(cli, model, version, funding, effort=None):
    """Keep the authored seat and choose a credential without replacing its command."""
    return support.resolve_team_seat(
        {"name": "lead", "cli": cli, "model": model, "reasoning": effort},
        SeatCredential(credential_id=SEAT),
        version=version,
        credential=funding,
    )


def _pick(harness, model, version, funding, effort=None):
    """Choose the seat's harness, model and effort in place of the task's own."""
    target = SeatTarget(
        harness=harness,
        credential_id=SEAT,
        provider_model_id=model,
        gateway="litellm" if funding.route == "byok" else None,
        options={"reasoning_effort": effort} if effort else {},
    )
    return support.resolve_team_seat(
        {"cli": harness}, target, version=version, credential=funding
    )


@pytest.mark.parametrize(
    "cli,version,provider,kind,route,model,tiers,effort,harness,wire",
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
        ),
    ],
)
def test_explicit_cli_options(
    cli, version, provider, kind, route, model, tiers, effort, harness, wire
):
    """Choose the correct harness, transport and level for the selected account."""
    release = version if cli in ("codex", "agy") else None
    funding = _funding(provider, kind, route, model, tiers, release=release)
    choice = _seat(cli, model, version, funding, effort)
    assert (choice.harness, choice.version, choice.protocol) == (harness, version, wire)
    assert (choice.model, choice.effort) == (model, effort)
    assert choice.credential_id == SEAT and choice.route == route


def test_distinguish_native_gemini_from_aggregated_agy_tiers():
    """Keep Gemini's native ID intact and split a folded login alias only once."""
    slug = "gemini-3.8-flash-high"
    google = _funding("google", KEY, "gemini", slug)
    native = _seat("agy", "gemini-api://" + slug, "1.4.2", google)
    assert (native.protocol, native.model, native.effort) == ("gemini", slug, None)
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
        _pick("antigravity-cli", slug, "1.4.2", login, "low")
    with pytest.raises(ValueError, match="Gemini"):
        _seat("agy", "gemini-api://" + slug, "1.4.2", login)


def test_grok_alias_selects_the_exact_tier():
    """An embedded level selects the same base and flag as a separate input."""
    login = _funding("xai", LOGIN, "login", "grok-4.7", ("high", "max"))
    choice = _seat("cursor-agent", "grok-4.7-{reasoning}", "2.0.21", login, "max")
    assert choice.model == "grok-4.7"
    assert choice.effort == "max"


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
    assert choice.effort == "max"
    assert choice.channel.agent_kwargs == {"model_api": "openai-completions"}


@pytest.mark.parametrize("version", ["", "latest", "*", "0.178.1", "0.178"])
def test_a_picked_release_must_be_the_listed_one(version):
    """A list read at one release does not say what another release can run."""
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
        _pick("codex", "gpt-5.6-sol", "0.178.0", key, effort)


@pytest.mark.parametrize(
    "cli, model, effort, runs",
    [
        ("codex", "sol", None, None),
        ("codex", "sol", "low", "low"),
        ("codex", "sol", "xhigh", "xhigh"),
        ("codex", "sol", "ultra", None),
        ("codex", "sol-low", None, "low"),
        ("codex", "sol-low", "high", "high"),
        ("pi", "sol", "bogus", None),
        ("opencode", "sol", "high", "high"),
        ("qwen-coder", "sol", "high", None),
        ("codex", "sol-{reasoning}", "xhigh", "xhigh"),
        ("pi", "sol-{reasoning}", "bogus", None),
    ],
    ids=[
        "none named",
        "listed",
        "unlisted, taken by the CLI",
        "listed, not taken by Harbor",
        "in the name",
        "in the name and the command",
        "no level of the CLI",
        "a free level",
        "no effort setting",
        "unlisted, filled into the name",
        "no level of the CLI, filled into the name",
    ],
)
def test_an_untouched_seats_effort_never_stops_its_launch(cli, model, effort, runs):
    """The CLI gets the author's level when Harbor can pass it, else its own default."""
    key = _funding("deepseek", KEY, "byok", "sol", ("low", "ultra"))
    choice = _seat(cli, model, None, key, effort)
    assert (choice.model, choice.effort) == ("deepseek/sol", runs)


@pytest.mark.parametrize(
    "listed, kwargs",
    [("grok-4.7-high", {}), ("grok-4.7", {"reasoning_effort": "high"})],
    ids=["the level is in the listed name", "it is not"],
)
def test_a_level_in_a_listed_name_is_not_passed_again(listed, kwargs):
    """Cursor lists a name per level; Harbor would start `...-high[effort=high]`."""
    key = _funding("cursor", LOGIN, "login", listed)
    choice = _seat("cursor-agent", "grok-4.7-high", None, key, "high")
    assert (choice.model, choice.effort) == (listed, "high")
    route = support.team_cli_route("cursor-agent", CredentialProvider.CURSOR, LOGIN)
    run = support.team_seat_run(route, choice.model, effort=choice.effort)
    assert run.kwargs == kwargs


def test_a_model_named_like_a_level_still_gets_its_effort():
    """Codex lists levels beside its models, so a name's own ending says none."""
    route = support.team_cli_route("codex", CredentialProvider.OPENAI, LOGIN)
    run = support.team_seat_run(route, "gpt-codex-max", effort="max")
    assert run.kwargs == {"reasoning_effort": "max"}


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


@pytest.mark.parametrize("route", ["login", "proxy"])
@pytest.mark.parametrize(
    "options, refusal",
    [
        ({"reasoning_effort": "high", "web_search": "live"}, None),
        ({"max_turns": 10}, "codex does not accept launch option max_turns"),
        ({"web_search": "sometimes"}, "launch option web_search does not accept"),
    ],
)
def test_a_seat_takes_the_options_an_ordinary_run_takes(route, options, refusal):
    """The harness's own options pass, and any other gets an ordinary run's words."""
    kind, release = (LOGIN, "0.178.0") if route == "login" else (PROXY, None)
    key = _funding("openai", kind, route, "sol", ("high",), release=release)
    options = {"reasoning_effort": "high", **options}
    target = SeatTarget(
        harness="codex", credential_id=SEAT, provider_model_id="sol", options=options
    )

    def resolve():
        """The seat with this pick in place of the task's own command."""
        return support.resolve_team_seat(
            {"cli": "codex"}, target, version=release, credential=key
        )

    if refusal is None:
        assert resolve().effort == "high"
        return
    with pytest.raises(ValueError, match=refusal):
        resolve()


@pytest.mark.parametrize(
    "harness", [h for h in support.PINNED_HARNESS_PROVIDER_SUPPORT if _proxied(h)]
)
def test_a_proxy_seats_entry_is_the_one_an_ordinary_run_renders(harness, tmp_path):
    """Name, model, options and hosts match the local runner's for the same pick."""
    url = "https://api.example.org/api/cli-proxy/" + str(SEAT)
    provider, model = _proxied(harness)
    route = support.team_cli_route(harness, provider, PROXY)
    entry = {"name": harness, "model_name": f"{provider.value}/{model}"}
    spec = JobSpec(
        job_id=JUDGE,
        harbor_job_config={"agents": [entry]},
        credential=CredentialMaterial(
            env={"PROXY_KEY": "made-up"},
            source=CredentialSource.BYO_API_KEY,
            proxy_url=url,
            proxy_key_env="PROXY_KEY",
        ),
    )
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    [ordinary] = runner._render_config(spec)["agents"]
    run = support.team_seat_run(route, model, upstream=url)
    assert (run.name, run.model_name, run.kwargs) == (
        harness,
        ordinary["model_name"],
        ordinary["kwargs"],
    )
    assert [*run.extra_allowed_hosts, "api.example.org"] == ordinary[
        "extra_allowed_hosts"
    ]


@pytest.mark.parametrize(
    "model",
    ["sh-deadbeef-model", "self-hosted/gpt-5.6-sol", "openai/sh-deadbeef-model"],
)
def test_reserved_model_is_not_a_proxy_selection(model):
    """Even a matching proxy listing cannot authorize a reserved selector."""
    proxy = _funding("openai", PROXY, "proxy", model)
    with pytest.raises(ValueError, match="self-hosted"):
        _seat("codex", model, "0.178.0", proxy)


def test_a_credential_the_harness_cannot_use_has_no_route():
    """A fresh list of its own does not make a credential fit another harness."""
    deepseek = _funding("deepseek", LOGIN, "login", "deepseek-flash")
    with pytest.raises(ValueError, match="no team route"):
        _seat("pi", "deepseek-flash", "1.10.0", deepseek)
    openai = _funding("openai", PROXY, "proxy", "gpt-5.6-sol")
    with pytest.raises(ValueError, match="no team route"):
        _seat("junie", "gpt-5.6-sol", None, openai)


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


def test_native_agy_proxy_keeps_its_fixed_tier_and_channel():
    """A native proxy takes the listed model ID and the matching fixed effort."""
    model = "gemini-3.8-flash-low"
    key = _funding("antigravity", PROXY, "proxy", model, ("low",))
    choice = _pick("antigravity-cli", model, "1.4.2", key, "low")
    assert choice is not None and choice.channel is not None
    assert choice.model == model
    assert choice.channel.extra_env == {"AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai"}
    assert choice.effort == "low"
    with pytest.raises(ValueError, match="no team route"):
        support.team_owner_route("agy", "openai/gpt-5.6-sol")


ANTHROPIC, OPENAI, XAI = (
    CredentialProvider.ANTHROPIC,
    CredentialProvider.OPENAI,
    CredentialProvider.XAI,
)
ANTIGRAVITY, DEEPSEEK = CredentialProvider.ANTIGRAVITY, CredentialProvider.DEEPSEEK


@pytest.mark.parametrize(
    "names,provider,kind,route",
    [
        (("claude", "claude-code"), ANTHROPIC, KEY, "native messages claude-code"),
        (("claude", "claude-code"), ANTHROPIC, LOGIN, "login messages claude-code"),
        (("claude", "claude-code"), ANTHROPIC, PROXY, "proxy messages anthropic"),
        (("codex",), OPENAI, KEY, "native responses codex"),
        (("codex",), OPENAI, LOGIN, "login responses codex"),
        (("codex",), OPENAI, PROXY, "proxy responses openai"),
        (
            ("agy", "antigravity-cli"),
            CredentialProvider.GOOGLE,
            KEY,
            "gemini gemini google",
        ),
        (("agy", "antigravity-cli"), ANTIGRAVITY, LOGIN, "login antigravity agy"),
        (("agy", "antigravity-cli"), ANTIGRAVITY, PROXY, "proxy openai agy"),
        (("grok", "cursor-agent", "grok-build"), XAI, LOGIN, "login responses grok"),
        (
            ("grok", "cursor-agent", "grok-build"),
            XAI,
            PROXY,
            "proxy chat_completions grok",
        ),
        (("pi",), DEEPSEEK, KEY, "byok chat_completions deepseek"),
        (("pi",), DEEPSEEK, PROXY, "proxy chat_completions deepseek"),
    ],
)
def test_the_first_five_harnesses_keep_their_routes(names, provider, kind, route):
    """The supported routes under each name of the original harnesses."""
    for name in names:
        found = support.team_cli_route(name, provider, kind)
        assert found.harness == names[-1]
        assert f"{found.mode} {found.protocol} {found.catalog_provider.id}" == route


@pytest.mark.parametrize("kind", [PROXY, KEY])
def test_antigravity_does_not_run_a_foreign_models_route(kind):
    """An OpenAI-compatible wire does not add another maker's catalog to AGY."""
    with pytest.raises(ValueError, match="no team route"):
        support.team_cli_route("agy", DEEPSEEK, kind)


def test_an_antigravity_proxy_only_runs_native_catalog_models():
    """A proxy listing a foreign ID does not make it a native AGY model."""
    with pytest.raises(ValueError, match="model does not match"):
        _pick(
            "antigravity-cli",
            "deepseek-flash",
            None,
            _funding("antigravity", PROXY, "proxy", "deepseek-flash"),
        )


@pytest.mark.parametrize(
    "cli,provider,kind,route",
    [
        ("cursor-agent", "cursor", LOGIN, "cursor-cli login cursor"),
        ("cursor-agent", "cursor", KEY, "cursor-cli native cursor"),
        ("muse", "meta", LOGIN, "muse-code login meta"),
        ("gemini", "google", KEY, "gemini-cli gemini gemini"),
        ("qwen", "openai", KEY, "qwen-coder native chat_completions"),
        ("aider", "openai", KEY, "aider byok chat_completions"),
        ("aider", "anthropic", PROXY, "aider proxy chat_completions"),
        ("claude", "openai", PROXY, "claude-code proxy messages"),
        ("codex", "xai", PROXY, "codex proxy responses"),
        ("junie", "openrouter", KEY, "junie direct chat_completions"),
        ("claude", "openai", KEY, "claude-code byok messages"),
        ("trae-cli", "openai", KEY, "trae-agent byok responses"),
        ("opencode", "openai", KEY, "opencode byok chat_completions"),
        (
            "archipelago-loop",
            "openrouter",
            KEY,
            "archipelago-loop native chat_completions",
        ),
        (
            "archipelago-responses",
            "openrouter",
            KEY,
            "archipelago-responses native responses",
        ),
    ],
)
def test_a_seat_takes_what_an_ordinary_run_takes(cli, provider, kind, route):
    """One case of each sign-in, key and proxy the old table had no row for."""
    found = support.team_cli_route(cli, CredentialProvider(provider), kind)
    assert f"{found.harness} {found.mode} {found.protocol}" == route


@pytest.mark.parametrize(
    "cli,provider",
    [("grok", "xai"), ("agy", "antigravity"), ("cursor-agent", "openai")],
)
def test_a_key_no_ordinary_run_takes_has_no_route(cli, provider):
    """Grok and agy take no key of their own provider; Cursor takes only its own."""
    with pytest.raises(ValueError):
        support.team_cli_route(cli, CredentialProvider(provider), KEY)


@pytest.mark.parametrize(
    "cli,route",
    [("claude", "byok"), ("archipelago-loop", "native"), ("junie", "direct")],
)
def test_an_openrouter_keys_listed_model_runs_on_every_route(cli, route):
    """OpenRouter lists `vendor/model`, while its row's own rule names the whole
    `openrouter/vendor/model`."""
    key = _funding("openrouter", KEY, route, "z-ai/glm-5")
    choice = _seat(cli, "openrouter/z-ai/glm-5", None, key)
    want = "openrouter/z-ai/glm-5" if route == "byok" else "z-ai/glm-5"
    assert (choice.route, choice.model) == (route, want)


TIERS = ("low", "high")


@pytest.mark.parametrize(
    "cli,provider,kind,route,model",
    [
        ("kimi-cli", "openai", PROXY, "proxy", "gpt-6-luna"),
        ("cline-cli", "openrouter", KEY, "byok", "z-ai/glm-5"),
        ("junie", "openrouter", KEY, "direct", "z-ai/glm-5"),
        ("qwen-coder", "openai", KEY, "native", "gpt-6-luna"),
    ],
)
def test_a_harness_with_no_effort_setting_runs_a_model_that_lists_tiers(
    cli, provider, kind, route, model
):
    """As in an ordinary run: nothing to choose, so none is asked, and none is taken."""
    key = _funding(provider, kind, route, model, TIERS)
    assert _seat(cli, model, None, key).effort is None
    with pytest.raises(ValueError, match="does not accept launch option"):
        _pick(cli, model, None, key, "high")


@pytest.mark.parametrize(
    "cli,provider,kind,route,model",
    [
        ("claude", "anthropic", KEY, "native", "claude-opus-5-5"),
        ("claude", "anthropic", PROXY, "proxy", "claude-opus-5-5"),
        ("terminus-2", "openrouter", KEY, "byok", "z-ai/glm-5"),
    ],
)
def test_a_harness_with_an_effort_setting_still_needs_one_named(
    cli, provider, kind, route, model
):
    """A listed tier is chosen for a picked harness, never left to its CLI."""
    key = _funding(provider, kind, route, model, TIERS)
    with pytest.raises(ValueError, match="choose an explicit effort"):
        _pick(cli, model, None, key)
    assert _pick(cli, model, None, key, "high").effort == "high"


def test_a_direct_key_seat_names_openrouters_model_and_reaches_only_it():
    """No hub sits between, so the CLI needs the provider's prefix and its own host."""
    key = _funding("openrouter", KEY, "direct", "z-ai/glm-5")
    choice = _seat("junie", "z-ai/glm-5", None, key)
    assert (choice.route, choice.model, choice.channel) == (
        "direct",
        "z-ai/glm-5",
        None,
    )
    route = support.team_cli_route("junie", CredentialProvider.OPENROUTER, KEY)
    run = support.team_seat_run(route, choice.model)
    assert run.model_name == "openrouter/z-ai/glm-5"
    assert run.extra_allowed_hosts == ("openrouter.ai",)


@pytest.mark.parametrize(
    "cli,model,harnesses",
    [
        ("claude", "claude-opus-5-5", ("claude-code",)),
        ("grok", "grok-4.7", ("grok-build",)),
        ("junie", None, ("junie",)),
        ("cursor-agent", "grok-4.7-high", ("grok-build", "cursor-cli")),
        ("cursor-agent", "grok-4.7-{reasoning}", ("grok-build", "cursor-cli")),
        ("cursor-agent", "xai/grok-4.7", ("grok-build", "cursor-cli")),
        ("cursor-agent", "composer-2", ("cursor-cli", "grok-build")),
        ("cursor-agent", "claude-opus-5-5", ("cursor-cli", "grok-build")),
        ("cursor-agent", "grokking-1", ("cursor-cli", "grok-build")),
        ("cursor-agent", None, ("cursor-cli", "grok-build")),
        ("kimi", "kimi-k3", ("kimi-code", "kimi-cli")),
        ("unknown", "grok-4.7", ()),
    ],
)
def test_a_program_means_the_harness_its_model_names_first(cli, model, harnesses):
    """Then the one whose main program it is: Grok Build only also goes by Cursor's."""
    assert support.seat_harnesses(cli, model) == harnesses


def test_a_programs_main_harness_leads_wherever_its_row_is(monkeypatch):
    """Today Cursor's row also comes first, which must not be what decides."""
    rows = dict(reversed(support.PINNED_HARNESS_PROVIDER_SUPPORT.items()))
    monkeypatch.setattr(support, "PINNED_HARNESS_PROVIDER_SUPPORT", rows)
    assert support.seat_harnesses("cursor-agent", "composer-2")[0] == "cursor-cli"


@pytest.mark.parametrize("provider", ["openai", "deepseek", "openrouter"])
def test_a_program_no_credential_settles_runs_its_first_harness(provider):
    """Both Kimi harnesses run `kimi`, and an untouched seat runs like a normal run."""
    provider = CredentialProvider(provider)
    named = support.team_cli_route("kimi-code", provider, KEY)
    assert support.team_cli_route("kimi", provider, KEY) == named
    assert support.team_cli_route("kimi-cli", provider, KEY).harness == "kimi-cli"


def test_the_harnesses_no_saved_credential_runs():
    """Every other pinned harness has a route, so a new one must be placed here."""
    without = {
        harness
        for harness in support.PINNED_HARNESS_PROVIDER_SUPPORT
        if not any(
            support._harness_route(harness, provider, kind)
            for provider in CredentialProvider
            for kind in (KEY, LOGIN, PROXY)
        )
    }
    assert without == {
        *("oracle", "nop", "acp", "cortex-code", "rovodev-cli", "langgraph"),
        *("devin", "eve", "fabric", "kiro-cli", "code-puppy", "fx-dev", "strands"),
        "fx",
    }


def test_a_harness_goes_by_the_program_harbor_installs(tmp_path):
    """Harbor's version command names the program a member's `cli` may be."""
    for row in support.PINNED_HARNESS_PROVIDER_SUPPORT.values():
        if row.programs:
            agent = AgentFactory.get_agent_class(AgentName(row.harness))
            command = agent(logs_dir=tmp_path).get_version_command()
            assert re.search(rf"(^|[\s/]){row.programs[0]}\"? ", command), row.harness


def test_a_cursor_login_reads_the_clis_own_list():
    """`agent models` names no provider and no release, as Cursor's stored list does."""
    login = _funding("cursor", LOGIN, "login", "grok-4.7", release=None)
    (item,) = login.catalog.models
    stored = replace(login.catalog, models=(replace(item, provider=None),))
    choice = _seat("cursor-agent", "grok-4.7", None, replace(login, catalog=stored))
    assert (choice.harness, choice.route, choice.model, choice.version) == (
        "cursor-cli",
        "login",
        "grok-4.7",
        None,
    )


def _stored_before_the_provider(funding, name, tiers):
    """*funding* on a list as `user_cli_models` kept it before 2026-12-19: one entry,
    whose fields name no provider."""
    entry = {
        "id": name,
        "harbor_model_name": f"{funding.provider.value}/{name}",
        "display_name": name,
        "efforts": list(tiers),
        "default_effort": None,
        "context_length": None,
        "context_windows": [],
    }
    return replace(
        funding, catalog=replace(funding.catalog, models=(model_from_json(entry),))
    )


@pytest.mark.parametrize(
    "provider,kind,mode,cli,name,tiers,harness",
    [
        ("anthropic", LOGIN, "login", "claude", "claude-opus-5-5", (), "claude-code"),
        ("anthropic", KEY, "native", "claude", "claude-opus-5-5", (), "claude-code"),
        ("xai", LOGIN, "login", "grok", "grok-4.7", ("low", "high"), "grok-build"),
        ("meta", LOGIN, "login", "muse", "muse-wonder-1.0", ("high",), "muse-code"),
    ],
)
def test_a_cli_list_an_api_gave_may_name_no_provider(
    provider, kind, mode, cli, name, tiers, harness
):
    """Claude's, Grok's and Muse's lists saved before 2026-12-19 run a seat, as they
    run an ordinary job. An entry that names another provider still does not."""
    listed = _funding(provider, kind, mode, name)
    stored = _stored_before_the_provider(listed, name, tiers)
    choice = _seat(cli, name, None, stored, "high")
    assert (choice.harness, choice.route, choice.model, choice.effort) == (
        harness,
        mode,
        name,
        "high",
    )
    (item,) = stored.catalog.models
    other = replace(stored.catalog, models=(replace(item, provider="openai"),))
    with pytest.raises(ValueError, match="inconsistent team model"):
        _seat(cli, name, None, replace(stored, catalog=other), "high")


def test_an_unpicked_seat_runs_the_release_its_list_was_read_at():
    """The model was admitted on that release, so the seat records the same one."""
    key = _funding("openai", KEY, "native", "gpt-5.6-sol", release="0.180.0")
    assert _seat("codex", "gpt-5.6-sol", None, key).version == "0.180.0"


def test_an_exact_model_wins_over_a_tier_suffix():
    """A listed `x-high` is that model, not `x` at its high tier."""
    login = _funding("xai", LOGIN, "login", "grok-4.7", ("high",))
    (base,) = login.catalog.models
    named = replace(
        base,
        provider_model_id="grok-4.7-high",
        harbor_model_name="xai/grok-4.7-high",
        efforts=(),
        default_effort=None,
    )
    catalog = replace(login.catalog, models=(base, named))
    choice = _seat("grok", "grok-4.7-high", None, replace(login, catalog=catalog))
    assert (choice.model, choice.effort) == ("grok-4.7-high", None)
