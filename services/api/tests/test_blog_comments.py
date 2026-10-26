"""Public comments on published posts: anyone posts; admins and devs delete."""

from datetime import UTC, datetime, timedelta

import pytest

from ge_api.db.tables import BlogPostComment
from ge_api.testing import as_user

# A published post's href as landing/src/lib/posts.ts toPost writes it.
POST = "/blog/evaluation-refinement-loops/"


async def test_anyone_posts_and_reads_with_no_credential(client, users):
    """A visitor with no sign-in posts; a blank name is stored as no name."""
    first = await client.post("/blog/comments", json={"post": POST, "body": " Nice. "})
    assert first.status_code == 200, first.text
    assert first.json()["name"] is None and first.json()["body"] == "Nice."
    await client.post(
        "/blog/comments", json={"post": POST, "name": "  Ada ", "body": "Second"}
    )
    listed = await client.get("/blog/comments", params={"post": POST})
    assert listed.headers["cache-control"] == "no-store"
    assert {(c["name"], c["body"]) for c in listed.json()} == {
        (None, "Nice."),
        ("Ada", "Second"),
    }
    other = await client.get("/blog/comments", params={"post": "/blog/other/"})
    assert other.json() == []


async def test_comments_list_oldest_first(client, users, session):
    """Comments posted at different times read in the order they were posted."""
    start = datetime(2026, 10, 25, 20, tzinfo=UTC)
    session.add_all(
        BlogPostComment(
            post_path=POST, body=body, created_at=start + timedelta(minutes=m)
        )
        for body, m in (("Third", 2), ("First", 0), ("Second", 1))
    )
    listed = await client.get("/blog/comments", params={"post": POST})
    assert [c["body"] for c in listed.json()] == ["First", "Second", "Third"]


@pytest.mark.parametrize(
    "post",
    [
        "/blog/drafts/evaluation-refinement-loops/",
        "/blog/notes/",
        "/blog/topics/evaluations/",
        "/blog/",
        "/evaluation-refinement-loops/",
    ],
)
async def test_only_a_published_post_path_takes_comments(client, users, post):
    """Drafts, listings and other pages take no public comments."""
    response = await client.post("/blog/comments", json={"post": post, "body": "Hi"})
    assert response.status_code == 400


async def test_a_note_takes_comments_too(client, users):
    """A published lab note's href is a post path as well."""
    response = await client.post(
        "/blog/comments", json={"post": "/blog/notes/cache-bug/", "body": "Hi"}
    )
    assert response.status_code == 200


async def test_an_empty_comment_is_refused(client, users):
    """A comment of only spaces is not stored."""
    response = await client.post("/blog/comments", json={"post": POST, "body": "   "})
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Authorization": "Bearer not-a-session"}, 401),
        (as_user("dev-contributor"), 403),
        (as_user("dev-lab"), 403),
    ],
)
async def test_only_admins_and_devs_delete(client, users, headers, status):
    """An unrecognised caller or another role cannot delete a public comment."""
    made = (
        await client.post("/blog/comments", json={"post": POST, "body": "Hi"})
    ).json()
    response = await client.delete(f"/blog/comments/{made['id']}", headers=headers)
    assert response.status_code == status
    assert len((await client.get("/blog/comments", params={"post": POST})).json()) == 1


@pytest.mark.parametrize("user_id", ["dev-admin", "dev-dev"])
async def test_an_admin_or_dev_deletes_for_good(client, users, user_id):
    """A delete removes the comment; a second delete finds nothing."""
    made = (
        await client.post("/blog/comments", json={"post": POST, "body": "Spam"})
    ).json()
    gone = await client.delete(f"/blog/comments/{made['id']}", headers=as_user(user_id))
    assert gone.status_code == 200
    assert (await client.get("/blog/comments", params={"post": POST})).json() == []
    again = await client.delete(
        f"/blog/comments/{made['id']}", headers=as_user(user_id)
    )
    assert again.status_code == 404
