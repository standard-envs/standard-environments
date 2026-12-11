"""Blog draft reviews: admins and devs run rounds and read everything; a reviewer's link
opens only their own comments, and only the open round they belong to takes new ones."""

from typing import Any
from uuid import uuid4

import jwt
import pytest
from openapi_contract_support import router_openapi

from ge_api.routers import blog_reviews
from ge_api.services import signed_tokens
from ge_api.testing import as_user

KEY = "blog-review-test-key-that-is-at-least-32-bytes"
# A path as landing/src/lib/posts.ts toPost writes a draft href.
POST = "/blog/drafts/evaluation-refinement-loops/"
SOURCE = "a" * 64
LATER = "b" * 64
# Blocks as the review panel posts them: blockIds() over the rendered draft.
BLOCKS = [
    {"id": "h2-3f9a1c0b7e", "kind": "h2", "text": "Why loops"},
    {"id": "p-0c4d2e9a51", "kind": "p", "text": "Evaluation is a loop."},
    {"id": "li-77ab01c3d2", "kind": "li", "text": "Grade, then refine."},
]


def round_body(**changes) -> dict:
    """A round as the author panel posts it, adding one reviewer by address."""
    return {
        "post_path": POST,
        "post_title": "Evaluation refinement loops",
        "source_sha256": SOURCE,
        "build_commit": "bc2fb45e5",
        "blocks": BLOCKS,
        "add": [{"email": "Reader@Example.com", "name": "Reader"}],
        **changes,
    }


async def start(client, headers=None, **changes) -> dict:
    """Start a round as the admin and return the post view."""
    response = await client.post(
        "/blog/reviews/rounds",
        json=round_body(**changes),
        headers=headers or as_user("dev-admin"),
    )
    assert response.status_code == 200, response.text
    return response.json()


def reviewer(view: dict, email: str) -> dict:
    """The reviewer row for `email` in a post view."""
    return next(r for r in view["reviewers"] if r["email"] == email)


def signed(audience: str, **claims) -> dict[str, str]:
    """A bearer signed with the real key and issuer, for the audience given."""
    body = {"iss": signed_tokens.ISSUER, "aud": audience, "iat": 1792600000, **claims}
    token = jwt.encode(
        {**body, "jti": str(uuid4()), "exp": 4102444800}, KEY, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


# A build file as Vite names it, and a kept page as the Worker's keptHtml writes it.
CSS = "blog.BqL3x9Zk.css"


def test_kept_version_routes_describe_their_raw_bodies_in_openapi() -> None:
    """Files and pages travel as raw bytes, so the spec names them, never JSON."""
    paths = router_openapi(
        blog_reviews.router,
        "/blog/reviews/files/{name}",
        "/blog/reviews/versions",
        "/blog/review/files/{name}",
    )["paths"]
    binary = {"schema": {"type": "string", "format": "binary"}}
    upload = paths["/blog/reviews/files/{name}"]["post"]["requestBody"]
    assert upload["content"] == {"*/*": binary} and upload["required"] is True
    page = paths["/blog/reviews/versions"]["post"]["requestBody"]
    assert page["content"] == {"text/html": {"schema": {"type": "string"}}}
    served = paths["/blog/review/files/{name}"]["get"]["responses"]["200"]
    assert served["content"] == {"*/*": binary}


@pytest.mark.parametrize("path", ["/blog/guide/", "/blog/drafts/_access/"])
def test_public_or_internal_route_is_not_a_reviewable_draft(path):
    """Review rounds cannot be attached to public or internal draft routes."""
    from fastapi import HTTPException

    from ge_api.services import blog_reviews

    with pytest.raises(HTTPException) as caught:
        blog_reviews.draft_path(path)
    assert caught.value.status_code == 400


def reviewer_token(subject, post="/blog/drafts/guide/", *, signing_key="k" * 32):
    """Sign a synthetic review-link token without using a real secret."""
    return jwt.encode(
        {
            "iss": "ge-api",
            "aud": "ge-blog-review",
            "sub": str(subject),
            "post": post,
            "iat": 1_700_000_000,
            "jti": str(uuid4()),
        },
        signing_key,
        algorithm="HS256",
    )


def review_settings():
    """Supply a synthetic review key without loading machine settings."""
    from pydantic import SecretStr

    from ge_api.settings import ApiSettings

    return ApiSettings.model_construct(blog_draft_signing_secret=SecretStr("k" * 32))


async def test_forged_reviewer_link_is_refused_before_lookup():
    """A wrong-key token cannot open an existing reviewer's draft."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from ge_api.services import blog_reviews

    reviewer_id = uuid4()
    reviewer = SimpleNamespace(
        id=reviewer_id, post_path="/blog/drafts/guide/", revoked_at=None
    )
    session: Any = SimpleNamespace(get=AsyncMock(return_value=reviewer))
    token = reviewer_token(reviewer_id, signing_key="z" * 32)
    with pytest.raises(HTTPException) as caught:
        await blog_reviews.reviewer_for(session, token, review_settings())
    assert caught.value.status_code == 401
    session.get.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "revoked", "other_post"])
async def test_review_link_rejects_inaccessible_reviewer(case):
    """Deleted, revoked, or differently scoped reviewer links are refused."""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from ge_api.services import blog_reviews

    reviewer_id = uuid4()
    reviewer: Any = SimpleNamespace(
        id=reviewer_id,
        post_path="/blog/drafts/guide/",
        revoked_at=None,
    )
    if case == "missing":
        reviewer = None
    elif case == "revoked":
        reviewer.revoked_at = datetime(2026, 12, 3, tzinfo=UTC)
    else:
        reviewer.post_path = "/blog/drafts/other/"
    session: Any = SimpleNamespace(get=AsyncMock(return_value=reviewer))
    with pytest.raises(HTTPException) as caught:
        await blog_reviews.reviewer_for(
            session, reviewer_token(reviewer_id), review_settings()
        )
    assert caught.value.status_code == 401


async def test_reviewer_can_read_only_their_own_comments():
    """The compiled reviewer listing retains its reviewer-ID predicate."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import BlogReviewComment
    from ge_api.services import blog_reviews

    reviewer: Any = SimpleNamespace(id=uuid4())
    session: Any = SimpleNamespace(execute=AsyncMock(return_value=[]))
    assert await blog_reviews.own_comments(session, reviewer) == []
    statement = session.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert statement.whereclause.compare(BlogReviewComment.reviewer_id == reviewer.id)
    assert reviewer.id in compiled.params.values()


async def test_export_applies_every_requested_scope():
    """Author exports retain post, round, and reviewer restrictions together."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import BlogReviewComment, BlogReviewRound
    from ge_api.services import blog_reviews

    path = "/blog/drafts/guide/"
    round_id, reviewer_id = uuid4(), uuid4()
    session: Any = SimpleNamespace(execute=AsyncMock(return_value=[]))
    assert await blog_reviews.export_rows(session, path, round_id, reviewer_id) == []
    statement = session.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    expected = sa.and_(
        BlogReviewRound.post_path == path,
        BlogReviewComment.round_id == round_id,
        BlogReviewComment.reviewer_id == reviewer_id,
    )
    assert statement.whereclause.compare(expected)
    assert {path, round_id, reviewer_id} <= set(compiled.params.values())


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("=2+3", "'=2+3"),
        ("+2+3", "'+2+3"),
        ("-2+3", "'-2+3"),
        ("@2+3", "'@2+3"),
        ("\t2+3", "'\t2+3"),
        ("\r2+3", "'\r2+3"),
        ("\n2+3", "'\n2+3"),
    ],
)
def test_csv_export_neutralizes_formula_cells(body, expected):
    """Each spreadsheet formula prefix is exported as literal text."""
    import csv
    import io

    from ge_api.services import blog_reviews

    result = "".join(
        blog_reviews.csv_lines([{"body": body, "reviewer_name": "Reader"}])
    )
    [row] = list(csv.DictReader(io.StringIO(result)))
    assert row["body"] == expected
    assert row["reviewer_name"] == "Reader"


def test_csv_export_with_no_comments_contains_only_the_header():
    """An empty review export retains its column names without inventing a row."""
    import csv
    import io

    from ge_api.services import blog_reviews

    reader = csv.DictReader(io.StringIO("".join(blog_reviews.csv_lines([]))))
    assert reader.fieldnames is not None
    assert "body" in reader.fieldnames
    assert list(reader) == []


async def test_matching_active_review_link_is_accepted():
    """A valid link resolves its active reviewer for the same draft."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID

    from fastapi import HTTPException

    from ge_api.db.tables import BlogReviewer
    from ge_api.services import blog_reviews

    reviewer: Any = SimpleNamespace(
        id=UUID("78c9a4b6-98b2-411e-a4ce-55ad1a8f965c"),
        post_path="/blog/drafts/guide/",
        revoked_at=None,
    )

    async def lookup(model, reviewer_id):
        """Return only the reviewer stored under this token subject."""
        assert model is BlogReviewer
        return reviewer if reviewer_id == reviewer.id else None

    session: Any = SimpleNamespace(get=AsyncMock(side_effect=lookup))
    result = await blog_reviews.reviewer_for(
        session, reviewer_token(reviewer.id), review_settings()
    )
    assert result is reviewer
    with pytest.raises(HTTPException) as caught:
        await blog_reviews.reviewer_for(
            session, reviewer_token(uuid4()), review_settings()
        )
    assert caught.value.status_code == 401


def test_reviewer_email_and_name_are_normalized():
    """Reviewer addresses are lower-cased and blank names become absent."""
    from ge_api.services import blog_reviews

    reviewer = blog_reviews.ReviewerIn(email=" Reader@Example.com ", name="   ")
    assert reviewer.email == "reader@example.com"
    assert reviewer.name is None


def test_invalid_reviewer_email_is_rejected():
    """A reviewer without an address and domain cannot be invited."""
    from pydantic import ValidationError

    from ge_api.services import blog_reviews

    with pytest.raises(ValidationError):
        blog_reviews.ReviewerIn(email="reader@")


def test_draft_build_files_cannot_escape_the_asset_directory():
    """Stored build-file names cannot contain a parent path."""
    from pydantic import ValidationError

    from ge_api.services import blog_reviews

    with pytest.raises(ValidationError):
        blog_reviews.FileNamesIn(names=["../secret.js"])


def test_blank_review_comments_are_rejected():
    """A reviewer cannot submit a comment that contains only whitespace."""
    from pydantic import ValidationError

    from ge_api.services import blog_reviews

    with pytest.raises(ValidationError):
        blog_reviews.CommentIn(
            block_id="intro",
            block_kind="p",
            block_order=0,
            block_text="Text",
            source_sha256="a" * 64,
            body="  ",
        )
