"""Plugin store and async decisions: queued-run refusals, saved picks and settings,
external orders, settings reads, cancellation and launch/freeze refusals."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.services import live_changes, plugin_runs, skill_refinement
from ge_api.services.analyses import AnalysisTargetMissing, AnalysisTargetSpec
from ge_api.services.credentials import CredentialUnusable
from ge_api.services.plugin_runs import (
    PluginPick,
    PluginRunRefused,
    admit_role,
    cancel_plugin_run,
    external_order,
    freeze_judge_route,
    launch_plugin_run,
    plugin_role_settings,
    plugin_settings,
    queued_run_refusal,
    save_own_pick,
    save_settings,
)
from ge_core.models.credential import CredentialHealth, CredentialKind
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.secrets import SecretNotFound

MEMBER = Principal(user_id="member", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)


def _found(
    *,
    name: str = "review",
    external: bool = False,
    own_picks: bool = False,
    conversational: bool = False,
    targets=("round",),
):
    """A loaded plugin as these paths read it."""
    return SimpleNamespace(
        name=name,
        version="1.0.0",
        targets=tuple(targets),
        role_names=(plugin_runs.DEFAULT_ROLE,),
        manifest=SimpleNamespace(
            title="Review",
            external=external,
            own_picks=own_picks,
            conversational=conversational,
            roles=(),
            skill=None,
        ),
    )


def _analysis(**overrides):
    """A queued analysis row as the refusal reader sees it."""
    values = {
        "analysis_id": uuid4(),
        "submitted_by": MEMBER.user_id,
        "target_kind": AnalysisTarget.JOBS,
        "skill_overlay_id": None,
        "agent": "claude",
        "model": "m",
        "picked_model": None,
        "effort": None,
        "credential_id": "c1",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_a_queued_run_refuses_when_its_launcher_is_suspended(monkeypatch):
    """A launcher that no longer resolves stops the run before any other rule."""

    async def missing(_session, _user_id):
        """The launcher's account is gone."""
        return None

    monkeypatch.setattr(
        plugin_runs.DatabasePrincipalRepository, "read_principal", missing
    )

    assert await queued_run_refusal(AsyncMock(), _analysis(), "review") == (
        "the run's launcher is suspended"
    )


async def test_a_queued_run_refuses_when_its_shared_pick_moved(monkeypatch):
    """An admin who changed or withdrew the card's pick stops a queued run that was
    frozen on the old credential."""
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found())
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.ADMINS)

    async def launcher(_session, _user_id):
        """The launcher still resolves."""
        return ADMIN

    async def saved(*_args, **_kwargs):
        """The card's pick moved to another credential."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c2")}

    monkeypatch.setattr(
        plugin_runs.DatabasePrincipalRepository, "read_principal", launcher
    )
    monkeypatch.setattr(plugin_runs, "saved_picks", saved)
    monkeypatch.setattr(plugin_runs, "analysis_picks", _frozen("c1"))

    assert await queued_run_refusal(session, _analysis(), "review") == (
        "an admin withdrew the credential this run was queued with"
    )


async def test_a_queued_run_refuses_another_users_credential_or_a_private_override(
    monkeypatch,
):
    """An own pick whose credential belongs to someone else, and an override the
    credential's owner does not hold, both stop the run with their own words."""
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found())
    session = AsyncMock()

    async def owner(_session, _user_id):
        """The launcher still resolves."""
        return MEMBER

    async def frozen(*_args, **_kwargs):
        """The run's frozen own pick."""
        return {
            plugin_runs.DEFAULT_ROLE: plugin_runs.FrozenPick(
                "claude", "m", None, None, "c1"
            )
        }

    monkeypatch.setattr(
        plugin_runs.DatabasePrincipalRepository, "read_principal", owner
    )
    monkeypatch.setattr(plugin_runs, "analysis_picks", frozen)
    session.get.side_effect = [
        None,
        SimpleNamespace(user_id="someone-else"),
    ]
    assert await queued_run_refusal(session, _analysis(), "review") == (
        "this run was queued on someone else's credential; launch it again"
    )

    async def theirs(_session, _overlay, _credential):
        """An overlay that belongs to another account."""
        return "private plugin overrides must belong to the credential owner"

    session.get.side_effect = [None, SimpleNamespace(user_id=MEMBER.user_id)]
    monkeypatch.setattr(plugin_runs, "_override_credential_refusal", theirs)
    assert await queued_run_refusal(session, _analysis(), "review") == (
        "private plugin overrides must belong to the credential owner"
    )

    async def clean(*_args, **_kwargs):
        """Nothing left to refuse."""
        return None

    monkeypatch.setattr(plugin_runs, "_override_credential_refusal", clean)
    session.get.side_effect = [None, SimpleNamespace(user_id=MEMBER.user_id)]
    assert await queued_run_refusal(session, _analysis(), "review") is None


async def test_a_queued_round_needs_its_launchers_contributor_role(monkeypatch):
    """A round's queued run stops when its launcher may no longer launch rounds."""
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found())
    monkeypatch.setattr(plugin_runs, "analysis_picks", _frozen("c1"))
    session = AsyncMock()
    session.get.return_value = None

    async def lab(_session, _user_id):
        """The launcher is now only a lab member."""
        return Principal(user_id=MEMBER.user_id, role=Role.LAB)

    monkeypatch.setattr(plugin_runs.DatabasePrincipalRepository, "read_principal", lab)

    assert (
        await queued_run_refusal(
            session, _analysis(target_kind=AnalysisTarget.ROUND), "review"
        )
        == "analyzing a round requires the contributor role"
    )


def _frozen(credential_id):
    """A frozen-picks reader returning *credential_id* for the only role."""

    async def picks(*_args, **_kwargs):
        """The run's frozen pick."""
        return {
            plugin_runs.DEFAULT_ROLE: plugin_runs.FrozenPick(
                "claude", "m", None, None, credential_id
            )
        }

    return picks


async def test_saving_an_own_pick_refuses_a_closed_card_before_any_check(
    monkeypatch,
) -> None:
    """Off and admins-only cards refuse an own pick before the picks are even read; a
    keyless pick is refused; a complete one is written."""
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.OFF)
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found())
    checked = []

    async def never(*_args, **_kwargs):
        """The pick check must not run for a closed card."""
        checked.append("checked")

    monkeypatch.setattr(plugin_runs, "_checked_picks", never)
    for launch, code in (
        (PluginLaunch.OFF, "off"),
        (PluginLaunch.ADMINS, "admins_only"),
    ):
        session.get.return_value = SimpleNamespace(launch=launch)
        with pytest.raises(PluginRunRefused) as refused:
            await save_own_pick(
                session, MEMBER, "review", pick=PluginPick(None, None, None)
            )
        assert refused.value.code == code
    assert checked == []

    written = []

    async def picks(*_args, **_kwargs):
        """The caller's picks, complete or keyless."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", None)}

    async def write(*_args, **_kwargs):
        """Record the write."""
        written.append(_args)

    monkeypatch.setattr(plugin_runs, "_checked_picks", picks)
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.EVERYONE)
    with pytest.raises(PluginRunRefused) as keyless:
        await save_own_pick(
            session, MEMBER, "review", pick=PluginPick(None, None, None)
        )
    assert keyless.value.code == "own_credential_required"

    async def complete(*_args, **_kwargs):
        """A complete pick of the caller's own."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}

    found = _found()
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    monkeypatch.setattr(plugin_runs, "_checked_picks", complete)
    monkeypatch.setattr(plugin_runs, "_write_own_picks", write)
    await save_own_pick(session, MEMBER, "review", pick=PluginPick(None, None, None))
    assert len(written) == 1
    written_session, written_user, written_found, written_given = written[0]
    assert written_session is session
    assert written_user == MEMBER.user_id
    assert written_found is found
    assert written_given == {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}


async def test_a_card_that_cannot_take_the_switch_is_refused(monkeypatch) -> None:
    """An external plugin offers admins-only and off, so an everyone save is refused
    before any pick is read."""
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(external=True))
    with pytest.raises(PluginRunRefused, match="cannot be set to everyone") as refused:
        await save_settings(
            AsyncMock(),
            ADMIN,
            "review",
            launch=PluginLaunch.EVERYONE,
            pick=PluginPick(None, None, None),
        )
    assert refused.value.code == "launch_not_offered"


async def test_off_on_an_everyone_card_saves_the_pick_as_the_admins_own(
    monkeypatch,
) -> None:
    """Turning an everyone card off keeps the picker's own pick and leaves the shared
    one alone; admins-only with a pick replaces the shared pick instead."""
    from ge_api.db.tables import PluginSettings

    async def picks(*_args, **_kwargs):
        """A complete pick."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}

    async def marks(*_args, **_kwargs):
        """The access look is written by its own path."""

    own, shared = [], []

    async def writes(*args, **kwargs):
        """Record the caller's own pick write."""
        own.append(args)

    monkeypatch.setattr(plugin_runs, "load", lambda name: _found())
    monkeypatch.setattr(plugin_runs, "_checked_picks", picks)
    monkeypatch.setattr(plugin_runs, "_write_own_picks", writes)

    async def keeps(_session, _row, pick):
        """Record the shared pick write."""
        shared.append(pick)

    monkeypatch.setattr(plugin_runs, "_write_pick", keeps)
    monkeypatch.setattr(plugin_runs, "mark_access_looks", marks)
    session = AsyncMock()
    row = PluginSettings(plugin="review", launch=PluginLaunch.EVERYONE)
    session.get.return_value = row

    await save_settings(
        session,
        ADMIN,
        "review",
        launch=PluginLaunch.OFF,
        pick=PluginPick("claude", "m", "c1"),
    )
    assert len(own) == 1 and shared == []
    assert row.launch == PluginLaunch.OFF

    row = PluginSettings(plugin="review", launch=PluginLaunch.EVERYONE)
    session.get.return_value = row
    await save_settings(
        session,
        ADMIN,
        "review",
        launch=PluginLaunch.ADMINS,
        pick=PluginPick("codex", "m2", "c2"),
    )
    assert len(own) == 1 and shared == [PluginPick("codex", "m2", "c2")]
    assert row.launch == PluginLaunch.ADMINS


async def test_a_plugin_of_own_picks_never_shares_an_admins(monkeypatch) -> None:
    """At Admins only too the pick an admin saves is theirs alone and has a key, and
    no runner may ask for it."""
    given = {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}
    picks, own, shared = AsyncMock(return_value=given), AsyncMock(), AsyncMock()
    found = _found(external=True, own_picks=True)
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    monkeypatch.setattr(plugin_runs, "_checked_picks", picks)
    monkeypatch.setattr(plugin_runs, "_write_own_picks", own)
    monkeypatch.setattr(plugin_runs, "_write_pick", shared)
    monkeypatch.setattr(plugin_runs, "mark_access_looks", AsyncMock())
    session = AsyncMock()
    session.get.return_value = None

    await save_settings(
        session,
        ADMIN,
        "review",
        launch=PluginLaunch.ADMINS,
        pick=PluginPick("claude", "m", "c1"),
    )

    assert (own.await_count, shared.await_count) == (1, 0)
    with pytest.raises(PluginRunRefused) as refused:
        await external_order(session, None, ADMIN, "review", gateway_base_url=None)
    assert refused.value.code == "not_external"
    keyless = PluginPick("claude", "m", None)
    picks.return_value = {plugin_runs.DEFAULT_ROLE: keyless}
    with pytest.raises(PluginRunRefused) as unkeyed:
        await save_settings(
            session, ADMIN, "review", launch=PluginLaunch.ADMINS, pick=keyless
        )
    assert unkeyed.value.code == "own_credential_required"


async def test_an_external_order_refuses_a_card_that_cannot_place_one(
    monkeypatch,
) -> None:
    """An in-app plugin has no order; an off card and an unfinished pick are refused
    in their own words, and another admin's credential is not yours."""
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found())
    with pytest.raises(PluginRunRefused) as inside:
        await external_order(AsyncMock(), None, ADMIN, "review", gateway_base_url=None)
    assert inside.value.code == "not_external"

    found = _found(external=True)
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.OFF)
    with pytest.raises(PluginRunRefused) as off:
        await external_order(session, None, ADMIN, "review", gateway_base_url=None)
    assert off.value.code == "off"

    async def picks(*_args, **_kwargs):
        """A pick with no credential yet."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", None)}

    monkeypatch.setattr(plugin_runs, "saved_picks", picks)
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.EVERYONE)
    with pytest.raises(PluginRunRefused) as unset:
        await external_order(session, None, ADMIN, "review", gateway_base_url=None)
    assert unset.value.code == "not_set_up"

    async def theirs(*_args, **_kwargs):
        """A pick on another admin's credential."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}

    monkeypatch.setattr(plugin_runs, "saved_picks", theirs)
    monkeypatch.setattr(
        plugin_runs,
        "pinned_cli",
        lambda agent: SimpleNamespace(name=agent, run=SimpleNamespace()),
    )
    session.get.side_effect = [
        SimpleNamespace(launch=PluginLaunch.EVERYONE),
        SimpleNamespace(
            user_id="other",
            provider="anthropic",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
        ),
    ]
    with pytest.raises(PluginRunRefused) as not_yours:
        await external_order(session, None, ADMIN, "review", gateway_base_url=None)
    assert not_yours.value.code == "not_yours"


async def test_an_external_api_key_order_pins_its_model_on_the_gateway(
    monkeypatch,
) -> None:
    """An API key without a gateway is refused; with one, the runner gets an address
    that names the key and the picked model, and its key variable is the model's."""
    found = _found(external=True)
    monkeypatch.setattr(plugin_runs, "load", lambda name: found)
    run = SimpleNamespace(
        harbor_agent=None,
        api_key_env="PROVIDER_KEY",
        signin_env=None,
        signin_file=None,
    )
    monkeypatch.setattr(
        plugin_runs, "pinned_cli", lambda agent: SimpleNamespace(name=agent, run=run)
    )
    monkeypatch.setattr(
        plugin_runs,
        "saved_picks",
        AsyncMock(
            return_value={plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}
        ),
    )
    monkeypatch.setattr(plugin_runs, "credential_health", lambda item: "healthy")
    monkeypatch.setattr(plugin_runs, "RUNNABLE_HEALTH", ("healthy",))
    monkeypatch.setattr(
        plugin_runs,
        "picked_model",
        lambda model, picked, cred: plugin_runs.PickedModel(model, model, picked),
    )
    monkeypatch.setattr(
        plugin_runs, "gateway_env", lambda row, base_url, model: {"BASE": base_url}
    )
    monkeypatch.setattr(
        plugin_runs,
        "gateway_file_texts",
        lambda row, base_url, model="": {".grok/config.toml": model},
    )
    credential = SimpleNamespace(
        user_id=ADMIN.user_id,
        provider="openrouter",
        kind=CredentialKind.API_KEY,
        label="work",
    )
    session = AsyncMock()
    session.get.side_effect = [
        SimpleNamespace(launch=PluginLaunch.EVERYONE),
        credential,
    ]

    with pytest.raises(PluginRunRefused) as refused:
        await external_order(session, None, ADMIN, "review", gateway_base_url=None)
    assert refused.value.code == "gateway_required"

    session.get.side_effect = [
        SimpleNamespace(launch=PluginLaunch.EVERYONE),
        credential,
    ]
    order = await external_order(
        session, None, ADMIN, "review", gateway_base_url="https://gateway.test/"
    )
    assert order.harness == "claude"
    assert order.model == "m"
    assert dict(order.env) == {"BASE": "https://gateway.test/k/work/m"}
    assert order.key_env == "PROVIDER_KEY"
    assert order.files[".grok/config.toml"] == "m"


async def test_an_external_sign_in_order_follows_a_replaced_sign_in(
    monkeypatch,
) -> None:
    """A sign-in replaced after its row was read hands the runner what replaced it."""
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(external=True))
    run = SimpleNamespace(harbor_agent=None, signin_env="SIGN_IN")
    monkeypatch.setattr(
        plugin_runs,
        "pinned_cli",
        lambda agent: SimpleNamespace(name=agent, run=run, signin_file=None),
    )
    monkeypatch.setattr(
        plugin_runs,
        "saved_picks",
        AsyncMock(
            return_value={plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}
        ),
    )
    monkeypatch.setattr(plugin_runs, "REFRESHABLE", {})
    monkeypatch.setattr(plugin_runs, "credential_health", lambda item: "healthy")
    monkeypatch.setattr(plugin_runs, "RUNNABLE_HEALTH", ("healthy",))
    monkeypatch.setattr(
        plugin_runs,
        "picked_model",
        lambda model, picked, cred: plugin_runs.PickedModel(model, model, picked),
    )
    monkeypatch.setattr(plugin_runs, "agent_secret", lambda *args: args[-1])
    credential = SimpleNamespace(
        user_id=ADMIN.user_id,
        provider="anthropic",
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        credential_id="c1",
        secret_ref="file:old",
        revoked_at=None,
    )

    async def vault(ref: str) -> str:
        """The replaced blob is gone; the current one reads."""
        if ref != "file:new":
            raise SecretNotFound(ref)
        return "new"

    session = AsyncMock()
    session.get.side_effect = [
        SimpleNamespace(launch=PluginLaunch.EVERYONE),
        credential,
    ]
    session.scalar.return_value = "file:new"

    order = await external_order(
        session, SimpleNamespace(get=vault), ADMIN, "review", gateway_base_url=None
    )

    assert dict(order.env) == {"SIGN_IN": "new"}


async def test_the_shipped_plugins_read_with_their_saved_settings(monkeypatch) -> None:
    """No plugin root reads none; otherwise each shipped plugin pairs with its row, or
    None when it was never saved."""
    monkeypatch.setattr(plugin_runs, "plugins_root", lambda: None)
    assert await plugin_settings(AsyncMock()) == []

    a, b = _found(), _found(name="other")
    monkeypatch.setattr(plugin_runs, "plugins_root", lambda: "/plugins")
    monkeypatch.setattr(plugin_runs, "load_plugins", lambda root: [a, b])
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(plugin="review", launch=PluginLaunch.OFF)
    ]

    assert await plugin_settings(session) == [
        (a, session.scalars.return_value[0]),
        (b, None),
    ]


async def test_role_settings_group_by_plugin_and_role() -> None:
    """Saved role picks are keyed by plugin and then role; an unsaved plugin is an
    empty mapping."""
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(plugin="a", role="lead"),
        SimpleNamespace(plugin="a", role="judge"),
    ]

    grouped = await plugin_role_settings(session, ["a", "b"])

    assert {name: sorted(roles) for name, roles in grouped.items()} == {
        "a": ["judge", "lead"],
        "b": [],
    }


async def test_cancelling_a_run_needs_its_launcher_and_a_queued_row() -> None:
    """The real ownership rule refuses a stranger, and its launcher or an admin may
    cancel a queued row, which then carries when it ended."""
    analysis = SimpleNamespace(
        analysis_id="a", status=AnalysisStatus.QUEUED, submitted_by=MEMBER.user_id
    )
    stranger = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
    with pytest.raises(PluginRunRefused) as refused:
        await cancel_plugin_run(AsyncMock(), analysis, stranger)
    assert refused.value.code == "forbidden"

    session = AsyncMock()
    session.scalar.return_value = None
    with pytest.raises(PluginRunRefused) as gone:
        await cancel_plugin_run(session, analysis, MEMBER)
    assert gone.value.code == "not_running"

    queued = SimpleNamespace(
        analysis_id="a", status=AnalysisStatus.QUEUED, ended_at=None
    )
    session.scalar.return_value = queued
    cancelled = await cancel_plugin_run(session, analysis, MEMBER)
    assert cancelled.status is AnalysisStatus.CANCELLED
    assert isinstance(cancelled.ended_at, datetime)
    assert session.flush.await_count == 1

    admin_session = AsyncMock()
    admin_queued = SimpleNamespace(
        analysis_id="a", status=AnalysisStatus.QUEUED, ended_at=None
    )
    admin_session.scalar.return_value = admin_queued
    assert (await cancel_plugin_run(admin_session, analysis, ADMIN)).status is (
        AnalysisStatus.CANCELLED
    )


async def test_a_launch_refuses_the_plugins_own_kinds_and_targets(monkeypatch) -> None:
    """A chat plugin and an external plugin say how to start them; a target the plugin
    does not read is refused by name."""
    spec = AnalysisTargetSpec(
        kind=AnalysisTarget.EVENT, event_key="k", event_verdict={}
    )

    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(conversational=True))
    with pytest.raises(
        PluginRunRefused, match="Open Review to start a conversation"
    ) as chat:
        await launch_plugin_run(
            AsyncMock(), None, None, spec, MEMBER, "review", catalogs=None
        )
    assert chat.value.code == "unsupported_target"

    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(external=True))
    with pytest.raises(PluginRunRefused) as external:
        await launch_plugin_run(
            AsyncMock(), None, None, spec, MEMBER, "review", catalogs=None
        )
    assert external.value.code == "external"

    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(targets=("round",)))
    with pytest.raises(
        PluginRunRefused, match="review does not read a event"
    ) as unread:
        await launch_plugin_run(
            AsyncMock(), None, None, spec, MEMBER, "review", catalogs=None
        )
    assert unread.value.code == "unsupported_target"


async def test_a_launch_refuses_a_closed_card_a_round_and_a_missing_target(
    monkeypatch,
) -> None:
    """The card's own refusal, a round from a non-contributor, a missing target and a
    pick whose credential is gone each raise with their code."""
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(uuid4(),))
    monkeypatch.setattr(
        plugin_runs, "load", lambda name: _found(targets=("jobs", "round"))
    )
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.EVERYONE)

    async def incomplete(*_args, **_kwargs):
        """A pick the caller has not finished."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick(None, None, None)}

    monkeypatch.setattr(plugin_runs, "launch_picks", incomplete)
    with pytest.raises(PluginRunRefused) as unpicked:
        await launch_plugin_run(
            session, None, None, spec, MEMBER, "review", catalogs=None
        )
    assert unpicked.value.code == "not_picked"

    async def complete(*_args, **_kwargs):
        """A complete pick."""
        return {plugin_runs.DEFAULT_ROLE: PluginPick("claude", "m", "c1")}

    monkeypatch.setattr(plugin_runs, "launch_picks", complete)
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.OFF)
    with pytest.raises(
        PluginRunRefused, match="an admin has switched this plugin off"
    ) as off:
        await launch_plugin_run(
            session, None, None, spec, MEMBER, "review", catalogs=None
        )
    assert off.value.code == "off"
    session.get.return_value = SimpleNamespace(launch=PluginLaunch.EVERYONE)
    monkeypatch.setattr(plugin_runs, "published_skill_files", lambda found: ())
    monkeypatch.setattr(plugin_runs, "_check_route", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin_runs, "_check_role", lambda *args: None)
    round_spec = AnalysisTargetSpec(kind=AnalysisTarget.ROUND, round_id=uuid4())
    with pytest.raises(PluginRunRefused) as forbidden:
        await launch_plugin_run(
            session,
            None,
            None,
            round_spec,
            Principal(user_id="lab", role=Role.LAB),
            "review",
            catalogs=None,
        )
    assert forbidden.value.code == "forbidden"

    async def missing(*_args, **_kwargs):
        """The target no longer exists."""
        raise AnalysisTargetMissing("that round is gone")

    monkeypatch.setattr(plugin_runs, "resolve_target", missing)
    with pytest.raises(PluginRunRefused) as gone:
        await launch_plugin_run(
            session, None, None, spec, MEMBER, "review", catalogs=None
        )
    assert gone.value.code == "target_missing"

    async def present(*_args, **_kwargs):
        """A resolvable target."""
        return object()

    monkeypatch.setattr(plugin_runs, "resolve_target", present)
    session.get.side_effect = [
        SimpleNamespace(launch=PluginLaunch.EVERYONE),
        None,
    ]
    with pytest.raises(PluginRunRefused) as no_credential:
        await launch_plugin_run(
            session, None, None, spec, MEMBER, "review", catalogs=None
        )
    assert no_credential.value.code == "not_picked"


_REVOKED_DETAIL = (
    "credential 'anthropic_2_api_key' was revoked at 2026-11-28T00:46:00+00:00"
    " (picked for triage, reviewer)"
)


class _RejectingProbe:
    """`CredentialPreflight` for a key the provider answers 401 for: it marks the
    credential revoked on the same object, as `_persist_revocation` does, and raises."""

    credential = SimpleNamespace()

    def __init__(self, *_args, **_kwargs) -> None:
        """Take the session and store the real probe takes."""

    async def __call__(self, _credential_ids) -> list:
        """Mark the key revoked and refuse it with the provider's answer."""
        self.credential.revoked_at = datetime(2026, 11, 28, 0, 46, tzinfo=UTC)
        raise CredentialUnusable(
            "credential 'anthropic_2_api_key' was rejected by anthropic"
            " (provider answered 401); re-register it"
        )


@pytest.mark.parametrize(
    ("path", "code", "detail"),
    [
        ("revoked", "credential_unusable", _REVOKED_DETAIL),
        ("probe", "credential_unusable", _REVOKED_DETAIL),
        ("locked", "credential_unusable", _REVOKED_DETAIL),
        (
            "inactive",
            "credential_unusable",
            "the account that owns credential 'anthropic_2_api_key' is not active"
            " (picked for triage, reviewer)",
        ),
        ("deleted", "not_set_up", "the credential picked for triage no longer exists"),
        (
            "overlay",
            "credential_unusable",
            "the account that owns credential 'anthropic_2_api_key' does not own"
            " the active private override (picked for triage, reviewer)",
        ),
    ],
    ids=[
        "revoked-before-launch",
        "rejected-by-the-probe",
        "revoked-after-the-probe",
        "owner-inactive",
        "deleted",
        "override-of-another-account",
    ],
)
async def test_an_unusable_pick_names_its_credential_and_roles_only_in_the_detail(
    monkeypatch, path, code, detail
) -> None:
    """STA-446: the launcher still hears the fixed refusal; the detail a trigger tells
    names the pick, why and its roles, and one revoked key reads the same every time."""
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(uuid4(),))
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(targets=("jobs",)))
    revoked = SimpleNamespace(
        credential_id="c1",
        user_id=ADMIN.user_id,
        label="anthropic_2_api_key",
        revoked_at=(
            datetime(2026, 11, 28, 0, 46, tzinfo=UTC) if path == "revoked" else None
        ),
    )
    session = AsyncMock()
    session.get.side_effect = [
        SimpleNamespace(launch=PluginLaunch.ADMINS),
        None if path == "deleted" else revoked,
        revoked,
        # Each role reads its pick; the override check then reads the override and the
        # credential again.
        SimpleNamespace(owner_id="someone-else"),
        revoked,
    ]
    _RejectingProbe.credential = revoked
    services = SimpleNamespace(
        secrets=None, settings=SimpleNamespace(secrets=SimpleNamespace(live_probe=True))
    )

    async def picks(*_args, **_kwargs):
        """Two roles picked on one credential."""
        return {
            "triage": PluginPick("claude", "m", "c1"),
            "reviewer": PluginPick("claude", "m", "c1"),
        }

    async def answer(value):
        """An awaitable stand-in returning *value*."""
        return value

    monkeypatch.setattr(plugin_runs, "launch_picks", picks)
    monkeypatch.setattr(plugin_runs, "published_skill_files", lambda found: ())
    monkeypatch.setattr(plugin_runs, "_check_route", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin_runs, "_check_role", lambda *args: None)
    monkeypatch.setattr(plugin_runs, "resolve_target", lambda *a: answer(object()))
    monkeypatch.setattr(
        plugin_runs, "parties_active", lambda *a: answer(path != "inactive")
    )
    monkeypatch.setattr(plugin_runs, "_active_launch", lambda *a, **k: answer(None))
    monkeypatch.setattr(
        skill_refinement,
        "active_plugin_overlay",
        lambda *a: answer(uuid4() if path == "overlay" else None),
    )
    monkeypatch.setattr(
        plugin_runs,
        "credential_health",
        lambda item: (
            CredentialHealth.REVOKED if item.revoked_at else CredentialHealth.VALID
        ),
    )
    monkeypatch.setattr(plugin_runs, "CredentialPreflight", _RejectingProbe)
    if path == "locked":
        # A revoke lands between the probe and the locked reread of the key.
        session.refresh.side_effect = lambda item: setattr(
            item, "revoked_at", datetime(2026, 11, 28, 0, 46, tzinfo=UTC)
        )
    if path in {"overlay", "locked"}:
        # The key passes every unlocked check.
        monkeypatch.setattr(
            plugin_runs, "CredentialPreflight", lambda *a, **k: lambda _ids: answer([])
        )
        monkeypatch.setattr(
            plugin_runs, "admit_role", lambda *a, **k: answer((1, None))
        )
        monkeypatch.setattr(
            plugin_runs, "lock_credential_admission_scope", lambda *a, **k: answer(None)
        )
    with pytest.raises(PluginRunRefused) as refused:
        await launch_plugin_run(
            session, services, None, spec, ADMIN, "review", catalogs=None
        )
    assert refused.value.code == code
    assert "anthropic_2_api_key" not in str(refused.value)
    assert refused.value.detail == detail


async def test_a_judge_route_needs_the_gateway_and_its_own_provider_key(
    monkeypatch,
) -> None:
    """No gateway setup is refused first; a selector with no own-key row, or a key of
    another provider, is refused as a route this judge cannot use."""
    credential = SimpleNamespace(
        kind=CredentialKind.API_KEY, provider="openrouter", credential_id="c"
    )
    off = SimpleNamespace(
        gateway_route_lifecycle=None,
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
    )
    with pytest.raises(PluginRunRefused) as gateway:
        await freeze_judge_route(
            AsyncMock(),
            off,
            object(),
            credential,
            job_id=uuid4(),
            selector="openai/gpt",
        )
    assert gateway.value.code == "gateway_required"

    on = SimpleNamespace(
        gateway_route_lifecycle=object(),
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
    )
    monkeypatch.setattr(plugin_runs, "own_key_judge_row", lambda selector: None)
    with pytest.raises(PluginRunRefused) as no_row:
        await freeze_judge_route(
            AsyncMock(), on, object(), credential, job_id=uuid4(), selector="openai/gpt"
        )
    assert no_row.value.code == "route_not_offered"

    row = SimpleNamespace(upstream=object(), credential_provider="anthropic")
    monkeypatch.setattr(plugin_runs, "own_key_judge_row", lambda selector: row)
    with pytest.raises(PluginRunRefused) as wrong_provider:
        await freeze_judge_route(
            AsyncMock(), on, object(), credential, job_id=uuid4(), selector="openai/gpt"
        )
    assert wrong_provider.value.code == "route_not_offered"

    priced = object()
    route = object()
    priced_for = {}

    async def admit(_session, _catalogs, _row, _credential, *, model_id):
        """The price admitted for the judge's model."""
        priced_for["model_id"] = model_id
        return priced

    def builds(_lifecycle, _row, _credential, price, **kwargs):
        """The route row frozen for the judge."""
        priced_for["price"], priced_for["route"] = price, kwargs
        return route

    row = SimpleNamespace(upstream=object(), credential_provider="openrouter")
    monkeypatch.setattr(plugin_runs, "own_key_judge_row", lambda selector: row)
    monkeypatch.setattr(plugin_runs, "own_key_judge_model", lambda selector: "gpt-5")
    monkeypatch.setattr(plugin_runs, "admit_own_key_price", admit)
    monkeypatch.setattr(plugin_runs, "_own_key_route", builds)

    frozen = await freeze_judge_route(
        AsyncMock(), on, object(), credential, job_id="job", selector="openai/gpt-5"
    )

    assert frozen is route
    assert priced_for["model_id"] == "gpt-5"
    assert priced_for["price"] is priced
    assert priced_for["route"]["role"] == "judge"
    assert priced_for["route"]["served_model"] == "gpt-5"
    assert priced_for["route"]["protocol"] is GatewayProtocol.OPENAI_COMPATIBLE


async def test_a_role_is_admitted_through_its_model_check_and_route(
    monkeypatch,
) -> None:
    """One role's pick is the catalog's model, validated for its credential, and its
    gateway route is frozen for that role."""
    validated = {}
    route = object()

    async def validate(_session, **kwargs):
        """Record what the catalog check was asked about."""
        validated.update(kwargs)

    async def freeze(_session, _services, _catalogs, _credential, **kwargs):
        """The route frozen for this role."""
        validated["route"] = kwargs
        return route

    monkeypatch.setattr(
        plugin_runs, "validate_models_for_selected_credential", validate
    )
    monkeypatch.setattr(plugin_runs, "freeze_gateway_route", freeze)
    credential = SimpleNamespace(
        kind=CredentialKind.OAUTH_SUBSCRIPTION, provider="anthropic", credential_id="c"
    )
    session = AsyncMock()

    pick, frozen = await admit_role(
        session,
        None,
        SimpleNamespace(credential_model_catalogs=object()),
        None,
        role="lead",
        saved=PluginPick("claude", "m", "c"),
        credential=credential,
        run_id="run",
    )

    assert (pick.name, pick.cli_model) == ("m", "m")
    assert frozen is route
    assert validated["models"] == ["m"]
    assert validated["agents"] == ["claude"]
    assert validated["route"]["role"] == "lead"
    assert validated["route"]["cli_model"] == "m"


async def test_cancelling_a_finished_run_does_not_rewrite_it() -> None:
    """A present row that already ended is not running: cancellation refuses it and
    leaves its status and end time as they were."""
    session = AsyncMock()
    finished = SimpleNamespace(
        analysis_id="a", status=AnalysisStatus.READY, ended_at="when-it-ended"
    )
    session.scalar.return_value = finished

    with pytest.raises(PluginRunRefused) as refused:
        await cancel_plugin_run(
            session,
            SimpleNamespace(
                analysis_id="a",
                status=AnalysisStatus.QUEUED,
                submitted_by=MEMBER.user_id,
            ),
            MEMBER,
        )

    assert refused.value.code == "not_running"
    assert (finished.status, finished.ended_at) == (
        AnalysisStatus.READY,
        "when-it-ended",
    )
    assert session.flush.await_count == 0


async def _answer(value):
    """An awaitable stand-in returning *value*."""
    return value


def _jobs_launch(monkeypatch, gate: AsyncMock, probe: object) -> tuple:
    """A jobs analysis launched by an admin with one key, every check before the
    prepaid *gate* passing; returns its spec and session."""
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(uuid4(),))
    monkeypatch.setattr(plugin_runs, "load", lambda name: _found(targets=("jobs",)))
    key = SimpleNamespace(
        credential_id="c1", user_id=ADMIN.user_id, label="key", revoked_at=None
    )
    session = AsyncMock()
    session.add = MagicMock()
    session.add_all = MagicMock()
    session.get.side_effect = [SimpleNamespace(launch=PluginLaunch.ADMINS), key]
    monkeypatch.setattr(
        plugin_runs,
        "launch_picks",
        lambda *a, **k: _answer({"triage": PluginPick("claude", "m", "c1")}),
    )
    monkeypatch.setattr(plugin_runs, "published_skill_files", lambda found: ())
    monkeypatch.setattr(plugin_runs, "_check_route", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin_runs, "_check_role", lambda *args: None)
    monkeypatch.setattr(plugin_runs, "resolve_target", lambda *a: _answer(object()))
    monkeypatch.setattr(plugin_runs, "parties_active", lambda *a: _answer(True))
    monkeypatch.setattr(plugin_runs, "_active_launch", lambda *a, **k: _answer(None))
    monkeypatch.setattr(
        skill_refinement, "active_plugin_overlay", lambda *a: _answer(None)
    )
    monkeypatch.setattr(plugin_runs, "CredentialPreflight", probe)
    monkeypatch.setattr(plugin_runs, "admit_launch", gate)
    return spec, session


async def test_a_spent_organization_launches_no_plugin_run(monkeypatch) -> None:
    """After the pick and replay checks, the prepaid gate's refusal is the run's
    `balance_exhausted` refusal, which a trigger or Slack order hears, unprobed."""
    probe = AsyncMock()
    gate = AsyncMock(
        side_effect=SpendRefused(
            CeilingDecision(allowed=False, estimated_usd=0.0, reason="no credit")
        )
    )
    spec, session = _jobs_launch(monkeypatch, gate, probe)

    with pytest.raises(PluginRunRefused, match="no credit") as refused:
        await launch_plugin_run(
            session, SimpleNamespace(), None, spec, ADMIN, "review", catalogs=None
        )

    assert refused.value.code == plugin_runs.BALANCE_EXHAUSTED
    gate.assert_awaited_once_with(session, user_id=ADMIN.user_id)
    probe.assert_not_called()
    session.add.assert_not_called()


async def test_a_plugin_run_is_filed_under_the_organization_it_read(
    monkeypatch,
) -> None:
    """The analysis gets the organization the gate read, so a switch mid-request
    cannot move the bill."""
    checked = uuid4()
    probe = MagicMock(return_value=AsyncMock())
    spec, session = _jobs_launch(monkeypatch, AsyncMock(return_value=checked), probe)
    picked = SimpleNamespace(name="m", stored="m")
    monkeypatch.setattr(
        plugin_runs, "credential_health", lambda _key: CredentialHealth.VALID
    )
    monkeypatch.setattr(
        plugin_runs, "admit_role", AsyncMock(return_value=(picked, None))
    )
    lock = AsyncMock()
    monkeypatch.setattr(plugin_runs, "lock_credential_admission_scope", lock)
    monkeypatch.setattr(
        plugin_runs, "_override_credential_refusal", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(live_changes, "notify_benchmark_analyses", AsyncMock())

    analysis = await launch_plugin_run(
        session, MagicMock(), None, spec, ADMIN, "review", catalogs=None
    )

    assert analysis.organization_id == checked
    # Shared, so no plugin run and team retry on the same two keys can deadlock.
    lock.assert_awaited_once_with(session, credential_id="c1", shared=True)
