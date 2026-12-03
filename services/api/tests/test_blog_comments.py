"""Unit checks for published blog comment boundaries."""

import pytest
from fastapi import HTTPException

from ge_api.services import blog_comments


def test_draft_path_cannot_receive_public_comments():
    """A draft URL is rejected before it can identify a public comment page."""
    with pytest.raises(HTTPException) as caught:
        blog_comments.post_path("/blog/drafts/example/")
    assert caught.value.status_code == 400


def test_published_post_path_length_boundary():
    """A 512-character post path is accepted, while 513 characters are refused."""
    allowed = "/blog/" + "a" * 505 + "/"
    rejected = "/blog/" + "a" * 506 + "/"
    assert blog_comments.post_path(allowed) == allowed
    with pytest.raises(HTTPException) as caught:
        blog_comments.post_path(rejected)
    assert caught.value.status_code == 400


@pytest.mark.parametrize(
    "path",
    [
        "/blog/topics/evals/",
        "/blog/notes/notes/",
        "/blog/../",
        "/blog/%2e%2e/",
        "/blog/back\\slash/",
        "/blog/with space/",
        "/blog/post",
    ],
)
def test_non_post_paths_are_rejected(path):
    """Route, escaped and malformed paths cannot identify a published post."""
    with pytest.raises(HTTPException) as caught:
        blog_comments.post_path(path)
    assert caught.value.status_code == 400


def comment_token(**overrides):
    """Sign synthetic worker claims without using live credentials or a clock."""
    import jwt

    claims = {
        "iss": "ge-blog-worker",
        "aud": "ge-blog-comment-v2",
        "iat": 1_700_000_000,
        "exp": 4_102_444_800,
        "post": "/blog/guide/",
        "client": "a" * 64,
    }
    return jwt.encode(claims | overrides, "k" * 32, algorithm="HS256")


def comment_settings():
    """Provide a synthetic signing key without reading application settings."""
    from pydantic import SecretStr

    from ge_api.settings import ApiSettings

    return ApiSettings.model_construct(blog_draft_signing_secret=SecretStr("k" * 32))


def test_worker_token_returns_the_post_and_client():
    """A valid worker signature binds a post to its quota identity."""
    assert blog_comments.signed_post(
        f"Bearer {comment_token()}", comment_settings()
    ) == ("/blog/guide/", "a" * 64)


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "ge-blog-comment"},
        {"iss": "ge-api"},
        {"client": "invalid"},
        {"client": 123},
        {"post": 1},
    ],
)
def test_worker_token_rejects_foreign_or_invalid_claims(claims):
    """Wrong worker provenance or malformed identity claims cannot post."""
    with pytest.raises(HTTPException) as caught:
        blog_comments.signed_post(
            f"Bearer {comment_token(**claims)}", comment_settings()
        )
    assert caught.value.status_code == 401


def test_comment_token_must_have_one_exact_audience():
    """A token naming the comment audience and another audience is refused."""
    token = comment_token(aud=["ge-blog-comment-v2", "other"])
    with pytest.raises(HTTPException) as caught:
        blog_comments.signed_post(f"Bearer {token}", comment_settings())
    assert caught.value.status_code == 401


async def test_comment_signed_for_another_post_is_refused(monkeypatch):
    """A valid signature for one post cannot write under another post."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock
    from uuid import uuid4

    async def populate_id(row):
        """Supply the generated ID when the session refreshes a saved comment."""
        row.id = uuid4()

    monkeypatch.setattr(
        blog_comments,
        "_admit",
        AsyncMock(return_value=datetime(2026, 12, 3, tzinfo=UTC)),
    )
    monkeypatch.setattr(blog_comments, "_prune_rates", AsyncMock())
    session = AsyncMock()
    session.refresh.side_effect = populate_id
    body = blog_comments.PublicCommentIn(post="/blog/two/", body="Hello")
    with pytest.raises(HTTPException) as caught:
        await blog_comments.add_comment(session, body, ("/blog/one/", "a" * 64))
    assert caught.value.status_code == 403


def test_comment_text_is_trimmed_before_it_is_saved():
    """Whitespace-only names become anonymous and body whitespace is removed."""
    body = blog_comments.PublicCommentIn(post="/blog/guide/", name="  ", body=" Hi  ")
    assert body.name is None
    assert body.body == "Hi"


async def test_comment_listing_is_scoped_to_the_requested_post():
    """The public listing query cannot select comments for a different post."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import BlogPostComment

    session = AsyncMock()
    session.execute.return_value = []
    result = await blog_comments.list_comments(session, "/blog/guide/")
    assert result == ([], None)
    statement = session.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert statement.whereclause is not None
    assert statement.whereclause.compare(BlogPostComment.post_path == "/blog/guide/")
    assert "/blog/guide/" in compiled.params.values()
