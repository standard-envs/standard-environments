"""`/orgs`: claiming an org, its members, its GitHub link, and the push refusal text."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import GithubInstallationGrant, User
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, parameter_counts, statement_log, write_bundle

OWNER = "dev-contributor"
OTHER = "dev-reviewer"


async def _emails(session) -> None:
    """Give the dev users the emails a WorkOS sign-in records."""
    for user_id, email in ((OWNER, "owner@example.com"), (OTHER, "other@example.com")):
        await session.execute(
            sa.update(User).where(User.user_id == user_id).values(email=email)
        )
    await session.commit()


def _grant(user_id: str, login: str) -> GithubInstallationGrant:
    """The row `connect_github` writes for an installation on a GitHub Organization."""
    return GithubInstallationGrant(
        user_id=user_id,
        # One App installation per GitHub account, shared by every member's grant.
        installation_id=sum(map(ord, login.lower())),
        account_login=login,
        account_type="Organization",
        github_user_id=hash(user_id) % 10**6 + 1,
        repository_ids=[1],
    )


async def test_a_claimed_org_lists_its_owner(client, session, users) -> None:
    """Claiming makes the caller the owner, and the org shows in their list."""
    await session.commit()

    claimed = await client.post(
        "/orgs",
        json={"name": "general-environments", "display_name": "General Environments"},
        headers=as_user(OWNER),
    )
    listed = await client.get("/orgs", headers=as_user(OWNER))

    assert claimed.status_code == 201, claimed.text
    assert claimed.json()["role"] == "owner"
    [org] = listed.json()["orgs"]
    assert org["name"] == "general-environments"
    assert [m["user_id"] for m in org["members"]] == [OWNER]


async def test_a_taken_org_name_is_refused(client, session, users) -> None:
    """Org names are global: the second claimant is told it is taken."""
    await session.commit()
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))

    taken = await client.post("/orgs", json={"name": "acme"}, headers=as_user(OTHER))

    assert taken.status_code == 409
    assert "already taken" in taken.json()["detail"]


async def test_an_owner_adds_a_member_by_email(client, session, users) -> None:
    """The email matches whatever case the member signed in with."""
    await _emails(session)
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))

    added = await client.post(
        "/orgs/acme/members",
        json={"email": "Other@Example.com"},
        headers=as_user(OWNER),
    )
    theirs = await client.get("/orgs", headers=as_user(OTHER))

    assert added.status_code == 200, added.text
    assert {m["user_id"]: m["role"] for m in added.json()["members"]} == {
        OWNER: "owner",
        OTHER: "member",
    }
    assert [org["role"] for org in theirs.json()["orgs"]] == ["member"]


async def test_only_an_owner_changes_members(client, session, users) -> None:
    """A member may not add people; a stranger does not see the org at all."""
    await _emails(session)
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))

    stranger = await client.post(
        "/orgs/acme/members",
        json={"email": "owner@example.com"},
        headers=as_user(OTHER),
    )
    await client.post(
        "/orgs/acme/members",
        json={"email": "other@example.com"},
        headers=as_user(OWNER),
    )
    member = await client.delete(f"/orgs/acme/members/{OWNER}", headers=as_user(OTHER))

    assert stranger.status_code == 404
    assert member.status_code == 409
    assert "only an owner" in member.json()["detail"]


async def test_the_last_owner_cannot_leave(client, session, users) -> None:
    """An org always keeps someone who can manage it."""
    await session.commit()
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))

    left = await client.delete(f"/orgs/acme/members/{OWNER}", headers=as_user(OWNER))

    assert left.status_code == 409
    assert "another owner" in left.json()["detail"]


async def test_linking_github_needs_the_owners_own_grant(
    client, session, users
) -> None:
    """The link must name an Organization the owner connected; its members then join."""
    await session.commit()
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))

    unproven = await client.put(
        "/orgs/acme/github", json={"github_login": "acme-inc"}, headers=as_user(OWNER)
    )
    session.add_all([_grant(OWNER, "Acme-Inc"), _grant(OTHER, "acme-inc")])
    await session.commit()
    linked = await client.put(
        "/orgs/acme/github", json={"github_login": "acme-inc"}, headers=as_user(OWNER)
    )
    theirs = await client.get("/orgs", headers=as_user(OTHER))

    assert unproven.status_code == 409
    assert "connect GitHub first" in unproven.json()["detail"]
    assert linked.status_code == 200, linked.text
    assert linked.json()["github_login"] == "Acme-Inc"
    [org] = theirs.json()["orgs"]
    assert {m["user_id"]: m["via_github"] for m in org["members"]} == {
        OWNER: False,
        OTHER: True,
    }
    assert theirs.json()["github_organizations"] == ["acme-inc"]


async def test_a_push_into_another_authors_task_says_why(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """`se push` shows the org refusal itself, not the generic identity conflict."""
    await session.commit()
    root = write_bundle(tmp_path / "t", name="acme/widget")
    first = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(OWNER),
    )
    (root / "instruction.md").write_text("t-bench-canary GUID 8f4c1a2e\n\nMine now.\n")

    taken = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(OTHER),
    )

    assert first.status_code == 201, first.text
    assert taken.status_code == 409
    assert "belongs to another author" in taken.json()["detail"]


async def test_a_removed_member_loses_the_org(client, session, users) -> None:
    """Removal deletes the membership: the org leaves their list and the owner stays."""
    await _emails(session)
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))
    await client.post(
        "/orgs/acme/members",
        json={"email": "other@example.com"},
        headers=as_user(OWNER),
    )

    removed = await client.delete(f"/orgs/acme/members/{OTHER}", headers=as_user(OWNER))
    theirs = await client.get("/orgs", headers=as_user(OTHER))

    assert removed.status_code == 200, removed.text
    assert [m["user_id"] for m in removed.json()["members"]] == [OWNER]
    assert theirs.json()["orgs"] == []


async def test_members_see_only_their_own_email(client, session, users) -> None:
    """Emails reach only the account itself (ADR-0010), owners included."""
    await _emails(session)
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))
    await client.post(
        "/orgs/acme/members",
        json={"email": "other@example.com"},
        headers=as_user(OWNER),
    )

    owner_view = await client.get("/orgs", headers=as_user(OWNER))
    member_view = await client.get("/orgs", headers=as_user(OTHER))

    assert {
        m["user_id"]: m["email"] for m in owner_view.json()["orgs"][0]["members"]
    } == {
        OWNER: "owner@example.com",
        OTHER: None,
    }
    assert {
        m["user_id"]: m["email"] for m in member_view.json()["orgs"][0]["members"]
    } == {
        OWNER: None,
        OTHER: "other@example.com",
    }
    assert owner_view.headers["cache-control"] == "private, no-store"


async def test_an_email_two_accounts_share_is_refused_by_name(
    client, session, users
) -> None:
    """Shared emails are allowed, so the owner is told rather than handed a 500."""
    await _emails(session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == "dev-lab")
        .values(email="OTHER@example.com")
    )
    await session.commit()
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))

    added = await client.post(
        "/orgs/acme/members",
        json={"email": "other@example.com"},
        headers=as_user(OWNER),
    )

    assert added.status_code == 409
    assert "more than one account" in added.json()["detail"]


async def test_an_org_name_authoring_rejects_cannot_be_claimed(
    client, session, users
) -> None:
    """Names follow the task identifier rules, so every claimed org can hold tasks."""
    await session.commit()

    for name in ("acme!", "bad..org", ".hidden"):
        refused = await client.post(
            "/orgs", json={"name": name}, headers=as_user(OWNER)
        )
        assert refused.status_code == 422, name


async def test_unlinking_github_drops_github_members(client, session, users) -> None:
    """Clearing the link revokes membership that came only through GitHub."""
    await session.commit()
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))
    session.add_all([_grant(OWNER, "acme-inc"), _grant(OTHER, "acme-inc")])
    await session.commit()
    await client.put(
        "/orgs/acme/github", json={"github_login": "acme-inc"}, headers=as_user(OWNER)
    )

    unlinked = await client.put(
        "/orgs/acme/github", json={"github_login": None}, headers=as_user(OWNER)
    )
    theirs = await client.get("/orgs", headers=as_user(OTHER))

    assert [m["user_id"] for m in unlinked.json()["members"]] == [OWNER]
    assert theirs.json()["orgs"] == []


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/orgs", {"name": "keyed"}),
        ("post", "/orgs/acme/members", {"email": "other@example.com"}),
        ("delete", "/orgs/acme/members/dev-reviewer", None),
        ("put", "/orgs/acme/github", {"github_login": None}),
    ],
)
async def test_an_api_key_cannot_change_an_org(
    client, session, users, method, path, body
) -> None:
    """Membership outlives a key, so changing an org takes a browser session (TM-01)."""
    await session.commit()
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))
    headers = {"Authorization": "Bearer ge-sk-dev-contributor"}
    kwargs = {"json": body} if body is not None else {}

    response = await getattr(client, method)(path, headers=headers, **kwargs)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == (
        "this change takes a signed-in browser session, not an API key"
    )


async def _link(client, session, org: str, login: str, *members: str) -> None:
    """Link *org* to a GitHub Organization every named user holds a grant on."""
    session.add_all(_grant(user_id, login) for user_id in members)
    await session.commit()
    linked = await client.put(
        f"/orgs/{org}/github", json={"github_login": login}, headers=as_user(members[0])
    )
    assert linked.status_code == 200, linked.text


async def test_the_org_list_reads_the_same_whatever_the_number_of_orgs(
    client, session, users
) -> None:
    """One linked org and five orgs run the same statements and parameters."""
    await _emails(session)
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))
    await _link(client, session, "acme", "acme-inc", OWNER, OTHER)
    with statement_log(session) as one, parameter_counts(session) as one_params:
        first = await client.get("/orgs", headers=as_user(OWNER))
    for name in ("beta", "gamma", "delta", "plain-one"):
        await client.post("/orgs", json={"name": name}, headers=as_user(OWNER))
    for name in ("beta", "gamma"):
        await _link(client, session, name, f"{name}-inc", OWNER, OTHER)
    with statement_log(session) as many, parameter_counts(session) as many_params:
        listed = await client.get("/orgs", headers=as_user(OWNER))

    assert [len(first.json()["orgs"]), len(listed.json()["orgs"])] == [1, 5]
    assert len(many) == len(one)
    assert many_params == one_params


async def test_each_listed_org_carries_only_its_own_members(
    client, session, users
) -> None:
    """Named members come first, then GitHub members, and no org lists another's."""
    await _emails(session)
    await client.post("/orgs", json={"name": "acme"}, headers=as_user(OWNER))
    await client.post(
        "/orgs/acme/members",
        json={"email": "other@example.com"},
        headers=as_user(OWNER),
    )
    await client.post("/orgs", json={"name": "beta"}, headers=as_user(OWNER))
    await _link(client, session, "beta", "beta-inc", OWNER, OTHER, users["lab"])
    await client.post("/orgs", json={"name": "gamma"}, headers=as_user(OTHER))
    await _link(client, session, "gamma", "gamma-inc", OTHER, OWNER)

    listed = await client.get("/orgs", headers=as_user(OWNER))

    assert listed.status_code == 200, listed.text
    seen = {
        org["name"]: (
            org["role"],
            [
                (m["user_id"], m["role"], m["via_github"], m["email"])
                for m in org["members"]
            ],
        )
        for org in listed.json()["orgs"]
    }
    assert seen == {
        "acme": (
            "owner",
            [
                (OWNER, "owner", False, "owner@example.com"),
                (OTHER, "member", False, None),
            ],
        ),
        "beta": (
            "owner",
            [
                (OWNER, "owner", False, "owner@example.com"),
                (users["lab"], "member", True, None),
                (OTHER, "member", True, None),
            ],
        ),
        "gamma": (
            "member",
            [
                (OTHER, "owner", False, None),
                (OWNER, "member", True, "owner@example.com"),
            ],
        ),
    }
