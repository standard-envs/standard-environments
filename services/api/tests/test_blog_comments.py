"""Public comments on published posts: posted from the site; admins and devs delete."""

import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from ge_api.db.tables import BlogPostComment
from ge_api.services.blog_comments import COMMENT_AUDIENCE, WORKER_ISSUER
from ge_api.settings import ApiSettings
from ge_api.testing import as_user

KEY = "blog-comment-test-key-that-is-at-least-32-bytes"
# A published post's href as landing/src/lib/posts.ts toPost writes it.
POST = "/blog/evaluation-refinement-loops/"


@pytest.fixture
def comments_enabled(api_app):
    """Configure the draft signing key, which the Worker also signs comments with."""
    api_app.state.api_settings = ApiSettings(blog_draft_signing_secret=SecretStr(KEY))


def site(post: str = POST, *, key: str = KEY, ttl: int = 60, **claims) -> dict:
    """The bearer landing/worker/comments.ts mints for a comment on `post`."""
    now = int(time.time())
    body = {
        "iss": WORKER_ISSUER,
        "aud": COMMENT_AUDIENCE,
        "post": post,
        "iat": now,
        "exp": now + ttl,
        "jti": str(uuid4()),
        **claims,
    }
    return {"Authorization": f"Bearer {jwt.encode(body, key, algorithm='HS256')}"}


async def say(client, body: str, post: str = POST, name: str | None = None):
    """Post a comment as the post's page does, through the Worker."""
    return await client.post(
        "/blog/comments",
        json={"post": post, "name": name, "body": body},
        headers=site(post),
    )


async def test_the_site_posts_and_anyone_reads(client, users, comments_enabled):
    """A visitor's comment arrives signed by the Worker; reading takes no credential."""
    first = await say(client, " Nice. ")
    assert first.status_code == 200, first.text
    assert first.json()["name"] is None and first.json()["body"] == "Nice."
    await say(client, "Second", name="  Ada ")
    listed = await client.get("/blog/comments", params={"post": POST})
    assert listed.headers["cache-control"] == "no-store"
    assert {(c["name"], c["body"]) for c in listed.json()} == {
        (None, "Nice."),
        ("Ada", "Second"),
    }
    other = await client.get("/blog/comments", params={"post": "/blog/other/"})
    assert other.json() == []


@pytest.mark.parametrize(
    "headers",
    [{}, as_user("dev-admin"), {"Authorization": "Bearer not-a-token"}],
)
async def test_a_comment_without_the_sites_signature_is_refused(
    client, users, comments_enabled, headers
):
    """Review finding: a caller reaching the bridge directly cannot plant a comment."""
    response = await client.post(
        "/blog/comments", json={"post": POST, "body": "Hi"}, headers=headers
    )
    assert response.status_code == 401
    assert (await client.get("/blog/comments", params={"post": POST})).json() == []


async def test_a_signature_is_for_one_post(client, users, comments_enabled):
    """A token the Worker signed for one post cannot carry a comment to another."""
    response = await client.post(
        "/blog/comments",
        json={"post": "/blog/not-yet-published/", "body": "Early"},
        headers=site(POST),
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        site(ttl=-120),
        site(key="another-key-that-is-at-least-32-bytes-long"),
        site(aud="ge-blog-drafts"),
        site(iss="ge-api"),
    ],
)
async def test_an_expired_or_foreign_signature_is_refused(
    client, users, comments_enabled, headers
):
    """Only a live token with the Worker's issuer, audience and key is accepted."""
    response = await client.post(
        "/blog/comments", json={"post": POST, "body": "Hi"}, headers=headers
    )
    assert response.status_code == 401


async def test_comments_are_off_without_the_signing_key(client, users):
    """With no key the API cannot check the Worker's signature; reads still work."""
    response = await client.post(
        "/blog/comments", json={"post": POST, "body": "Hi"}, headers=site()
    )
    assert response.status_code == 503
    assert (
        await client.get("/blog/comments", params={"post": POST})
    ).status_code == 200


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
        "/blog/../",
        "/blog/./",
        "/blog/notes/../",
        "/blog/%2e%2e/",
        "/blog/drafts%2Fx/",
        "/blog/a\\..\\drafts\\x/",
        "/blog/dr\tafts/",
        "/blog/evaluation-refinement-loops/\n",
    ],
)
async def test_only_a_published_post_path_takes_comments(
    client, users, comments_enabled, post
):
    """Drafts, listings, other pages, dot segments, escapes, backslashes and control
    characters take no comments."""
    response = await say(client, "Hi", post=post)
    assert response.status_code == 400


async def test_a_note_takes_comments_too(client, users, comments_enabled):
    """A published lab note's href is a post path as well."""
    response = await say(client, "Hi", post="/blog/notes/cache-bug/")
    assert response.status_code == 200


async def test_an_empty_comment_is_refused(client, users, comments_enabled):
    """A comment of only spaces is not stored."""
    response = await say(client, "   ")
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Authorization": "Bearer not-a-session"}, 401),
        (as_user("dev-contributor"), 403),
        (as_user("dev-lab"), 403),
    ],
)
async def test_only_admins_and_devs_delete(
    client, users, comments_enabled, headers, status
):
    """An unrecognised caller or another role cannot delete a public comment."""
    made = (await say(client, "Hi")).json()
    response = await client.delete(f"/blog/comments/{made['id']}", headers=headers)
    assert response.status_code == status
    assert len((await client.get("/blog/comments", params={"post": POST})).json()) == 1


@pytest.mark.parametrize("user_id", ["dev-admin", "dev-dev"])
async def test_an_admin_or_dev_deletes_for_good(
    client, users, comments_enabled, user_id
):
    """A delete removes the comment; a second delete finds nothing."""
    made = (await say(client, "Spam")).json()
    gone = await client.delete(f"/blog/comments/{made['id']}", headers=as_user(user_id))
    assert gone.status_code == 200
    assert (await client.get("/blog/comments", params={"post": POST})).json() == []
    again = await client.delete(
        f"/blog/comments/{made['id']}", headers=as_user(user_id)
    )
    assert again.status_code == 404
