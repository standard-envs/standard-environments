"""`GET /repo-sources?full_name=`: the caller's source of one repository."""

from __future__ import annotations

from datetime import UTC, datetime

# Review finding shown invalid: other API test modules import shared constants from a
# sibling the same way; a support module would add a file for three names.
from test_repo_sources_api import INSTALLATION, OWNER, STRANGER

from ge_api.testing import as_user


async def test_the_source_list_finds_one_repository_by_full_name(
    client, session, users
) -> None:
    """`full_name` names one of the caller's sources, ignoring case, however many newer
    ones they keep; another user's source of that name stays theirs."""
    from ge_api.db.tables import RepoSource

    def source(owner: str, repo_id: int, name: str, day: int) -> RepoSource:
        """A connected repository row, created on *day* of November 2026."""
        return RepoSource(
            owner_id=owner,
            installation_id=INSTALLATION,
            github_repo_id=repo_id,
            full_name=name,
            default_branch="main",
            github_user_id=130847618,
            created_at=datetime(2026, 11, day, tzinfo=UTC),
        )

    session.add_all(
        [
            source(OWNER, 1, "acme/evals", 1),
            source(STRANGER, 2, "acme/evals", 1),
            *(source(OWNER, 10 + n, f"acme/newer-{n}", 2 + n) for n in range(3)),
        ]
    )
    await session.commit()

    newest = await client.get("/repo-sources", headers=as_user(OWNER))
    found = await client.get(
        "/repo-sources",
        params={"full_name": "ACME/Evals"},
        headers=as_user(OWNER),
    )
    missing = await client.get(
        "/repo-sources", params={"full_name": "acme/other"}, headers=as_user(OWNER)
    )
    theirs = await client.get(
        "/repo-sources", params={"full_name": "acme/evals"}, headers=as_user(STRANGER)
    )

    assert [row["full_name"] for row in newest.json()] == [
        "acme/newer-2",
        "acme/newer-1",
        "acme/newer-0",
        "acme/evals",
    ]
    assert found.status_code == 200, found.text
    assert [(row["full_name"], row["github_repo_id"]) for row in found.json()] == [
        ("acme/evals", 1)
    ]
    assert missing.status_code == 200 and missing.json() == []
    assert [row["github_repo_id"] for row in theirs.json()] == [2]


async def test_a_blank_full_name_is_refused(client, session, users) -> None:
    """A blank `full_name` is a 422, like the other `min_length=1` query filters."""
    await session.commit()

    blank = await client.get(
        "/repo-sources", params={"full_name": ""}, headers=as_user(OWNER)
    )

    assert blank.status_code == 422, blank.text
