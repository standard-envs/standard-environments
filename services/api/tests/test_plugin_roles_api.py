"""A plugin that declares roles is picked role by role: an admin saves a pick for each,
a launch freezes one pick and one gateway route per role, and a role's credential stops
or withdraws a run as the first role's does."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from analyses_api_support import OWNER, _custom_run_group, _job
from test_plugin_runs_api import (
    ADMIN,
    ANTHROPIC_KEY,
    CODEX_PICK,
    _credential,
    _launch,
    _options,
)
from test_plugin_runs_api import _catalog_admits_the_model as _catalog_admits_the_model
from test_plugin_runs_api import (
    _deployment_has_its_gateway as _deployment_has_its_gateway,
)

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisRolePick,
    PluginRoleSettings,
    PluginRunGatewayRoute,
    PluginSettings,
)
from ge_api.services import plugin_runs
from ge_api.testing import as_user
from ge_core.models.credential import CredentialProvider
from ge_core.run_plugins import role_route_id

CLAUDE_PICK = {
    "agent": "claude-code",
    "model": "anthropic/claude-sonnet-5-5",
    "picked_model": "claude-sonnet-5-5",
    "agent_options": {},
}


def _write_role_plugin(root: Path) -> None:
    """A minimal one-shot plugin called run-analysis with a reader and a writer role,
    as `[[roles]]` in a manifest declares them."""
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
        '[[roles]]\nname = "writer"\nharnesses = ["claude-code", "codex"]\n'
    )


@pytest.fixture(autouse=True)
def _two_role_plugin(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """The two-role plugin as the only shipped one."""
    root = tmp_path / "plugins"
    _write_role_plugin(root)
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(root))


async def _put(client, roles: dict, *, launch: str = "everyone", **top):  # noqa: ANN001, ANN003, ANN202
    """PUT the admin's settings for the two-role plugin."""
    return await client.put(
        "/settings/plugins/run-analysis",
        json={"launch": launch, "roles": roles, **top},
        headers=as_user(ADMIN),
    )


async def _set_up_roles(client) -> tuple[str, str]:  # noqa: ANN001
    """The reader on the admin's OpenAI key (codex) and the writer on their Anthropic
    key (claude-code), saved for Admins only; their two credential ids."""
    reader = await _credential(client)
    writer = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, kind="api_key"
    )
    saved = await _put(
        client,
        {
            "reader": {**CODEX_PICK, "credential_id": reader},
            "writer": {**CLAUDE_PICK, "credential_id": writer},
        },
        launch="admins",
    )
    assert saved.status_code == 200, saved.text
    return reader, writer


async def test_an_admin_saves_a_pick_for_each_role_and_reads_each_back(
    client, session, users
) -> None:
    """Each role keeps its own harness, model, options and credential; the plugin row
    keeps only who may launch it."""
    reader, writer = await _set_up_roles(client)

    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert listed.status_code == 200, listed.text
    (plugin,) = listed.json()
    assert (plugin["agent"], plugin["model"], plugin["credential_id"]) == (
        None,
        None,
        None,
    )
    by_role = {role["role"]: role for role in plugin["roles"]}
    assert list(by_role) == ["reader", "writer"]
    assert (by_role["reader"]["agent"], by_role["reader"]["clis"]) == (
        "codex",
        ["codex"],
    )
    assert by_role["reader"]["agent_options"] == {"reasoning_effort": "high"}
    assert (
        by_role["writer"]["agent"],
        by_role["writer"]["model"],
        by_role["writer"]["credential_id"],
        by_role["writer"]["clis"],
    ) == (
        "claude-code",
        "anthropic/claude-sonnet-5-5",
        writer,
        ["claude-code", "codex"],
    )
    assert by_role["reader"]["credential_id"] == reader
    saved = await session.scalars(sa.select(PluginRoleSettings))
    assert {row.role for row in saved} == {"reader", "writer"}


async def test_a_role_saved_on_a_cross_provider_key_reads_back_as_a_gateway_route(
    client, users
) -> None:
    """Codex on an Anthropic key is a gateway pick for that role, so the picker reopens
    on it, as a plugin's one pick does."""
    reader = await _credential(
        client, provider="anthropic", secret=ANTHROPIC_KEY, kind="api_key"
    )
    writer = await _credential(client)
    saved = await _put(
        client,
        {
            "reader": {
                "agent": "codex",
                "model": "anthropic/claude-sonnet-5-5",
                "picked_model": "anthropic/claude-sonnet-5-5",
                "credential_id": reader,
            },
            "writer": {**CODEX_PICK, "credential_id": writer},
        },
    )
    assert saved.status_code == 200, saved.text

    (plugin,) = (await client.get("/settings/plugins", headers=as_user(ADMIN))).json()

    assert [role["gateway"] for role in plugin["roles"]] == ["litellm", None]


@pytest.mark.parametrize(
    ("roles", "top", "refused"),
    [
        ({"editor": CODEX_PICK}, {}, "has no role editor"),
        ({"reader": CLAUDE_PICK}, {}, "cannot take the reader role"),
        ({}, CODEX_PICK, "picked role by role"),
    ],
)
async def test_a_role_pick_the_manifest_does_not_allow_is_refused(
    client, users, roles, top, refused
) -> None:
    """A role the plugin does not declare, a harness its manifest does not list for the
    role, and a pick on the plugin itself are refused, and nothing is saved."""
    credential = await _credential(client)
    roles = {
        name: {**pick, "credential_id": credential} for name, pick in roles.items()
    }
    top = {**top, **({"credential_id": credential} if top else {})}

    response = await _put(client, roles, **top)

    assert response.status_code == 422, response.text
    assert refused in response.json()["detail"]


async def test_a_role_saved_on_another_admins_credential_is_refused(
    client, users
) -> None:
    """Each role's credential must be the saving admin's own, as a one-pick plugin's."""
    other = await _credential(client, user="dev-lab")

    response = await _put(client, {"reader": {**CODEX_PICK, "credential_id": other}})

    assert response.status_code == 422, response.text


async def test_a_plugin_waits_until_every_role_is_picked(
    client, session, users
) -> None:
    """A run needs all its roles: with one role unpicked the plugin is not set up, and a
    launch is refused with nothing queued."""
    reader = await _credential(client)
    saved = await _put(
        client, {"reader": {**CODEX_PICK, "credential_id": reader}}, launch="admins"
    )
    assert saved.status_code == 200, saved.text
    group_id = (await _custom_run_group(session, OWNER)).group_id

    assert await _options(client, ADMIN) == "not_set_up"
    launched = await _launch(client, ADMIN, group_id=group_id)

    assert launched.status_code == 409, launched.text
    assert launched.json()["detail"]["code"] == "not_set_up"
    assert await session.scalar(sa.select(sa.func.count()).select_from(Analysis)) == 0


async def test_a_launch_freezes_one_pick_and_one_gateway_route_per_role(
    client, session, users
) -> None:
    """The first role's pick is the analysis row's, the writer's a row of its own, and
    each has a route that `freeze_gateway_route` names by the role's own id."""
    reader, writer = await _set_up_roles(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    launched = await _launch(client, ADMIN, group_id=group_id)

    assert launched.status_code == 201, launched.text
    analysis_id = UUID(launched.json()["analysis_id"])
    analysis = await session.get(Analysis, analysis_id)
    assert (analysis.agent, analysis.model, analysis.picked_model, analysis.effort) == (
        "codex",
        "openai/gpt-6-luna",
        "gpt-6-luna",
        "high",
    )
    assert str(analysis.credential_id) == reader
    pick = await session.get(AnalysisRolePick, (analysis_id, "writer"))
    assert (pick.agent, pick.model, pick.picked_model, str(pick.credential_id)) == (
        "claude-code",
        "anthropic/claude-sonnet-5-5",
        "claude-sonnet-5-5",
        writer,
    )
    routes = {
        route.role: route
        for route in await session.scalars(sa.select(PluginRunGatewayRoute))
    }
    assert set(routes) == {"reader", "writer"}
    for role, upstream in (("reader", "openai"), ("writer", "anthropic")):
        route = routes[role]
        route_id = role_route_id(analysis_id, role)
        assert route.run_id == analysis_id and route.route_id == route_id
        assert route.key_alias == f"ge-job-{route_id}"
        assert route.secret_ref == f"gateway-secret:{route_id}"
        assert route.provider is CredentialProvider(upstream)
    assert (routes["reader"].protocol, routes["writer"].protocol) == (
        "openai_compatible",
        "anthropic_compatible",
    )
    assert routes["reader"].key_alias != routes["writer"].key_alias


async def test_a_queued_run_stops_when_a_later_roles_credential_was_withdrawn(
    client, session, users
) -> None:
    """Settings never change a queued run's pick, but a role pointed at another
    credential since the click withdraws the one the run was queued with, whichever
    role it is."""
    await _set_up_roles(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = UUID(
        (await _launch(client, ADMIN, group_id=group_id)).json()["analysis_id"]
    )
    analysis = await session.get(Analysis, analysis_id)
    assert (
        await plugin_runs.queued_run_refusal(session, analysis, "run-analysis") is None
    )

    replacement = await _credential(
        client,
        provider="anthropic",
        secret=ANTHROPIC_KEY + "z",
        kind="api_key",
        label="replacement_key",
    )
    changed = await _put(
        client,
        {
            "reader": {**CODEX_PICK, "credential_id": str(analysis.credential_id)},
            "writer": {**CLAUDE_PICK, "credential_id": replacement},
        },
        launch="admins",
    )
    assert changed.status_code == 200, changed.text
    session.expire_all()
    analysis = await session.get(Analysis, analysis_id)

    assert await plugin_runs.queued_run_refusal(session, analysis, "run-analysis") == (
        "an admin withdrew the credential this run was queued with"
    )


async def test_revoking_a_later_roles_credential_cancels_the_run(
    client, session, users
) -> None:
    """A run spending the writer's key stops when that key is revoked, as one spending
    the first role's does."""
    _, writer = await _set_up_roles(client)
    job = await _job(session, OWNER)
    launched = await _launch(client, ADMIN, job_ids=[job.job_id])
    assert launched.status_code == 201, launched.text

    revoked = await client.delete(
        f"/settings/credentials/{writer}", headers=as_user(ADMIN)
    )

    assert revoked.status_code in (200, 204), revoked.text
    session.expire_all()
    row = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert row is not None and row.status == AnalysisStatus.CANCELLED


async def test_a_route_written_with_no_route_id_takes_its_run_id(
    client, session, users
) -> None:
    """Migrations run before the deploy, so the API still serving writes a route with
    no `route_id`; that row must land, named as a default-role route is."""
    await _set_up_roles(client)
    job = await _job(session, OWNER)
    launched = await _launch(client, ADMIN, job_ids=[job.job_id])
    assert launched.status_code == 201, launched.text
    table = PluginRunGatewayRoute.__table__
    frozen = (await session.execute(sa.select(table).limit(1))).mappings().one()
    written = {
        name: getattr(value, "value", value)
        for name, value in frozen.items()
        if name != "route_id"
    }
    await session.execute(sa.delete(table).where(table.c.run_id == written["run_id"]))

    # Raw SQL: the model's own default would fill the column an old writer leaves out.
    columns = ", ".join(written)
    binds = ", ".join(f":{name}" for name in written)
    await session.execute(
        sa.text(f"INSERT INTO {table.name} ({columns}) VALUES ({binds})"), written
    )

    stored = await session.scalar(
        sa.select(table.c.route_id).where(table.c.run_id == written["run_id"])
    )
    assert stored == written["run_id"]


async def test_a_role_offers_only_the_harnesses_its_plugin_can_run(
    client, session, users, tmp_path
) -> None:
    """A role naming the graph runner does not offer it when the plugin ships no graph,
    since saving that pick is refused."""
    manifest = tmp_path / "plugins" / "run-analysis" / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'harnesses = ["claude-code", "codex"]',
            'harnesses = ["langgraph", "claude-code"]',
        )
    )

    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert listed.status_code == 200, listed.text
    writer = next(r for r in listed.json()[0]["roles"] if r["role"] == "writer")
    assert writer["clis"] == ["claude-code"]


async def test_a_plugin_with_no_roles_keeps_its_one_pick_in_its_settings(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """Without `[[roles]]` the pick stays on the plugin's own row, roles are refused,
    and a launch freezes the one route under the default role."""
    solo = tmp_path / "solo"
    _write_role_plugin(solo)
    manifest = solo / "run-analysis" / "plugin.toml"
    manifest.write_text(manifest.read_text().split("[[roles]]")[0])
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(solo))
    credential = await _credential(client)

    refused = await _put(
        client, {"reader": {**CODEX_PICK, "credential_id": credential}}
    )
    saved = await client.put(
        "/settings/plugins/run-analysis",
        json={"launch": "admins", **CODEX_PICK, "credential_id": credential},
        headers=as_user(ADMIN),
    )

    assert refused.status_code == 422 and "no role reader" in refused.text
    assert saved.status_code == 200, saved.text
    assert saved.json()["roles"] == []
    row = await session.get(PluginSettings, "run-analysis")
    assert (row.agent, str(row.credential_id)) == ("codex", credential)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = UUID(
        (await _launch(client, ADMIN, group_id=group_id)).json()["analysis_id"]
    )
    routes = list(await session.scalars(sa.select(PluginRunGatewayRoute)))
    assert [(r.run_id, r.role, r.route_id) for r in routes] == [
        (analysis_id, "default", analysis_id)
    ]


async def test_on_everyone_each_role_runs_on_the_launchers_own_pick(
    client, session, users
) -> None:
    """A launcher picks every role for themselves; the run freezes those credentials,
    the admin's are not used, and a launcher with one role picked is refused."""
    admins = await _credential(client)
    opened = await _put(client, {"reader": {**CODEX_PICK, "credential_id": admins}})
    assert opened.status_code == 200, opened.text
    reader = await _credential(client, OWNER)
    writer = await _credential(
        client, OWNER, provider="anthropic", secret=ANTHROPIC_KEY, kind="api_key"
    )
    group_id = (await _custom_run_group(session, OWNER)).group_id

    async def pick(roles: dict) -> None:
        """Save OWNER's own picks by role."""
        saved = await client.put(
            "/settings/plugins/mine/run-analysis",
            json={"roles": roles},
            headers=as_user(OWNER),
        )
        assert saved.status_code == 200, saved.text

    await pick({"reader": {**CODEX_PICK, "credential_id": reader}})
    partly = await _options(client)
    await pick(
        {
            "reader": {**CODEX_PICK, "credential_id": reader},
            "writer": {**CLAUDE_PICK, "credential_id": writer},
        }
    )
    launched = await _launch(client, group_id=group_id)

    assert partly == "not_picked"
    assert launched.status_code == 201, launched.text
    analysis_id = UUID(launched.json()["analysis_id"])
    row = await session.get(Analysis, analysis_id)
    later = await session.get(AnalysisRolePick, (analysis_id, "writer"))
    assert row is not None and str(row.credential_id) == reader
    assert later is not None and str(later.credential_id) == writer


async def test_a_queued_run_missing_a_newly_declared_role_is_refused(
    client, session, users
) -> None:
    """A role declared while a run waits has no frozen pick, so the run stops with a
    refusal the launcher can act on, not an error inside the worker."""
    reader = await _credential(client, OWNER)
    writer = await _credential(
        client, OWNER, provider="anthropic", secret=ANTHROPIC_KEY, kind="api_key"
    )
    group_id = (await _custom_run_group(session, OWNER)).group_id
    saved = await client.put(
        "/settings/plugins/mine/run-analysis",
        json={
            "roles": {
                "reader": {**CODEX_PICK, "credential_id": reader},
                "writer": {**CLAUDE_PICK, "credential_id": writer},
            }
        },
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    launched = await _launch(client, group_id=group_id)
    assert launched.status_code == 201, launched.text
    analysis_id = UUID(launched.json()["analysis_id"])
    row = await session.get(Analysis, analysis_id)
    later = await session.get(AnalysisRolePick, (analysis_id, "writer"))
    assert row is not None and later is not None
    await session.delete(later)
    await session.flush()

    refusal = await plugin_runs.queued_run_refusal(session, row, "run-analysis")

    assert refusal == plugin_runs._REFUSALS["not_picked"]
