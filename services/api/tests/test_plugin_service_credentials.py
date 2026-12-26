"""The Settings plugin routes keep service references separate from role picks."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from credential_vault_support import stored_key
from fastapi import FastAPI
from selected_reads_support import passes, selected_rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql.dml import OnConflictDoUpdate

from ge_api import deps
from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import PluginSettings, UserPluginCredential, UserPluginPick
from ge_api.routers import settings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role

PLUGIN = "workflow-refinement"
OWN_URL = f"/settings/plugins/mine/{PLUGIN}"
ADMIN_URL = f"/settings/plugins/{PLUGIN}"
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
NOW = datetime(2026, 12, 26, tzinfo=UTC)


class SettingsPage:
    """Mount the actual routes over a session of synthetic credential and pick rows."""

    def __init__(self, who: Principal) -> None:
        """Start with an Everyone card, the caller's keys and an existing model pick."""
        self.who = who
        self.card = PluginSettings(
            plugin=PLUGIN, launch=PluginLaunch.EVERYONE, updated_at=NOW
        )
        model_key = stored_key(user_id=who.user_id, secret_ref="synthetic model ref")
        self.linear = stored_key(
            CredentialProvider.LINEAR,
            user_id=who.user_id,
            secret_ref="synthetic service ref",
        )
        self.model_pick = UserPluginPick(
            user_id=who.user_id,
            plugin=PLUGIN,
            role="agent",
            agent="codex",
            model="gpt-6-luna",
            picked_model="gpt-6-luna",
            agent_options={"reasoning_effort": "high"},
            credential_id=model_key.credential_id,
            via_gateway=False,
            updated_at=NOW,
        )
        self.rows: list[Any] = [self.card, model_key, self.linear, self.model_pick]
        self.writes: list[str] = []

    async def get(self, entity: type, key: Any, **_: Any) -> Any:
        """Find the row by its actual primary key."""
        primary = sa.inspect(entity).primary_key
        return next(
            (
                row
                for row in self.rows
                if isinstance(row, entity)
                and tuple(getattr(row, column.key) for column in primary) == (key,)
            ),
            None,
        )

    async def scalars(self, statement: Any) -> list[Any]:
        """Apply the production select's filters to the synthetic rows."""
        return [row[0] for row in selected_rows(statement, self.rows, now=NOW)]

    async def execute(self, statement: Any) -> None:
        """Apply the DELETE predicate or INSERT's conflict key and updated values."""
        entity = statement.entity_description["entity"]
        self.writes.append(statement.table.name)
        if isinstance(statement, sa.sql.Delete):
            self.rows = [
                row
                for row in self.rows
                if not isinstance(row, entity) or not passes(row, statement)
            ]
            return
        assert isinstance(statement, sa.sql.Insert)
        values = statement.compile(dialect=postgresql.dialect()).params
        conflict = statement._post_values_clause
        assert isinstance(conflict, OnConflictDoUpdate)
        target = conflict.inferred_target_elements
        assert set(target) == {column.key for column in sa.inspect(entity).primary_key}
        existing = next(
            (
                row
                for row in self.rows
                if isinstance(row, entity)
                and all(getattr(row, name) == values[name] for name in target)
            ),
            None,
        )
        if existing is None:
            self.rows.append(
                entity(
                    **{
                        column.key: values[column.key]
                        for column in statement.table.columns
                    }
                )
            )
        else:
            for name, value in conflict.update_values_to_set:
                setattr(existing, name, value)

    async def call(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Make a request under the current fixture account."""
        app = FastAPI()
        app.include_router(settings.router)
        app.dependency_overrides = {
            deps.get_current_user: lambda: self.who,
            deps.get_session: lambda: self,
            deps.get_services: lambda: None,
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(method, url, **kwargs)


@pytest.mark.parametrize(("who", "url"), [(OWNER, OWN_URL), (ADMIN, ADMIN_URL)])
async def test_a_linear_only_save_preserves_the_model(who: Principal, url: str) -> None:
    """A Linear-only save keeps the model, options and current access switch."""
    page = SettingsPage(who)
    if who == ADMIN:
        page.card.launch = PluginLaunch.ADMINS
    pick = {"linear": str(page.linear.credential_id)}

    response = await page.call("PUT", url, json={"service_credential_picks": pick})

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["service_credential_picks"] == pick
    assert answer["launch"] == page.card.launch.value
    assert answer["roles"][0]["model"] == "gpt-6-luna"
    assert answer["roles"][0]["agent_options"] == {"reasoning_effort": "high"}
    assert page.writes == ["user_plugin_credentials"]
    assert page.card.updated_at == NOW
    assert "synthetic service ref" not in response.text


@pytest.mark.parametrize("changed", ["empty", "legacy", "new"])
async def test_a_model_edit_leaves_an_unavailable_linear_pick(changed: str) -> None:
    """Only an explicit service slot update changes its retained reference."""
    page = SettingsPage(OWNER)
    page.linear.revoked_at = NOW
    page.rows.append(
        UserPluginCredential(
            user_id=OWNER.user_id,
            plugin=PLUGIN,
            slot="linear",
            credential_id=page.linear.credential_id,
        )
    )
    role_update = {
        "roles": {
            "agent": {
                "agent": "codex",
                "model": "other-model",
                "credential_id": str(page.model_pick.credential_id),
            }
        }
    }
    body = {
        "empty": {"service_credential_picks": {}},
        "legacy": role_update,
        "new": {**role_update, "service_credential_picks": {}},
    }[changed]

    response = await page.call("PUT", OWN_URL, json=body)

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["service_credential_picks"] == {
        "linear": str(page.linear.credential_id)
    }
    assert answer["roles"][0]["model"] == (
        "gpt-6-luna" if changed == "empty" else "other-model"
    )
    assert page.writes == ([] if changed == "empty" else ["user_plugin_picks"])


async def test_a_deleted_reference_stays_distinct_from_clear() -> None:
    """A null saved reference survives an empty patch and can be cleared."""
    page = SettingsPage(OWNER)
    page.rows.append(
        UserPluginCredential(
            user_id=OWNER.user_id, plugin=PLUGIN, slot="linear", credential_id=None
        )
    )

    kept = await page.call("PUT", OWN_URL, json={"service_credential_picks": {}})
    assert kept.status_code == 200, kept.text
    assert kept.json()["service_credential_picks"] == {"linear": None}
    assert page.writes == []

    cleared = await page.call(
        "PUT", OWN_URL, json={"service_credential_picks": {"linear": None}}
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["service_credential_picks"] == {}
    assert cleared.json()["roles"][0]["model"] == "gpt-6-luna"
    assert page.writes == ["user_plugin_credentials"]


@pytest.mark.parametrize("winning", [OWNER, ADMIN])
async def test_another_viewer_cannot_read_or_use_the_owners_reference(
    winning: Principal,
) -> None:
    """The API rejects a foreign UUID and cannot list it, even for an admin."""
    page = SettingsPage(winning)
    reference = str(page.linear.credential_id)
    selected = await page.call(
        "PUT", OWN_URL, json={"service_credential_picks": {"linear": reference}}
    )
    assert selected.status_code == 200, selected.text
    page.who = OWNER if winning == ADMIN else ADMIN
    url = ADMIN_URL if page.who == ADMIN else OWN_URL
    read_url = "/settings/plugins" if page.who == ADMIN else "/settings/plugins/mine"
    read = await page.call("GET", read_url)
    assert read.status_code == 200, read.text
    (card,) = [row for row in read.json() if row["plugin"] == PLUGIN]
    assert card["service_credential_picks"] == {}
    assert reference not in read.text
    foreign = await page.call(
        "PUT", url, json={"service_credential_picks": {"linear": reference}}
    )
    missing = await page.call(
        "PUT", url, json={"service_credential_picks": {"linear": str(uuid4())}}
    )

    assert foreign.status_code == missing.status_code == 422
    assert (
        foreign.json()
        == missing.json()
        == {"detail": "choose one of your own saved credentials"}
    )
    assert page.writes == ["user_plugin_credentials"]


@pytest.mark.parametrize("reason", ["provider", "kind", "revoked", "expired"])
async def test_only_available_service_keys_can_be_selected(reason: str) -> None:
    """Owner, provider, kind and current vault health each matter."""
    page = SettingsPage(OWNER)
    name, changed = {
        "provider": ("provider", CredentialProvider.OPENAI),
        "kind": ("kind", CredentialKind.OAUTH_SUBSCRIPTION),
        "revoked": ("revoked_at", NOW),
        "expired": ("expires_at", datetime(2000, 1, 1, tzinfo=UTC)),
    }[reason]
    setattr(page.linear, name, changed)

    response = await page.call(
        "PUT",
        OWN_URL,
        json={"service_credential_picks": {"linear": str(page.linear.credential_id)}},
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "detail": "choose an available credential for this service"
    }
    assert page.writes == []


@pytest.mark.parametrize("launch", [PluginLaunch.ADMINS, PluginLaunch.OFF])
async def test_a_service_pick_obeys_the_own_plugin_switch(launch: PluginLaunch) -> None:
    """The same ordinary account cannot save a service choice on a closed card."""
    page = SettingsPage(OWNER)
    page.card.launch = launch
    response = await page.call(
        "PUT",
        OWN_URL,
        json={"service_credential_picks": {"linear": str(page.linear.credential_id)}},
    )

    assert response.status_code == 403, response.text
    assert page.writes == []


@pytest.mark.parametrize(
    ("roles", "detail"),
    [
        ({"linear": {}}, "workflow-refinement has no role linear"),
        (
            {"agent": {"agent": "codex", "model": "old"}},
            "choose a sign-in or API key of your own; "
            "plugins never run on the owner's keys",
        ),
    ],
)
async def test_service_updates_do_not_skip_model_role_checks(
    roles: dict[str, Any], detail: str
) -> None:
    """A refused model edit leaves the service selection untouched."""
    page = SettingsPage(OWNER)
    response = await page.call(
        "PUT",
        OWN_URL,
        json={
            "roles": roles,
            "service_credential_picks": {"linear": str(page.linear.credential_id)},
        },
    )

    assert response.status_code == 422, response.text
    assert response.json() == {"detail": detail}
    assert page.writes == []
