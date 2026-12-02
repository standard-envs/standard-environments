"""Blog draft reviews: admins and devs run rounds and read everything; a reviewer's link
opens only their own comments, and only the open round they belong to takes new ones."""

import csv
import io
import json
import logging
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from ge_api.db.tables import BlogReviewer
from ge_api.services import blog_reviews, signed_tokens
from ge_api.services.blog_drafts import TOKEN_AUDIENCE, TOKEN_SECONDS, issue_token
from ge_api.services.blog_reviews import EXPORT_COLUMNS, REVIEW_AUDIENCE
from ge_api.settings import ApiSettings
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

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


@pytest.fixture
def reviews_enabled(api_app):
    """Configure the draft signing key, which also signs review links."""
    api_app.state.api_settings = ApiSettings(blog_draft_signing_secret=SecretStr(KEY))


def draft_bearer(user_id: str, role: Role = Role.ADMIN) -> dict[str, str]:
    """The `ge_drafts` cookie token the Worker forwards, minted as the API mints it."""
    settings = ApiSettings(blog_draft_signing_secret=SecretStr(KEY))
    token = issue_token(Principal(user_id=user_id, role=role), settings)["token"]
    return {"Authorization": f"Bearer {token}"}


def review_bearer(token: str) -> dict[str, str]:
    """A reviewer link token as the Worker forwards it."""
    return {"Authorization": f"Bearer {token}"}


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


def comment_body(block: dict = BLOCKS[1], **changes) -> dict:
    """A comment as the reviewer script posts it."""
    return {
        "block_id": block["id"],
        "block_kind": block["kind"],
        "block_order": BLOCKS.index(block),
        "block_text": block["text"],
        "source_sha256": SOURCE,
        "body": "Say what the loop optimizes.",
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










































# Build commits as the landing build writes `ge-build-commit` (git rev-parse HEAD).
FIRST_BUILD = "066be821f6104a1cdc06f6858cfa5d951143b54e"
LATER_BUILD = "5d6791225a1c3e9f0b7d4c2a8e6f1b3d5c7a9e0f"
# A build file as Vite names it, and a kept page as the Worker's keptHtml writes it.
CSS = "blog.BqL3x9Zk.css"


def kept_page(commit: str) -> str:
    """The draft page built at `commit`, its /_astro/ URLs pointed under the draft."""
    return (
        f'<!doctype html><meta name="ge-build-commit" content="{commit}">'
        f'<link rel="stylesheet" href="{POST}_review/files/{CSS}">'
        f"<h1>Built at {commit}</h1>"
    )


async def keep_version(client, commit: str, post: str = POST) -> dict:
    """Store a build's page as the Worker does on a share, and return the version."""
    response = await client.post(
        "/blog/reviews/versions",
        params={"post_path": post, "build_commit": commit},
        content=kept_page(commit),
        headers={
            **draft_bearer("dev-admin"),
            "Content-Type": "text/html; charset=utf-8",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def session_version(client, token: str) -> int | None:
    """The version a reviewer's link reads, as the Worker asks for it."""
    response = await client.get("/blog/review/session", headers=review_bearer(token))
    assert response.status_code == 200, response.text
    return response.json()["version"]




















def test_kept_version_routes_describe_their_raw_bodies_in_openapi() -> None:
    """Files and pages travel as raw bytes, so the spec names them, never JSON."""
    from ge_api.main import create_app

    paths = create_app().openapi()["paths"]
    binary = {"schema": {"type": "string", "format": "binary"}}
    upload = paths["/blog/reviews/files/{name}"]["post"]["requestBody"]
    assert upload["content"] == {"*/*": binary} and upload["required"] is True
    page = paths["/blog/reviews/versions"]["post"]["requestBody"]
    assert page["content"] == {"text/html": {"schema": {"type": "string"}}}
    served = paths["/blog/review/files/{name}"]["get"]["responses"]["200"]
    assert served["content"] == {"*/*": binary}
