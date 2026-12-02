"""Blog draft reviews: admins and devs run rounds and read everything; a reviewer's link
opens only their own comments, and only the open round they belong to takes new ones."""

from uuid import uuid4

import jwt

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
    from ge_api.main import create_app

    paths = create_app().openapi()["paths"]
    binary = {"schema": {"type": "string", "format": "binary"}}
    upload = paths["/blog/reviews/files/{name}"]["post"]["requestBody"]
    assert upload["content"] == {"*/*": binary} and upload["required"] is True
    page = paths["/blog/reviews/versions"]["post"]["requestBody"]
    assert page["content"] == {"text/html": {"schema": {"type": "string"}}}
    served = paths["/blog/review/files/{name}"]["get"]["responses"]["200"]
    assert served["content"] == {"*/*": binary}
