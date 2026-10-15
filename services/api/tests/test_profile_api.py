"""Profile: an account reads and saves its own, and members resolve names by id."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import User
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.testing import as_user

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


async def test_a_new_profile_reads_empty_with_its_role(client, users) -> None:
    response = await client.get("/settings/profile", headers=as_user("dev-dev"))

    assert response.status_code == 200
    assert response.json() == {
        **_EMPTY,
        "display_name": "Dev Friend",
        "email": None,
        "role": "dev",
        "profile_complete": False,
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
        "profile_complete": True,
    }
    assert (row.first_name, row.last_name) == ("Ada", "Lovelace")
    assert row.display_name == "Ada Lovelace"
    assert (await _user(session, "dev-contributor")).first_name is None
    assert principal is not None and principal.display_name == "Ada Lovelace"


@pytest.mark.parametrize(
    ("names", "display"),
    [
        ({"first_name": "  Ada  ", "last_name": " Lovelace "}, "Ada Lovelace"),
    ],
)
async def test_the_display_name_is_the_trimmed_first_and_last_name(
    client, session, users, names, display
) -> None:
    saved = await client.put(
        "/settings/profile", json={**_PROFILE, **names}, headers=as_user("dev-lab")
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
        json={**_PROFILE, "github_username": typed},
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
        json={**_PROFILE, "linkedin_url": url},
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

    assert (read.status_code, saved.status_code) == (404, 404)


@pytest.mark.parametrize("name", ["Jos\u00e9", "\u674e\u96f7", "Sa\u200cra", "O'Brien"])
async def test_a_name_in_any_script_is_saved_as_typed(client, users, name) -> None:
    """Code review, 2026-10-07: a zero-width non-joiner (Persian names) was refused."""
    saved = await client.put(
        "/settings/profile",
        json={**_PROFILE, "first_name": name},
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
        json={**_PROFILE, "last_name": name},
        headers=as_user("dev-contributor"),
    )

    assert refused.status_code == 422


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
    (await _user(session, "dev-lab")).display_name = None
    await session.flush()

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


@pytest.mark.parametrize("value", ["", "   ", None])
async def test_linkedin_is_optional_and_a_profile_without_it_is_complete(
    client, session, users, value
):
    """LinkedIn is optional like GitHub and website (principal, 2026-10-15): a save
    without it is stored, and the profile counts as complete."""
    saved = await client.put(
        "/settings/profile",
        json={**_PROFILE, "linkedin_url": value},
        headers=as_user("dev-contributor"),
    )
    assert saved.status_code == 200
    assert (saved.json()["linkedin_url"], saved.json()["profile_complete"]) == (
        None,
        True,
    )
    assert (await _user(session, "dev-contributor")).linkedin_url is None


@pytest.mark.parametrize("field", ["first_name", "last_name"])
@pytest.mark.parametrize("value", ["", "   ", None])
async def test_required_profile_fields_cannot_be_cleared(
    client, session, users, field, value
):
    """Incomplete profile saves fail without altering the existing account."""
    await client.put(
        "/settings/profile", json=_PROFILE, headers=as_user("dev-contributor")
    )
    refused = await client.put(
        "/settings/profile",
        json={**_PROFILE, field: value},
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 422
    assert [error["loc"] for error in refused.json()["detail"]] == [["body", field]]
    row = await _user(session, "dev-contributor")
    assert row.display_name == "Ada Lovelace"
    assert row.linkedin_url == _PROFILE["linkedin_url"]


async def test_required_profile_fields_cannot_be_omitted(client, users):
    """An empty body cannot erase identity fields through the API."""
    refused = await client.put(
        "/settings/profile", json={}, headers=as_user("dev-contributor")
    )
    assert refused.status_code == 422
    assert {error["loc"][-1] for error in refused.json()["detail"]} == {
        "first_name",
        "last_name",
    }


_CONTRIBUTE = "Add your first and last name in Settings → Profile to contribute."


def _oidc_account(api_app, user_id: str, role, *, complete: bool) -> None:
    """Sign every request in as *user_id* on the OIDC backend, profile as *complete*."""
    from ge_core.config import IdentityBackend
    from ge_core.ports.identity import Principal

    services = api_app.state.services
    identity = AsyncMock()
    identity.authenticate.return_value = Principal(
        user_id=user_id, role=role, profile_complete=complete
    )
    settings = services.settings.model_copy(
        update={
            "identity": services.settings.identity.model_copy(
                update={"backend": IdentityBackend.OIDC}
            )
        }
    )
    api_app.state.services = replace(services, identity=identity, settings=settings)


@pytest.mark.parametrize(
    "path",
    ["/settings/profile", "/identity/current", "/admin/people", "/identity/names"],
)
@pytest.mark.parametrize("complete", [False, True])
async def test_an_oidc_account_reads_everything_whatever_its_profile(
    api_app, client, users, path, complete
):
    """Viewing needs no profile (principal, 2026-10-15): every read answers, an
    admin's included, complete or not."""
    from ge_core.ports.identity import Role

    _oidc_account(api_app, "dev-admin", Role.ADMIN, complete=complete)
    response = await client.get(path, headers={"Authorization": "Bearer session"})
    assert response.status_code == 200


_SOME_ID = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/repo-sources"),
        ("PUT", f"/repo-sources/{_SOME_ID}/benchmark"),
        ("PATCH", f"/settings/endpoints/{_SOME_ID}"),
        ("DELETE", f"/repo-sources/{_SOME_ID}"),
    ],
)
async def test_an_incomplete_profile_cannot_contribute(
    api_app, client, users, method, path
):
    """A write from an incomplete OIDC profile is refused, naming what to add."""
    from ge_core.ports.identity import Role

    _oidc_account(api_app, "dev-dev", Role.DEV, complete=False)
    response = await client.request(
        method, path, headers={"Authorization": "Bearer session"}, json={}
    )
    assert (response.status_code, response.json()["detail"]) == (403, _CONTRIBUTE)


@pytest.mark.parametrize(
    ("path", "body", "answered"),
    [
        ("/runs/by-tasks", {"task_ids": [_SOME_ID]}, 200),
        # The handler's own answer for a task version it cannot find.
        (
            "/custom-benchmarks/match",
            {"tasks": [{"task_id": _SOME_ID, "digest": "sha256:" + "0" * 64}]},
            422,
        ),
    ],
)
async def test_an_incomplete_profile_reads_a_lookup_sent_as_post(
    api_app, client, users, path, body, answered
):
    """Lookups that POST only to carry an id list create nothing, so an account
    with no name reaches the handler and gets its answer, not the gate's 403."""
    from ge_core.ports.identity import Role

    _oidc_account(api_app, "dev-dev", Role.DEV, complete=False)
    response = await client.post(
        path, headers={"Authorization": "Bearer session"}, json=body
    )
    assert response.status_code == answered, response.json()
    assert response.json().get("detail") != _CONTRIBUTE


async def test_an_incomplete_profile_can_still_save_itself(api_app, client, users):
    """Saving the profile is how it completes, so that one write stays open."""
    from ge_core.ports.identity import Role

    _oidc_account(api_app, "dev-dev", Role.DEV, complete=False)
    response = await client.put(
        "/settings/profile", headers={"Authorization": "Bearer session"}, json=_PROFILE
    )
    assert response.status_code == 200


async def test_optional_user_routes_let_an_incomplete_profile_read(api_app, client):
    """The optional-user dependency lets an incomplete profile read and refuses
    its writes, as the required one does."""
    from fastapi import Request
    from fastapi.exceptions import HTTPException

    from ge_api.deps import get_optional_user
    from ge_core.ports.identity import Role

    _oidc_account(api_app, "friend", Role.DEV, complete=False)

    def request(method: str) -> Request:
        """A bare request to the datasets list with *method*."""
        scope = {"type": "http", "app": api_app, "path": "/datasets",
                 "method": method, "headers": []}  # fmt: skip
        return Request(scope)

    assert (await get_optional_user(request("GET"))).user_id == "friend"
    with pytest.raises(HTTPException) as refused:
        await get_optional_user(request("POST"))
    assert (refused.value.status_code, refused.value.detail) == (403, _CONTRIBUTE)
