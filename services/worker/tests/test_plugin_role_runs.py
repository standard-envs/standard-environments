"""A plugin that declares roles runs on one gateway route per role: each role's key is
minted, handed over and revoked on its own, and a plugin with one role is untouched."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from test_cli_model_listing import SALT, _access_expiry, _codex_auth, _jwt
from test_plugin_run_activities import (
    ADMIN,
    EXECUTION,
    OPENAI_KEY,
    FakeGateway,
    FakeJobs,
    FakeSecrets,
    _deps,
    _route_row,
    _seed,
    launch_after_edit,
)
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store

from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    AnalysisRolePick,
    PluginRoleSettings,
    PluginRunGatewayRoute,
    PluginSettings,
    User,
    UserCredential,
)
from ge_api.services import credentials
from ge_api.services.credentials import (
    CredentialUnusable,
    register_credential,
    replace_credential_secret,
    revoke_credential,
)
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_core.plugin_exec import ORDER_ENV, PluginOrder
from ge_core.plugin_exec import CredentialKind as RunCredential
from ge_core.ports.gateway_route import GatewayRoute, GatewayRuntime
from ge_core.run_plugins import plugin, plugins_root, role_route_id
from ge_worker import plugin_runs
from ge_worker.plugin_runs import PluginRunActivities, PluginRunUnavailable, Seen

ANTHROPIC_KEY = "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3
SKILL = "cas:sha256:" + "b" * 64 + "/analyze-runs"


def _write_role_plugin(root: Path, step: str = "") -> None:
    """A minimal one-shot plugin called run-analysis with a reader and a writer role,
    as `[[roles]]` in a manifest declares them, and *step* as its `[step]` table."""
    folder = root / "run-analysis"
    (folder / "src" / "skills" / "go").mkdir(parents=True)
    (folder / "src" / "skills" / "go" / "SKILL.md").write_text("---\nname: go\n---\n")
    (folder / "src" / "scripts").mkdir()
    (folder / "src" / "config").mkdir()
    (folder / "src" / "config" / "rules.toml").write_text(
        'archive_suffixes = [".zip"]\n'
    )
    (folder / "src" / "go.md").write_text("Run {target} into {out} with {model}.\n")
    (folder / "plugin.toml").write_text(
        'name = "run-analysis"\ntitle = "T"\nversion = "1.0.0"\ndescription = "d"\n'
        'targets = ["jobs", "run_group"]\nagent_timeout_sec = 60\n'
        '[skill]\nname = "go"\nentry = "src/skills/go/SKILL.md"\n'
        'include = ["src/scripts"]\n'
        '[inputs]\nfolder = "in"\nomit_suffixes_from = "src/config/rules.toml"\n'
        '[report]\nfolder = "out"\nfiles = ["SUMMARY.md"]\n'
        '[instruction]\ntemplate = "src/go.md"\n'
        '[instruction.target]\njobs = "-j {id}"\nrun_group = "-g {id}"\n'
        '[[roles]]\nname = "reader"\nharnesses = ["codex"]\n'
        '[[roles]]\nname = "writer"\nharnesses = ["claude-code", "codex"]\n' + step
    )
    if step:
        (folder / "src" / "hook").mkdir()
        (folder / "src" / "hook" / "__init__.py").write_text(
            "def after(ctx):\n    pass\n"
        )


@pytest.fixture
def role_plugin(tmp_path, monkeypatch) -> Path:
    """The two-role plugin as the only shipped one."""
    root = tmp_path / "plugins"
    _write_role_plugin(root)
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(root))
    return root


class KeyedGateway(FakeGateway):
    """A gateway that mints a different key for each route, as the real one does."""

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        """The key minted for this route alone."""
        return GatewayRuntime(
            key=f"sk-key-{route.job_id}", base_url="https://gateway.example"
        )


async def _seed_two_roles(sessions, store) -> UUID:  # noqa: ANN001
    """A queued run of the two-role plugin as launch admission writes it: the reader's
    pick on the analysis row, the writer's in `analysis_role_picks`, a route for each
    (`freeze_gateway_route`), and the settings each was copied from."""
    analysis_id = await _seed(sessions, store, routed=False)
    gateway = FakeGateway()
    async with sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        reader = await session.get(UserCredential, analysis.credential_id)
        writer = await register_credential(
            session,
            store,
            user_id=ADMIN,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            secret=ANTHROPIC_KEY,
            salt=SALT,
            label="writer",
            expires_at=_access_expiry(ANTHROPIC_KEY),
        )
        settings = await session.get(PluginSettings, "run-analysis")
        settings.agent = settings.model = settings.credential_id = None
        session.add_all(
            [
                PluginRoleSettings(
                    plugin="run-analysis",
                    role="reader",
                    agent="codex",
                    model="openai/gpt-6-luna",
                    picked_model="gpt-6-luna",
                    agent_options={"reasoning_effort": "high"},
                    credential_id=reader.credential_id,
                ),
                PluginRoleSettings(
                    plugin="run-analysis",
                    role="writer",
                    agent="claude-code",
                    model="anthropic/claude-sonnet-5-5",
                    picked_model="claude-sonnet-5-5",
                    credential_id=writer.credential_id,
                ),
                AnalysisRolePick(
                    analysis_id=analysis_id,
                    role="writer",
                    agent="claude-code",
                    model="anthropic/claude-sonnet-5-5",
                    picked_model="claude-sonnet-5-5",
                    credential_id=writer.credential_id,
                ),
                _route_row(analysis_id, reader, gateway, role="reader"),
            ]
        )
        later = _route_row(analysis_id, writer, gateway, role="writer")
        later.provider = CredentialProvider.ANTHROPIC
        later.protocol = "anthropic_compatible"
        later.model = later.upstream_model = "anthropic/claude-sonnet-5-5"
        later.cli_model = "claude-sonnet-5-5"
        later.deployment_alias = "ge-own-test-claude-sonnet-5-5"
        session.add(later)
    return analysis_id


async def test_each_role_launches_on_its_own_minted_key(
    sessions, store, tmp_path, role_plugin
) -> None:
    """The run's gateway names each role's route by its own id, so the two keys are
    two keys: the first role's is the order's secret, the writer's has a secret of its
    own, and the order carries the writer's route beside the reader's."""
    analysis_id = await _seed_two_roles(sessions, store)
    gateway, jobs, secrets = KeyedGateway(), FakeJobs(), FakeSecrets()
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets), gateway=gateway
    )

    launched = await PluginRunActivities(deps).launch(str(analysis_id), SKILL)

    reader, writer = (role_route_id(analysis_id, name) for name in ("reader", "writer"))
    assert len({reader, writer, analysis_id}) == 3
    assert [(r.job_id, r.model) for r in gateway.prepared] == [
        (reader, "gpt-6-luna"),
        (writer, "claude-sonnet-5-5"),
    ]
    assert secrets.versions[f"ge-plugin-{analysis_id}"] == [f"sk-key-{reader}".encode()]
    assert secrets.versions[f"ge-plugin-{analysis_id}-writer"] == [
        f"sk-key-{writer}".encode()
    ]
    assert launched.extra_secrets == [f"ge-plugin-{analysis_id}-writer"]
    ((env, _),) = jobs.runs
    order = PluginOrder.model_validate_json(env[ORDER_ENV])
    assert (order.cli, order.model, order.credential) == (
        "codex",
        "gpt-6-luna",
        RunCredential.API_KEY,
    )
    ((later,),) = [order.roles]
    assert (later.role, later.cli, later.model, later.credential) == (
        "writer",
        "claude-code",
        "claude-sonnet-5-5",
        RunCredential.API_KEY,
    )
    assert later.gateway_base_url == "https://gateway.example"
    assert later.secret_version.endswith(
        f"/secrets/ge-plugin-{analysis_id}-writer/versions/1"
    )
    async with sessions() as session:
        routes = list(
            await session.scalars(
                sa.select(PluginRunGatewayRoute).order_by(PluginRunGatewayRoute.role)
            )
        )
    assert [(r.role, r.token_id) for r in routes] == [
        ("reader", f"token-{reader}"),
        ("writer", f"token-{writer}"),
    ]
    assert all(r.minted_at is not None for r in routes)


def _signin(account: str, seconds: int = 864_000) -> str:
    """A sign-in for *account*, its refresh token named for it, whose access token ends
    in *seconds*."""
    auth = json.loads(_codex_auth(f"rt-{account}"))
    auth["tokens"]["account_id"] = account
    ends = int(datetime.now(UTC).timestamp()) + seconds
    auth["tokens"]["access_token"] = _jwt(ends)
    return json.dumps(auth)


async def _seed_two_signin_roles(sessions, store) -> tuple[UUID, UUID, UUID]:  # noqa: ANN001
    """As `_seed_two_roles`, with a different sign-in behind each role and no gateway
    route; returns the run, the reader's credential and the writer's."""
    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_signin("acct-reader"),
    )
    async with sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        writer = await register_credential(
            session,
            store,
            user_id=ADMIN,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            secret=_signin("acct-writer"),
            salt=SALT,
            label="writer",
            expires_at=_access_expiry(_signin("acct-writer")),
        )
        settings = await session.get(PluginSettings, "run-analysis")
        reader_id = analysis.credential_id
        settings.agent = settings.model = settings.credential_id = None
        pick = {
            "agent": "codex",
            "model": "openai/gpt-6-luna",
            "picked_model": "gpt-6-luna",
        }
        session.add_all(
            [
                PluginRoleSettings(
                    plugin="run-analysis",
                    role="reader",
                    agent_options={"reasoning_effort": "high"},
                    credential_id=reader_id,
                    **pick,
                ),
                PluginRoleSettings(
                    plugin="run-analysis",
                    role="writer",
                    agent_options={"reasoning_effort": "high"},
                    credential_id=writer.credential_id,
                    **pick,
                ),
                AnalysisRolePick(
                    analysis_id=analysis_id,
                    role="writer",
                    credential_id=writer.credential_id,
                    **pick,
                ),
            ]
        )
    return analysis_id, reader_id, writer.credential_id


async def test_each_role_reads_its_own_sign_in_after_an_edit_replaces_one(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """Two roles on two sign-ins, one edited between the launch's transactions to a
    sign-in with days left: each role is handed its own credential's current secret."""
    from ge_worker import plugin_runs

    analysis_id, _, writer_id = await _seed_two_signin_roles(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await launch_after_edit(
        plugin_runs,
        monkeypatch,
        sessions,
        store,
        writer_id,
        _signin("acct-writer-edited"),
        lambda: activities.launch(str(analysis_id), SKILL),
    )

    handed = {
        role: json.loads(secrets.versions[secret_id][0])["tokens"]["account_id"]
        for role, secret_id in (
            ("reader", f"ge-plugin-{analysis_id}"),
            ("writer", f"ge-plugin-{analysis_id}-writer"),
        )
    }
    assert handed == {"reader": "acct-reader", "writer": "acct-writer-edited"}


async def test_one_roles_due_replaced_sign_in_refuses_the_launch_for_every_role(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """As above, with the edit bringing a sign-in with minutes left: the whole launch is
    refused, nothing is handed to either role and neither credential is stamped."""
    from ge_worker import plugin_runs

    analysis_id, reader_id, writer_id = await _seed_two_signin_roles(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    with pytest.raises(CredentialUnusable, match="start it again"):
        await launch_after_edit(
            plugin_runs,
            monkeypatch,
            sessions,
            store,
            writer_id,
            _signin("acct-writer-edited", 1_800),
            lambda: activities.launch(str(analysis_id), SKILL),
        )

    assert (jobs.runs, secrets.versions) == ([], {})
    async with sessions() as session:
        stamped = [
            (await session.get_one(UserCredential, credential_id)).last_used_at
            for credential_id in (reader_id, writer_id)
        ]
    assert stamped == [None, None]


def _tokens(refresh_token: str) -> httpx.Response:
    """OpenAI's token endpoint answering a refresh with a day-long access token."""
    ends = int(datetime.now(UTC).timestamp()) + 86_400
    return httpx.Response(
        200, json={"access_token": _jwt(ends), "refresh_token": refresh_token}
    )


async def _due(sessions, store, credential_id: UUID, account: str) -> None:  # noqa: ANN001
    """Replace the credential's sign-in with one a minute from expiry, so it is due."""
    async with sessions() as session, session.begin():
        await replace_credential_secret(
            session,
            store,
            credential_id=credential_id,
            user_id=ADMIN,
            secret=_signin(account, 60),
            salt=SALT,
        )


def _answer_refreshes(monkeypatch, handler) -> None:  # noqa: ANN001
    """Send every token request, whichever code path makes it, to *handler*."""
    transport = httpx.MockTransport(handler)

    class Client(httpx.AsyncClient):
        """A client whose requests *handler* answers."""

        def __init__(self, **kwargs: Any) -> None:
            """As httpx's own, over the mock transport."""
            super().__init__(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)


async def test_a_launch_and_the_sweep_refreshing_its_two_sign_ins_both_finish(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """The sweep takes the sign-in the launch refreshes second while the launch is in
    its first one's provider call: Postgres aborts neither, and both finish."""
    analysis_id, reader_id, writer_id = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    await _due(sessions, store, writer_id, "acct-writer")
    tokens = {reader_id: "rt-acct-reader", writer_id: "rt-acct-writer"}
    first: list[UUID] = []
    in_first, sweep_in_other, wants_other = (asyncio.Event() for _ in range(3))
    stage = credentials._stage_credential_refresh

    async def staging(session, store_, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """The real staging, marking when the launch asks for its second sign-in's lock;
        the launch never skips a lock, and the sweep always does."""
        if not kwargs.get("skip_locked"):
            if not first:
                first.append(kwargs["credential_id"])
            elif kwargs["credential_id"] != first[0]:
                wants_other.set()
        return await stage(session, store_, **kwargs)

    async def handler(request: httpx.Request) -> httpx.Response:
        """Hold the launch's first call until the sweep is in the other sign-in's call,
        and hold that call until the launch asks for the other sign-in's lock."""
        token = json.loads(request.content)["refresh_token"]
        if token == tokens[first[0]]:
            in_first.set()
            await sweep_in_other.wait()
        else:
            sweep_in_other.set()
            await wants_other.wait()
        return _tokens(f"{token}-new")

    monkeypatch.setattr(credentials, "_stage_credential_refresh", staging)
    _answer_refreshes(monkeypatch, handler)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    async def sweep() -> object:
        """The worker sweep in its own transaction, once the launch is in its call."""
        await in_first.wait()
        async with sessions() as session, session.begin():
            return await credentials.refresh_expiring_subscription_credentials(
                session, store, within=timedelta(hours=1)
            )

    results = await asyncio.wait_for(
        asyncio.gather(
            activities.launch(str(analysis_id), SKILL), sweep(), return_exceptions=True
        ),
        30,
    )

    assert [repr(r) for r in results if isinstance(r, BaseException)] == []


async def test_a_later_roles_failed_refresh_keeps_the_earlier_roles_rotation(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """The reader's provider answers with a new single-use token and the writer's with a
    503: the launch is refused, and the reader's new token is the one stored."""
    analysis_id, reader_id, writer_id = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    await _due(sessions, store, writer_id, "acct-writer")

    def handler(request: httpx.Request) -> httpx.Response:
        """A new token for the reader, an outage for the writer."""
        token = json.loads(request.content)["refresh_token"]
        if token == "rt-acct-reader":
            return _tokens("rt-reader-new")
        return httpx.Response(503, text="upstream unavailable")

    _answer_refreshes(monkeypatch, handler)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launching = asyncio.ensure_future(activities.launch(str(analysis_id), SKILL))
    await asyncio.wait([launching])

    async with sessions() as session:
        reader = await session.get_one(UserCredential, reader_id)
        stored = json.loads(await store.get(reader.secret_ref))
    assert stored["tokens"]["refresh_token"] == "rt-reader-new"
    with pytest.raises(PluginRunUnavailable, match="could not be refreshed"):
        launching.result()
    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_later_roles_suspended_payer_refuses_before_any_refresh(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """The reader's sign-in is due and whoever pays for the writer is suspended: the
    launch says so, and no provider is asked to refresh anything."""
    analysis_id, reader_id, writer_id = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    async with sessions() as session, session.begin():
        session.add(User(user_id="second-payer", role=Role.ADMIN, is_active=False))
        await session.flush()
        writer = await session.get_one(UserCredential, writer_id)
        writer.user_id = "second-payer"
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each refresh token presented."""
        asked.append(json.loads(request.content)["refresh_token"])
        return _tokens("rt-reader-new")

    _answer_refreshes(monkeypatch, handler)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    with pytest.raises(PluginRunUnavailable, match="payer is suspended"):
        await activities.launch(str(analysis_id), SKILL)

    assert asked == []


async def test_a_launch_of_a_cancelled_run_refreshes_no_sign_in(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """A launch arriving after its run was cancelled starts nothing and asks no
    provider to rotate the run's due sign-in."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    async with sessions() as session, session.begin():
        analysis = await session.get_one(Analysis, analysis_id)
        analysis.status = AnalysisStatus.CANCELLED
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each refresh token presented."""
        asked.append(json.loads(request.content)["refresh_token"])
        return _tokens("rt-reader-new")

    _answer_refreshes(monkeypatch, handler)
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    launched = await activities.launch(str(analysis_id), SKILL)

    assert (launched.execution, jobs.runs, asked) == ("", [], [])


async def test_a_launch_on_another_deployment_refreshes_no_sign_in(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """A worker on this laptop launching a run the VM queued starts nothing, asks no
    provider to rotate the run's due sign-in and leaves its stored token as it was."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    async with sessions() as session, session.begin():
        analysis = await session.get_one(Analysis, analysis_id)
        analysis.deployment = "prod"
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each refresh token presented."""
        asked.append(json.loads(request.content)["refresh_token"])
        return _tokens("rt-reader-new")

    _answer_refreshes(monkeypatch, handler)
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets()), deployment="local-djb"
    )

    launched = await activities.launch(str(analysis_id), SKILL)

    async with sessions() as session:
        reader = await session.get_one(UserCredential, reader_id)
        stored = json.loads(await store.get(reader.secret_ref))
    assert (launched.execution, jobs.runs, asked) == ("", [], [])
    assert stored["tokens"]["refresh_token"] == "rt-acct-reader"


# Review finding shown invalid (split this module past 1,000 lines): these tests share
# its sign-in helpers (_seed_two_signin_roles, _due, _answer_refreshes); the repo sets
# no file-length limit, and the owner ruled the same finding a nit on 2026-11-15.
async def test_a_launch_of_a_stale_plugin_refreshes_no_sign_in(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """A run an older plugin version staged is refused before any provider is asked to
    rotate its due sign-in, so the stored token stays as it was."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    async with sessions() as session, session.begin():
        analysis = await session.get_one(Analysis, analysis_id)
        analysis.producer = f"{analysis.producer.partition('@')[0]}@0.0.0-old"
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each refresh token presented."""
        asked.append(json.loads(request.content)["refresh_token"])
        return _tokens("rt-reader-new")

    _answer_refreshes(monkeypatch, handler)
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    with pytest.raises(PluginRunUnavailable, match="staged this run"):
        await activities.launch(str(analysis_id), SKILL)

    async with sessions() as session:
        reader = await session.get_one(UserCredential, reader_id)
        stored = json.loads(await store.get(reader.secret_ref))
    assert (jobs.runs, asked) == ([], [])
    # Review finding shown invalid: `asked` sees only refreshes made through the
    # patched client; the stored token also catches a rotation made any other way.
    # That preface is CLAUDE.md Code rule 2's marker for a refuted finding; it stays.
    assert stored["tokens"]["refresh_token"] == "rt-acct-reader"


async def test_a_launch_of_a_switched_off_plugin_refreshes_no_sign_in(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """A run queued before an admin switched its plugin off is refused before any
    provider is asked to rotate its due sign-in, so the stored token stays as it was."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    async with sessions() as session, session.begin():
        settings = await session.get_one(PluginSettings, "run-analysis")
        settings.launch = PluginLaunch.OFF
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each refresh token presented."""
        asked.append(json.loads(request.content)["refresh_token"])
        return _tokens("rt-reader-new")

    _answer_refreshes(monkeypatch, handler)
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    with pytest.raises(PluginRunUnavailable, match="switched this plugin off"):
        await activities.launch(str(analysis_id), SKILL)

    async with sessions() as session:
        reader = await session.get_one(UserCredential, reader_id)
        stored = json.loads(await store.get(reader.secret_ref))
    assert (jobs.runs, asked) == ([], [])
    assert stored["tokens"]["refresh_token"] == "rt-acct-reader"


async def test_two_roles_on_one_due_sign_in_rotate_it_once_and_both_get_it(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """Both roles pick the reader's due sign-in: its provider is asked once, and each
    role is handed the access token that one refresh returned."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    async with sessions() as session, session.begin():
        for row in (
            await session.get_one(AnalysisRolePick, (analysis_id, "writer")),
            await session.get_one(PluginRoleSettings, ("run-analysis", "writer")),
        ):
            row.credential_id = reader_id
    await _due(sessions, store, reader_id, "acct-reader")
    asked: list[str] = []
    returned: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each refresh token presented and the access token answered."""
        asked.append(json.loads(request.content)["refresh_token"])
        response = _tokens("rt-reader-new")
        returned.append(response.json()["access_token"])
        return response

    _answer_refreshes(monkeypatch, handler)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await activities.launch(str(analysis_id), SKILL)

    handed = [
        json.loads(secrets.versions[secret_id][0])["tokens"]["access_token"]
        for secret_id in (f"ge-plugin-{analysis_id}", f"ge-plugin-{analysis_id}-writer")
    ]
    assert asked == ["rt-acct-reader"]
    assert handed == returned * 2


async def test_two_launches_on_one_due_sign_in_both_start_on_its_one_rotation(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """Two runs launch at once on the reader's due sign-in: the second waits on the
    first's refresh instead of being refused, and both start on that one rotation."""
    first_id, reader_id, writer_id = await _seed_two_signin_roles(sessions, store)
    async with sessions() as session, session.begin():
        first = await session.get_one(Analysis, first_id)
        second = Analysis(
            target_kind=first.target_kind,
            producer=first.producer,
            submitted_by=first.submitted_by,
            status=AnalysisStatus.QUEUED,
            agent=first.agent,
            model=first.model,
            picked_model=first.picked_model,
            effort=first.effort,
            credential_id=reader_id,
        )
        session.add(second)
        await session.flush()
        session.add(
            AnalysisRolePick(
                analysis_id=second.analysis_id,
                role="writer",
                agent="codex",
                model="openai/gpt-6-luna",
                picked_model="gpt-6-luna",
                credential_id=writer_id,
            )
        )
        second_id = second.analysis_id
    await _due(sessions, store, reader_id, "acct-reader")
    staged: list[UUID] = []
    second_stages = asyncio.Event()
    stage = credentials._stage_credential_refresh

    async def staging(session, store_, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """The real staging, marking when the second launch asks for the lock."""
        staged.append(kwargs["credential_id"])
        if len(staged) == 2:
            second_stages.set()
        return await stage(session, store_, **kwargs)

    asked: list[str] = []
    returned: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        """Hold the first refresh until the other launch stages the same sign-in."""
        asked.append(json.loads(request.content)["refresh_token"])
        await second_stages.wait()
        response = _tokens("rt-reader-new")
        returned.append(response.json()["access_token"])
        return response

    monkeypatch.setattr(credentials, "_stage_credential_refresh", staging)
    _answer_refreshes(monkeypatch, handler)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    results = await asyncio.wait_for(
        asyncio.gather(
            activities.launch(str(first_id), SKILL),
            activities.launch(str(second_id), SKILL),
            return_exceptions=True,
        ),
        30,
    )

    assert [repr(r) for r in results if isinstance(r, BaseException)] == []
    handed = {
        json.loads(secrets.versions[f"ge-plugin-{run}"][0])["tokens"]["access_token"]
        for run in (first_id, second_id)
    }
    assert (asked, handed, len(jobs.runs)) == (["rt-acct-reader"], set(returned), 2)


async def test_a_revoke_during_a_launchs_refresh_finishes_and_starts_nothing(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """The reader's sign-in is revoked while the launch's refresh of it waits on its
    provider: both finish, the run stays cancelled, and nothing is handed or started."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    in_call, revoked = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        """Hold the refresh until the revoke has committed."""
        in_call.set()
        await revoked.wait()
        return _tokens("rt-reader-new")

    async def revoke() -> None:
        """Revoke the reader's sign-in once its refresh is in flight."""
        await in_call.wait()
        async with sessions() as session, session.begin():
            await revoke_credential(
                session, store, credential_id=reader_id, user_id=ADMIN
            )
        revoked.set()

    _answer_refreshes(monkeypatch, handler)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launch, revoking = await asyncio.wait_for(
        asyncio.gather(
            activities.launch(str(analysis_id), SKILL), revoke(), return_exceptions=True
        ),
        30,
    )

    async with sessions() as session:
        status = (await session.get_one(Analysis, analysis_id)).status
    assert revoking is None
    assert repr(launch) == repr(
        CredentialUnusable("credential changed or was revoked during refresh")
    )
    assert (status, jobs.runs, secrets.versions) == (AnalysisStatus.CANCELLED, [], {})


async def test_a_due_replacement_committed_after_the_batch_refuses_the_launch(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """An edit replaces the reader's sign-in, just rotated, with a due one before the
    launch reads it: the launch refuses rather than starting on the unrefreshed one."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    await _due(sessions, store, reader_id, "acct-reader")
    batch = plugin_runs.refresh_due_sign_ins

    async def batch_then_edit(*args: Any, **kwargs: Any) -> dict[UUID, str]:
        """The real batch, then an edit committing a due sign-in on the reader."""
        published = await batch(*args, **kwargs)
        await _due(sessions, store, reader_id, "acct-reader-edited")
        return published

    monkeypatch.setattr(plugin_runs, "refresh_due_sign_ins", batch_then_edit)
    _answer_refreshes(monkeypatch, lambda request: _tokens("rt-reader-new"))
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    with pytest.raises(PluginRunUnavailable, match="could not be refreshed"):
        await activities.launch(str(analysis_id), SKILL)
    assert jobs.runs == []


async def test_a_refused_refresh_of_a_sign_in_with_no_known_expiry_says_log_in(
    sessions, store, tmp_path, role_plugin, monkeypatch
) -> None:
    """The provider refuses the refresh of a sign-in whose expiry is unknown: the launch
    is refused, and the reason tells the user a new login fixes a repeated refusal."""
    analysis_id, reader_id, _ = await _seed_two_signin_roles(sessions, store)
    async with sessions() as session, session.begin():
        reader = await session.get_one(UserCredential, reader_id)
        reader.expires_at = None

    def handler(request: httpx.Request) -> httpx.Response:
        """The provider's answer to a spent refresh token."""
        return httpx.Response(400, json={"error": "invalid_grant"})

    _answer_refreshes(monkeypatch, handler)
    jobs = FakeJobs()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    with pytest.raises(PluginRunUnavailable, match="log in again if this repeats"):
        await activities.launch(str(analysis_id), SKILL)
    assert jobs.runs == []


async def test_a_finish_revokes_each_roles_key_and_deletes_each_roles_secret(
    sessions, store, tmp_path, role_plugin
) -> None:
    """Filing the run releases both routes on their own and deletes both secrets, and a
    retried finish revokes nothing twice."""
    analysis_id = await _seed_two_roles(sessions, store)
    gateway, jobs, secrets = KeyedGateway(), FakeJobs(), FakeSecrets()
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets), gateway=gateway
    )
    activities = PluginRunActivities(deps)
    launched = await activities.launch(str(analysis_id), SKILL)
    seen = Seen(state=ExecutionState.FAILED, message="exit 1")

    for _ in range(2):
        await activities.finish(str(analysis_id), seen, launched)

    assert {r.key_alias for r in gateway.released} == {
        f"ge-job-{role_route_id(analysis_id, name)}" for name in ("reader", "writer")
    }
    assert len(gateway.released) == 2
    assert set(secrets.deleted) == {
        f"ge-plugin-{analysis_id}",
        f"ge-plugin-{analysis_id}-writer",
    }
    async with sessions() as session:
        released = list(
            await session.scalars(sa.select(PluginRunGatewayRoute.released_at))
        )
    assert len(released) == 2 and all(at is not None for at in released)


async def test_a_roles_failed_revoke_leaves_only_its_route_for_the_reconcile(
    sessions, store, tmp_path, role_plugin
) -> None:
    """One role's key that cannot be revoked is ended and unreleased for the worker's
    reconcile; the other role's key is revoked and released as usual."""

    class WriterUnreachable(KeyedGateway):
        """A gateway that cannot revoke the writer's key."""

        async def release(self, route: GatewayRoute) -> None:
            """Fail the writer's revoke."""
            if route.job_id == role_route_id(analysis_id, "writer"):
                raise OSError("gateway unavailable")
            await super().release(route)

    analysis_id = await _seed_two_roles(sessions, store)
    gateway = WriterUnreachable()
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()), gateway=gateway
    )

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )

    async with sessions() as session:
        reader = await session.get(PluginRunGatewayRoute, (analysis_id, "reader"))
        writer = await session.get(PluginRunGatewayRoute, (analysis_id, "writer"))
    assert (reader.ended_at is not None, reader.released_at is not None) == (True, True)
    assert (writer.ended_at is not None, writer.released_at is not None) == (
        True,
        False,
    )


async def test_the_release_step_names_only_the_role_whose_key_is_still_live(
    sessions, store, tmp_path, role_plugin
) -> None:
    """One role's refused revoke fails the step for that role alone, after the other
    role's key was released and its row saved; the retry revokes only the writer."""

    class WriterRefused(KeyedGateway):
        """A gateway that refuses the writer's revoke until told otherwise."""

        refuse = True

        async def release(self, route: GatewayRoute) -> None:
            """Refuse the writer's key while `refuse` holds."""
            if self.refuse and route.job_id == role_route_id(analysis_id, "writer"):
                raise OSError("gateway unavailable")
            await super().release(route)

    analysis_id = await _seed_two_roles(sessions, store)
    gateway = WriterRefused()
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()), gateway=gateway
    )
    activities = PluginRunActivities(deps)

    with pytest.raises(RuntimeError, match="writer"):
        await activities.release_gateway(str(analysis_id))
    async with sessions() as session:
        reader = await session.get(PluginRunGatewayRoute, (analysis_id, "reader"))
    assert reader is not None and reader.released_at is not None
    gateway.refuse = False
    await activities.release_gateway(str(analysis_id))

    assert [r.job_id for r in gateway.released] == [
        role_route_id(analysis_id, "reader"),
        role_route_id(analysis_id, "writer"),
    ]


async def test_a_later_roles_suspended_payer_stops_a_run_already_executing(
    sessions, store, tmp_path, role_plugin
) -> None:
    """The next look reads every role's payer, so a suspension of whoever pays for the
    writer's key stops the run as the first role's would."""
    analysis_id = await _seed_two_roles(sessions, store)
    other = "second-payer"
    async with sessions() as session, session.begin():
        session.add(User(user_id=other, role=Role.ADMIN, is_active=True))
        await session.flush()
        pick = await session.get(AnalysisRolePick, (analysis_id, "writer"))
        credential = await session.get(UserCredential, pick.credential_id)
        credential.user_id = other
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(
        dataclasses.replace(
            _deps(sessions, store, tmp_path, jobs, secrets), gateway=KeyedGateway()
        )
    )
    launched = await activities.launch(str(analysis_id), SKILL)
    seen = await activities.poll(str(analysis_id), launched.execution)
    assert (seen.state, jobs.cancelled) == (ExecutionState.RUNNING, [])
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(User).where(User.user_id == other).values(is_active=False)
        )

    seen = await activities.poll(str(analysis_id), launched.execution)

    assert (seen.state, jobs.cancelled) == (ExecutionState.CANCELLED, [EXECUTION])


async def test_a_stepped_plugins_order_carries_the_workers_project(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A trusted step names accounts by project ID, so its order carries the worker's
    project, whatever project the CAS is in."""
    root = tmp_path / "plugins"
    _write_role_plugin(root, step='[step]\nafter = "src/hook:after"\n')
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(root))
    analysis_id = await _seed_two_roles(sessions, store)
    gateway, jobs, secrets = KeyedGateway(), FakeJobs(), FakeSecrets()
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets),
        gateway=gateway,
        cas_project="cas-project",
        secret_project="job-project",
    )

    await PluginRunActivities(deps).launch(str(analysis_id), SKILL)

    ((env, _),) = jobs.runs
    order = PluginOrder.model_validate_json(env[ORDER_ENV])
    assert (order.secret_project, order.cas_project) == ("job-project", "cas-project")


@pytest.mark.parametrize(
    ("kind", "secret", "gateway_field"),
    [
        (CredentialKind.API_KEY, OPENAI_KEY, True),
        (CredentialKind.OAUTH_SUBSCRIPTION, None, False),
    ],
)
async def test_a_one_role_plugins_order_is_written_exactly_as_before_roles(
    sessions, store, tmp_path, kind, secret, gateway_field
) -> None:
    """A plugin with no roles sends the order it always sent, byte for byte: the same
    fields in the same order, and neither `roles` nor, for a sign-in, a gateway field,
    so a job image older than either still reads it."""
    from test_cli_model_listing import _codex_auth

    analysis_id = await _seed(
        sessions,
        store,
        kind=kind,
        secret=secret or _codex_auth("rt-seeded"),
    )
    gateway, jobs, secrets = FakeGateway(), FakeJobs(), FakeSecrets()
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets), gateway=gateway
    )

    await PluginRunActivities(deps).launch(str(analysis_id), SKILL)

    ((env, _),) = jobs.runs
    root = plugins_root()
    assert root is not None
    version = plugin("run-analysis", root).version
    expected = (
        f'{{"analysis_id":"{analysis_id}","plugin":"run-analysis","version":"{version}"'
        ',"target":"jobs","target_ids":[],'
        f'"skill":"{SKILL}","cli":"codex","model":"gpt-6-luna","effort":"high",'
        f'"credential":"{"api_key" if gateway_field else "signin"}",'
        f'"secret_version":"projects/p/secrets/ge-plugin-{analysis_id}/versions/1",'
        '"cas_bucket":"cas-bucket","cas_project":"p"'
        + (',"gateway_base_url":"https://gateway.example"' if gateway_field else "")
        + "}"
    )
    assert env[ORDER_ENV] == expected
