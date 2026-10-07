"""Profile: an account reads and saves its own, and members resolve names by id."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import Identity, User
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.workos_users import WorkOSUsers, WorkOSUsersUnavailable
from ge_api.testing import as_user
from ge_core.adapters.oidc_identity import workos_provider

_FIXTURES = Path(__file__).parent / "fixtures" / "workos_users"
_KEY = "sk_test_synthetic-key-never-shown"
_SUBJECT = "user_01TESTUSER00000000000000"
_PROFILE = {
    "first_name": "Ada",
    "last_name": "Lovelace",
    "github_username": "ada",
    "linkedin_url": "https://www.linkedin.com/in/ada",
    "website_url": "https://ada.example",
}
_EMPTY = dict.fromkeys(_PROFILE)


async def _user(session, user_id: str) -> User:
    """The stored row, re-read past the session's identity map."""
    row = await session.scalar(
        sa.select(User)
        .where(User.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _signed_in(api_app, session, user_id: str) -> None:
    """Configure a WorkOS application and bind `user_id` to a WorkOS subject."""
    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={
            "workos_client_id": "client_01TEST",
            "oidc_issuer": "https://api.workos.com/",
        }
    )
    settings = services.settings.model_copy(update={"identity": identity})
    api_app.state.services = replace(services, settings=settings)
    session.add(
        Identity(provider=workos_provider(identity), subject=_SUBJECT, user_id=user_id)
    )
    await session.flush()


def _workos(api_app, name: str = "get") -> list[httpx.Request]:
    """Answer every WorkOS user lookup with the Staging response recorded as `name`."""
    record = json.loads((_FIXTURES / f"{name}.json").read_text())
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(record["status"], json=record["body"])

    api_app.state.workos_users = WorkOSUsers(
        _KEY, transport=httpx.MockTransport(handle)
    )
    return seen


async def test_a_new_profile_reads_empty_with_its_role(client, users) -> None:
    response = await client.get("/settings/profile", headers=as_user("dev-dev"))

    assert response.status_code == 200
    assert response.json() == {
        **_EMPTY,
        "display_name": "Dev Friend",
        "email": None,
        "role": "dev",
    }


async def test_saving_a_profile_stores_it_and_names_the_account(
    client, session, users
) -> None:
    saved = await client.put(
        "/settings/profile", json=_PROFILE, headers=as_user("dev-admin")
    )
    row = await _user(session, "dev-admin")
    principal = await DatabasePrincipalRepository.locked_principal(session, "dev-admin")

    assert saved.status_code == 200
    assert saved.json() == {
        **_PROFILE,
        "display_name": "Ada Lovelace",
        "email": None,
        "role": "admin",
    }
    assert (row.first_name, row.last_name) == ("Ada", "Lovelace")
    assert row.display_name == "Ada Lovelace"
    assert (await _user(session, "dev-contributor")).first_name is None
    assert principal is not None and principal.display_name == "Ada Lovelace"


@pytest.mark.parametrize(
    ("names", "display"),
    [
        ({"first_name": "Ada"}, "Ada"),
        ({"last_name": "Lovelace"}, "Lovelace"),
        ({"first_name": "  Ada  ", "last_name": " Lovelace "}, "Ada Lovelace"),
        ({"first_name": "", "last_name": "   "}, None),
        ({}, None),
    ],
)
async def test_the_display_name_is_the_trimmed_first_and_last_name(
    client, session, users, names, display
) -> None:
    saved = await client.put(
        "/settings/profile", json={**_EMPTY, **names}, headers=as_user("dev-lab")
    )

    assert saved.status_code == 200
    assert saved.json()["display_name"] == display
    assert (await _user(session, "dev-lab")).display_name == display


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("octocat", "octocat"),
        ("https://github.com/octocat", "octocat"),
        ("https://github.com/octocat/", "octocat"),
        ("", None),
    ],
)
async def test_github_is_stored_as_a_username(client, users, typed, stored) -> None:
    saved = await client.put(
        "/settings/profile",
        json={**_EMPTY, "github_username": typed},
        headers=as_user("dev-contributor"),
    )

    assert saved.status_code == 200
    assert saved.json()["github_username"] == stored


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("website_url", "javascript:alert(1)"),
        ("website_url", "http://ada.example"),
        ("website_url", "https://"),
        ("website_url", "https://ada.example/" + "a" * 2048),
        ("linkedin_url", "https://linkedin.com.evil.example/in/ada"),
        ("linkedin_url", "https://notlinkedin.com/in/ada"),
        ("linkedin_url", "http://www.linkedin.com/in/ada"),
        ("linkedin_url", "https://www.linkedin.com/company/ada"),
        ("linkedin_url", "https://evil.example\\.linkedin.com/in/ada"),
        ("linkedin_url", "https://www.linkedin.com/in/ada\tx"),
        ("website_url", "https://evil.example\\ada.example"),
        ("github_username", "https://gitlab.com/octocat"),
        ("github_username", "-octocat"),
        ("github_username", "a" * 40),
        ("first_name", "Ada\nLovelace"),
        ("last_name", "a" * 81),
    ],
)
async def test_a_bad_value_is_refused_on_its_field_and_nothing_is_stored(
    client, session, users, field, value
) -> None:
    refused = await client.put(
        "/settings/profile",
        json={**_PROFILE, field: value},
        headers=as_user("dev-contributor"),
    )
    row = await _user(session, "dev-contributor")

    assert refused.status_code == 422
    assert [error["loc"] for error in refused.json()["detail"]] == [["body", field]]
    assert (row.first_name, row.website_url) == (None, None)
    assert row.display_name == "Dev Contributor"


@pytest.mark.parametrize(
    "url", ["https://www.linkedin.com/in/ada", "https://linkedin.com/in/ada/"]
)
async def test_a_linkedin_profile_link_is_stored(client, users, url) -> None:
    saved = await client.put(
        "/settings/profile",
        json={**_EMPTY, "linkedin_url": url},
        headers=as_user("dev-contributor"),
    )

    assert saved.status_code == 200
    assert saved.json()["linkedin_url"] == url


async def test_a_save_cannot_set_the_email_or_the_display_name(
    client, session, users
) -> None:
    saved = await client.put(
        "/settings/profile",
        json={**_PROFILE, "email": "typed@example.com", "display_name": "Typed"},
        headers=as_user("dev-contributor"),
    )

    assert saved.status_code == 200
    assert saved.json()["email"] is None
    assert saved.json()["display_name"] == "Ada Lovelace"
    assert (await _user(session, "dev-contributor")).email is None


async def test_an_account_with_no_row_is_404(client) -> None:
    read = await client.get("/settings/profile", headers=as_user("dev-admin"))
    saved = await client.put(
        "/settings/profile", json=_PROFILE, headers=as_user("dev-admin")
    )
    synced = await client.post(
        "/settings/profile/email-sync", headers=as_user("dev-admin")
    )

    assert (read.status_code, saved.status_code, synced.status_code) == (404, 404, 404)


async def test_email_sync_stores_the_workos_email(
    api_app, client, session, users
) -> None:
    await _signed_in(api_app, session, "dev-contributor")
    seen = _workos(api_app)

    synced = await client.post(
        "/settings/profile/email-sync", headers=as_user("dev-contributor")
    )

    assert synced.status_code == 200
    assert synced.json()["email"] == "friend@example.com"
    assert (await _user(session, "dev-contributor")).email == "friend@example.com"
    assert [request.url.path for request in seen] == [
        f"/user_management/users/{_SUBJECT}"
    ]


async def test_email_sync_leaves_a_stored_email_alone(
    api_app, client, session, users
) -> None:
    await _signed_in(api_app, session, "dev-contributor")
    (await _user(session, "dev-contributor")).email = "kept@example.com"
    await session.flush()
    seen = _workos(api_app)

    synced = await client.post(
        "/settings/profile/email-sync", headers=as_user("dev-contributor")
    )

    assert synced.json()["email"] == "kept@example.com"
    assert seen == []


async def test_reading_a_profile_never_calls_workos(
    api_app, client, session, users
) -> None:
    await _signed_in(api_app, session, "dev-contributor")
    seen = _workos(api_app)

    read = await client.get("/settings/profile", headers=as_user("dev-contributor"))

    assert read.json()["email"] is None
    assert seen == []


async def test_email_sync_without_a_workos_identity_calls_nothing(
    api_app, client, users
) -> None:
    seen = _workos(api_app)

    synced = await client.post(
        "/settings/profile/email-sync", headers=as_user("dev-contributor")
    )

    assert synced.status_code == 200
    assert synced.json()["email"] is None
    assert seen == []


@pytest.mark.parametrize("name", ["Jos\u00e9", "\u674e\u96f7", "Sa\u200cra", "O'Brien"])
async def test_a_name_in_any_script_is_saved_as_typed(client, users, name) -> None:
    """Code review, 2026-10-07: a zero-width non-joiner (Persian names) was refused."""
    saved = await client.put(
        "/settings/profile",
        json={**_EMPTY, "first_name": name},
        headers=as_user("dev-contributor"),
    )

    assert saved.status_code == 200
    assert saved.json()["first_name"] == name


@pytest.mark.parametrize(
    "name",
    [
        "Ada\u2028Lovelace",
        "Ada\u2029L",
        "Ada\tL",
        "Ada\x00L",
        "Ada\u202eecalevoL",
        "\u2066Ada",
        "\u200c\u200d",
    ],
)
async def test_a_name_with_a_line_break_or_control_character_is_refused(
    client, users, name
) -> None:
    refused = await client.put(
        "/settings/profile",
        json={**_EMPTY, "last_name": name},
        headers=as_user("dev-contributor"),
    )

    assert refused.status_code == 422


class _SavesThenFails:
    """A lookup during which the user saves a name, and which then fails."""

    def __init__(self, session) -> None:
        """Hold the session the concurrent save is written through."""
        self._session = session

    async def email(self, subject: str) -> str | None:
        """Write the name a concurrent save would, then fail as WorkOS does."""
        await self._session.execute(
            sa.update(User)
            .where(User.user_id == "dev-contributor")
            .values(first_name="Augusta", display_name="Augusta")
        )
        raise WorkOSUsersUnavailable("WorkOS did not answer")


async def test_a_failed_lookup_returns_the_profile_as_it_stands_after_the_call(
    api_app, client, session, users
) -> None:
    """Code review, 2026-10-07: the failure path returned the pre-call profile, which
    replaced a name saved during the lookup in the web's cache."""
    await _signed_in(api_app, session, "dev-contributor")
    api_app.state.workos_users = _SavesThenFails(session)

    synced = await client.post(
        "/settings/profile/email-sync", headers=as_user("dev-contributor")
    )

    assert synced.status_code == 200
    assert synced.json()["first_name"] == "Augusta"
    assert synced.json()["email"] is None


@pytest.mark.parametrize("recorded", ["get_unknown", None])
async def test_a_failed_lookup_leaves_the_email_empty(
    api_app, client, session, users, recorded
) -> None:
    await _signed_in(api_app, session, "dev-contributor")
    if recorded is None:
        api_app.state.workos_users = WorkOSUsers(
            _KEY,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(500, json={"message": "boom"})
            ),
        )
    else:
        _workos(api_app, recorded)

    synced = await client.post(
        "/settings/profile/email-sync", headers=as_user("dev-contributor")
    )

    assert synced.status_code == 200
    assert synced.json()["email"] is None
    assert (await _user(session, "dev-contributor")).email is None


async def test_people_lists_each_accounts_email_and_links(
    client, session, users
) -> None:
    await client.put(
        "/settings/profile", json=_PROFILE, headers=as_user("dev-contributor")
    )
    (await _user(session, "dev-contributor")).email = "friend@example.com"
    await session.flush()

    listed = await client.get("/admin/people", headers=as_user("dev-admin"))
    person = next(
        each for each in listed.json()["people"] if each["user_id"] == "dev-contributor"
    )

    assert person["display_name"] == "Ada Lovelace"
    assert person["email"] == "friend@example.com"
    assert person["github_username"] == "ada"
    assert person["linkedin_url"] == "https://www.linkedin.com/in/ada"
    assert person["website_url"] == "https://ada.example"


async def test_names_resolve_for_known_ids_only(client, session, users) -> None:
    await client.put("/settings/profile", json=_PROFILE, headers=as_user("dev-admin"))
    await client.put("/settings/profile", json=_EMPTY, headers=as_user("dev-lab"))

    response = await client.get(
        "/identity/names",
        params={"user_id": ["dev-admin", "dev-lab", "no-such-account"]},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 200
    assert sorted(response.json(), key=lambda row: row["user_id"]) == [
        {"user_id": "dev-admin", "name": "Ada Lovelace", "role": "admin"},
        {"user_id": "dev-lab", "name": None, "role": "lab"},
    ]


async def test_an_inactive_accounts_name_still_resolves(client, session, users) -> None:
    (await _user(session, "dev-lab")).is_active = False
    await session.flush()

    response = await client.get(
        "/identity/names",
        params={"user_id": ["dev-lab"]},
        headers=as_user("dev-contributor"),
    )

    assert response.json() == [{"user_id": "dev-lab", "name": "Dev Lab", "role": "lab"}]


async def test_names_are_bounded(client, users) -> None:
    too_many = await client.get(
        "/identity/names",
        params={"user_id": [f"account-{index}" for index in range(101)]},
        headers=as_user("dev-contributor"),
    )
    none = await client.get("/identity/names", headers=as_user("dev-contributor"))

    assert too_many.status_code == 422
    assert (none.status_code, none.json()) == (200, [])


async def test_names_need_sign_in(api_app, client, users) -> None:
    identity = AsyncMock()
    identity.authenticate.return_value = None
    api_app.state.services = replace(api_app.state.services, identity=identity)

    visitor = await client.get("/identity/names", params={"user_id": ["dev-admin"]})

    assert visitor.status_code == 401
