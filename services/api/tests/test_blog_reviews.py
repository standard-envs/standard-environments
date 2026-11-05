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


@pytest.mark.parametrize("user_id", ["dev-admin", "dev-dev"])
@pytest.mark.parametrize("credential", ["session", "draft token"])
async def test_admins_and_devs_start_a_round_by_session_or_draft_token(
    client, users, reviews_enabled, user_id, credential
):
    """The round pins the posted text and adds the reviewer with a link token."""
    headers = as_user(user_id) if credential == "session" else draft_bearer(user_id)
    view = await start(client, headers)
    [first] = view["rounds"]
    assert first["number"] == 1 and first["closed_at"] is None
    assert first["source_sha256"] == SOURCE and first["build_commit"] == "bc2fb45e5"
    person = reviewer(view, "reader@example.com")
    assert person["rounds"] == [1] and person["token"]
    assert first["reviewer_ids"] == [person["id"]]
    detail = (
        await client.get(f"/blog/reviews/rounds/{first['id']}", headers=headers)
    ).json()
    assert [(b["block_id"], b["text"]) for b in detail["blocks"]] == [
        (b["id"], b["text"]) for b in BLOCKS
    ]


@pytest.mark.parametrize("user_id", ["dev-contributor", "dev-reviewer", "dev-lab"])
async def test_other_roles_are_refused(client, users, reviews_enabled, user_id):
    """Every author route answers 403 outside admin and dev."""
    headers = as_user(user_id)
    assert (
        await client.post("/blog/reviews/rounds", json=round_body(), headers=headers)
    ).status_code == 403
    assert (
        await client.get("/blog/reviews", params={"post_path": POST}, headers=headers)
    ).status_code == 403
    assert (await client.get("/blog/reviews/posts", headers=headers)).status_code == 403


async def test_a_draft_token_is_checked_against_the_users_role_today(
    client, users, reviews_enabled
):
    """A token minted while admin stops working once the user is not admin or dev."""
    stale = draft_bearer("dev-contributor")
    response = await client.get("/blog/reviews/posts", headers=stale)
    assert response.status_code == 403
    gone = await client.get("/blog/reviews/posts", headers=draft_bearer("dev-ghost"))
    assert gone.status_code == 401


async def test_a_draft_token_request_line_names_its_author(
    client, users, reviews_enabled, caplog
):
    """A draft-token call logs the author it resolves to, as a session's call does."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    response = await client.get(
        "/blog/reviews/posts", headers=draft_bearer("dev-admin")
    )
    assert response.status_code == 200, response.text
    [record] = [
        r for r in caplog.records if r.name == "uvicorn.error.ge_api.performance"
    ]
    assert (
        json.loads(record.message.removeprefix("api_request "))["user"] == "dev-admin"
    )


async def test_an_expired_or_foreign_draft_token_is_refused(
    client, users, reviews_enabled
):
    """Only an unexpired draft token signed with the draft key opens author routes."""
    expired = signed_tokens.mint("dev-admin", TOKEN_AUDIENCE, -TOKEN_SECONDS, KEY)
    forged = signed_tokens.mint("dev-admin", TOKEN_AUDIENCE, 60, "x" * 40)
    for token in (expired["token"], forged["token"]):
        response = await client.get(
            "/blog/reviews/posts", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401


async def test_each_token_opens_only_its_own_routes(client, users, reviews_enabled):
    """A link token is no author credential, and a draft token is no link."""
    view = await start(client)
    link = reviewer(view, "reader@example.com")["token"]
    assert (
        await client.get("/blog/reviews/posts", headers=review_bearer(link))
    ).status_code == 401
    assert (
        await client.get("/blog/review/session", headers=draft_bearer("dev-admin"))
    ).status_code == 401
    session = await client.get("/blog/review/session", headers=review_bearer(link))
    assert session.status_code == 200
    assert session.json()["can_comment"] is True and session.json()["open_round"] == 1


def signed(audience: str, **claims) -> dict[str, str]:
    """A bearer signed with the real key and issuer, for the audience given."""
    body = {"iss": signed_tokens.ISSUER, "aud": audience, "iat": 1792600000, **claims}
    token = jwt.encode(
        {**body, "jti": str(uuid4()), "exp": 4102444800}, KEY, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


async def test_a_link_shaped_token_never_passes_as_a_draft_token(
    client, users, reviews_enabled
):
    """Review finding: an author's id under the link audience opens no author route."""
    await start(client)
    forged = signed(REVIEW_AUDIENCE, sub="dev-admin", post=POST)
    assert (await client.get("/blog/reviews/posts", headers=forged)).status_code == 401
    assert (
        await client.post("/blog/reviews/rounds", json=round_body(), headers=forged)
    ).status_code == 401


async def test_a_draft_shaped_token_never_passes_as_a_link(
    client, users, reviews_enabled
):
    """Review finding: a reviewer id under the draft audience opens no link route."""
    view = await start(client)
    forged = signed(
        TOKEN_AUDIENCE, sub=reviewer(view, "reader@example.com")["id"], post=POST
    )
    assert (await client.get("/blog/review/session", headers=forged)).status_code == 401
    assert (
        await client.post("/blog/review/comments", json=comment_body(), headers=forged)
    ).status_code == 401


async def test_a_revoked_link_is_refused_on_every_reviewer_call(
    client, users, reviews_enabled
):
    """Review finding: revoking stops reads and writes though the token lives on."""
    view = await start(client)
    person = reviewer(view, "reader@example.com")
    link = review_bearer(person["token"])
    await client.post(
        f"/blog/reviews/reviewers/{person['id']}/revoke", headers=as_user("dev-admin")
    )
    for method, path, body in (
        ("GET", "/blog/review/session", None),
        ("GET", "/blog/review/comments", None),
        ("POST", "/blog/review/comments", comment_body()),
    ):
        answer = await client.request(method, path, json=body, headers=link)
        assert answer.status_code == 401, path


async def test_the_link_token_has_no_expiry_and_names_its_post(
    client, users, reviews_enabled
):
    """Whether a link works lives in the database, so the token carries no `exp`."""
    view = await start(client)
    person = reviewer(view, "reader@example.com")
    claims = jwt.decode(
        person["token"], KEY, algorithms=["HS256"], audience=REVIEW_AUDIENCE
    )
    assert claims["sub"] == person["id"] and claims["post"] == POST
    assert "exp" not in claims


async def test_a_new_round_closes_the_last_and_keeps_its_text_and_comments(
    client, users, reviews_enabled
):
    """Round 1 keeps its pinned blocks and comments after round 2 starts."""
    view = await start(client)
    first = view["rounds"][0]["id"]
    link = reviewer(view, "reader@example.com")["token"]
    await client.post(
        "/blog/review/comments", json=comment_body(), headers=review_bearer(link)
    )
    edited = [*BLOCKS[:1], {"id": "p-91e0aa4b2c", "kind": "p", "text": "Edited."}]
    view = await start(
        client, source_sha256=LATER, blocks=edited, add=[{"email": "other@example.com"}]
    )
    rounds = {r["number"]: r for r in view["rounds"]}
    assert rounds[1]["closed_at"] is not None and rounds[2]["closed_at"] is None
    assert rounds[1]["comment_count"] == 1
    detail = (
        await client.get(f"/blog/reviews/rounds/{first}", headers=as_user("dev-admin"))
    ).json()
    assert [b["text"] for b in detail["blocks"]] == [b["text"] for b in BLOCKS]
    assert [c["body"] for c in detail["comments"]] == ["Say what the loop optimizes."]


async def test_only_a_member_of_the_open_round_may_comment(
    client, users, reviews_enabled
):
    """A reviewer left out of the new round reads their comments but adds none."""
    view = await start(client)
    left_out = reviewer(view, "reader@example.com")["token"]
    await start(client, add=[{"email": "other@example.com"}])
    session = (
        await client.get("/blog/review/session", headers=review_bearer(left_out))
    ).json()
    assert session["can_comment"] is False and session["open_round"] == 2
    refused = await client.post(
        "/blog/review/comments", json=comment_body(), headers=review_bearer(left_out)
    )
    assert refused.status_code == 403


async def test_reviewers_see_only_their_own_comments_from_every_round(
    client, users, reviews_enabled
):
    """Each reviewer reads their own comments, labelled by round, and no one else's."""
    view = await start(
        client, add=[{"email": "a@example.com"}, {"email": "b@example.com"}]
    )
    a = reviewer(view, "a@example.com")
    b = reviewer(view, "b@example.com")
    await client.post(
        "/blog/review/comments",
        json=comment_body(body="From A"),
        headers=review_bearer(a["token"]),
    )
    await client.post(
        "/blog/review/comments",
        json=comment_body(body="From B"),
        headers=review_bearer(b["token"]),
    )
    await start(client, reviewer_ids=[a["id"]], add=[])
    await client.post(
        "/blog/review/comments",
        json=comment_body(body="A again", source_sha256=LATER),
        headers=review_bearer(a["token"]),
    )
    mine = (
        await client.get("/blog/review/comments", headers=review_bearer(a["token"]))
    ).json()
    assert [(c["body"], c["round_number"]) for c in mine] == [
        ("From A", 1),
        ("A again", 2),
    ]
    theirs = (
        await client.get("/blog/review/comments", headers=review_bearer(b["token"]))
    ).json()
    assert [c["body"] for c in theirs] == ["From B"]


async def test_every_admin_and_dev_reads_every_comment(client, users, reviews_enabled):
    """A dev sees comments on a round the admin started."""
    view = await start(client)
    await client.post(
        "/blog/review/comments",
        json=comment_body(),
        headers=review_bearer(reviewer(view, "reader@example.com")["token"]),
    )
    seen = await client.get(
        "/blog/reviews", params={"post_path": POST}, headers=draft_bearer("dev-dev")
    )
    assert [c["body"] for c in seen.json()["comments"]] == [
        "Say what the loop optimizes."
    ]


async def test_revoke_stops_the_link_and_readding_turns_it_back_on(
    client, users, reviews_enabled
):
    """A revoked link is refused; re-adding the address restores link and comments."""
    view = await start(client)
    person = reviewer(view, "reader@example.com")
    await client.post(
        "/blog/review/comments",
        json=comment_body(),
        headers=review_bearer(person["token"]),
    )
    revoked = await client.post(
        f"/blog/reviews/reviewers/{person['id']}/revoke", headers=as_user("dev-admin")
    )
    assert reviewer(revoked.json(), "reader@example.com")["token"] is None
    assert (
        await client.get("/blog/review/session", headers=review_bearer(person["token"]))
    ).status_code == 401
    restored = await client.post(
        f"/blog/reviews/rounds/{view['rounds'][0]['id']}/members",
        json={"email": "READER@example.com"},
        headers=as_user("dev-admin"),
    )
    again = reviewer(restored.json(), "reader@example.com")
    assert again["id"] == person["id"] and again["comment_count"] == 1
    assert (
        await client.get("/blog/review/session", headers=review_bearer(person["token"]))
    ).status_code == 200


async def test_deleting_a_reviewer_deletes_their_comments(
    client, users, reviews_enabled
):
    """A delete takes the reviewer's comments and memberships, and stops the link."""
    view = await start(client)
    person = reviewer(view, "reader@example.com")
    await client.post(
        "/blog/review/comments",
        json=comment_body(),
        headers=review_bearer(person["token"]),
    )
    after = await client.delete(
        f"/blog/reviews/reviewers/{person['id']}", headers=as_user("dev-admin")
    )
    assert after.json()["reviewers"] == [] and after.json()["comments"] == []
    assert after.json()["rounds"][0]["reviewer_ids"] == []
    assert (
        await client.get("/blog/review/session", headers=review_bearer(person["token"]))
    ).status_code == 401


async def test_one_reviewer_per_post_and_address(client, users, reviews_enabled):
    """The same address in another round, in any case, is the same reviewer."""
    view = await start(client)
    first = reviewer(view, "reader@example.com")
    view = await start(client, add=[{"email": " reader@EXAMPLE.com "}])
    assert [r["id"] for r in view["reviewers"]] == [first["id"]]
    assert view["reviewers"][0]["rounds"] == [1, 2]


async def test_a_closed_round_takes_no_new_members(client, users, reviews_enabled):
    """Adding to round 1 after round 2 started is refused."""
    view = await start(client)
    await start(client)
    response = await client.post(
        f"/blog/reviews/rounds/{view['rounds'][0]['id']}/members",
        json={"email": "late@example.com"},
        headers=as_user("dev-admin"),
    )
    assert response.status_code == 409


@pytest.mark.parametrize(
    "path",
    ["/blog/evaluation-refinement-loops/", "/blog/drafts/", "/blog/drafts/_api/"],
)
async def test_a_round_is_only_for_a_draft_page(client, users, reviews_enabled, path):
    """Reviews are keyed by a draft's href; other paths are refused."""
    response = await client.post(
        "/blog/reviews/rounds",
        json=round_body(post_path=path),
        headers=as_user("dev-admin"),
    )
    assert response.status_code == 400


async def test_unknown_or_foreign_reviewer_ids_are_refused(
    client, users, reviews_enabled
):
    """A round names only active reviewers of its own post."""
    response = await client.post(
        "/blog/reviews/rounds",
        json=round_body(add=[], reviewer_ids=[str(uuid4())]),
        headers=as_user("dev-admin"),
    )
    assert response.status_code == 400


async def test_the_export_has_one_row_per_comment_with_both_hashes(
    client, users, reviews_enabled
):
    """CSV and JSON carry the same columns; a later-version comment is marked."""
    view = await start(client)
    token = reviewer(view, "reader@example.com")["token"]
    for body, source in (("On the pin", SOURCE), ("On a redeploy", LATER)):
        await client.post(
            "/blog/review/comments",
            json=comment_body(body=body, source_sha256=source),
            headers=review_bearer(token),
        )
    round_id = view["rounds"][0]["id"]
    rows = (
        await client.get(
            "/blog/reviews/comments",
            params={"round_id": round_id},
            headers=as_user("dev-admin"),
        )
    ).json()
    assert [list(r) for r in rows] == [list(EXPORT_COLUMNS)] * 2
    marked = {r["body"]: r["on_round_text"] for r in rows}
    assert marked == {"On the pin": True, "On a redeploy": False}
    assert {r["round_source_sha256"] for r in rows} == {SOURCE}
    response = await client.get(
        "/blog/reviews/comments",
        params={"post_path": POST, "format": "csv"},
        headers=as_user("dev-admin"),
    )
    assert response.headers["content-type"].startswith("text/csv")
    table = list(csv.DictReader(io.StringIO(response.text)))
    assert [list(r) for r in table] == [list(EXPORT_COLUMNS)] * 2
    assert table[0]["block_text"] == "Evaluation is a loop."
    assert table[0]["reviewer_email"] == "reader@example.com"
    none = await client.get(
        "/blog/reviews/comments",
        params={"reviewer_id": str(uuid4())},
        headers=as_user("dev-admin"),
    )
    assert none.json() == []


@pytest.mark.parametrize("lead", ["=", "+", "-", "@", "\t", "\r", "\n"])
async def test_the_csv_export_defuses_spreadsheet_formulas(
    client, users, reviews_enabled, lead
):
    """Review finding: a cell starting with a formula character is quoted in the CSV."""
    view = await start(client, add=[{"email": "a@example.com", "name": "=Ada"}])
    token = reviewer(view, "a@example.com")["token"]
    formula = f'{lead}HYPERLINK("https://example.com","x")'
    await client.post(
        "/blog/review/comments",
        json=comment_body(body="=1+1", block_text=formula),
        headers=review_bearer(token),
    )
    exported = await client.get(
        "/blog/reviews/comments",
        params={"post_path": POST, "format": "csv"},
        headers=as_user("dev-admin"),
    )
    row = next(csv.DictReader(io.StringIO(exported.text)))
    assert row["block_text"] == f"'{formula}"
    assert row["body"] == "'=1+1" and row["reviewer_name"] == "'=Ada"
    assert not [
        v for v in row.values() if v[:1] in ("=", "+", "-", "@", "\t", "\r", "\n")
    ]
    data = await client.get(
        "/blog/reviews/comments",
        params={"post_path": POST},
        headers=as_user("dev-admin"),
    )
    assert data.json()[0]["block_text"] == formula


async def test_an_admin_api_key_reads_a_round_and_its_export(
    client, users, reviews_enabled
):
    """A `ge-sk` key, as the app's /api/ge bridge forwards it, reads rounds by id."""
    view = await start(client)
    round_id = view["rounds"][0]["id"]
    key = {"Authorization": "Bearer ge-sk-dev-admin"}
    detail = await client.get(f"/blog/reviews/rounds/{round_id}", headers=key)
    assert detail.status_code == 200
    assert [b["block_id"] for b in detail.json()["blocks"]] == [b["id"] for b in BLOCKS]
    export = await client.get(
        "/blog/reviews/comments",
        params={"round_id": round_id, "format": "csv"},
        headers=key,
    )
    assert export.status_code == 200
    assert export.text.splitlines()[0] == ",".join(EXPORT_COLUMNS)
    refused = await client.get(
        f"/blog/reviews/rounds/{round_id}",
        headers={"Authorization": "Bearer ge-sk-dev-contributor"},
    )
    assert refused.status_code == 403


async def test_the_reviews_index_lists_posts_with_rounds(
    client, users, reviews_enabled
):
    """The drafts list's index shows each reviewed post's latest title and counts."""
    view = await start(client)
    await client.post(
        "/blog/review/comments",
        json=comment_body(),
        headers=review_bearer(reviewer(view, "reader@example.com")["token"]),
    )
    await start(client, post_title="Evaluation loops, retitled")
    [post] = (
        await client.get("/blog/reviews/posts", headers=as_user("dev-admin"))
    ).json()
    assert (
        post["post_path"] == POST and post["post_title"] == "Evaluation loops, retitled"
    )
    assert post["rounds"] == 2 and post["comments"] == 1


async def test_reviews_are_off_without_the_signing_key(client, users):
    """With no draft secret, author routes say reviews are not configured."""
    response = await client.post(
        "/blog/reviews/rounds", json=round_body(), headers=as_user("dev-admin")
    )
    assert response.status_code == 503


async def test_an_address_added_by_two_requests_at_once_answers_409(
    session, users, monkeypatch
):
    """The request whose insert loses the race is told to reload, not shown a 500."""
    session.add(
        BlogReviewer(post_path=POST, email="reader@example.com", created_by="dev-admin")
    )
    await session.flush()

    async def not_yet(*_args, **_kwargs):
        """The lookup as it ran before the other request's insert landed."""
        return None

    monkeypatch.setattr(session, "scalar", not_yet)
    with pytest.raises(HTTPException) as refused:
        await blog_reviews._upsert_reviewer(
            session,
            Principal(user_id="dev-admin", role=Role.ADMIN),
            POST,
            blog_reviews.ReviewerIn(email="reader@example.com"),
        )
    assert refused.value.status_code == 409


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


async def test_each_reviewer_reads_the_version_kept_when_they_were_added(
    client, users, reviews_enabled
):
    """A later add reads the later version; the first reviewer's copy does not move."""
    first_version = await keep_version(client, FIRST_BUILD)
    later_version = await keep_version(client, LATER_BUILD)
    view = await start(client, version_id=first_version["id"])
    first = reviewer(view, "reader@example.com")
    round_id = view["rounds"][0]["id"]
    added = await client.post(
        f"/blog/reviews/rounds/{round_id}/members",
        json={"email": "late@example.com", "version_id": later_version["id"]},
        headers=as_user("dev-admin"),
    )
    assert added.status_code == 200, added.text
    late = reviewer(added.json(), "late@example.com")
    assert (first["version"], late["version"]) == (1, 2)
    assert await session_version(client, first["token"]) == 1
    page = await client.get("/blog/review/page", headers=review_bearer(first["token"]))
    assert page.status_code == 200 and f"Built at {FIRST_BUILD}" in page.text
    page = await client.get("/blog/review/page", headers=review_bearer(late["token"]))
    assert f"Built at {LATER_BUILD}" in page.text
    again = await client.post(
        f"/blog/reviews/rounds/{round_id}/members",
        json={"email": "reader@example.com", "version_id": later_version["id"]},
        headers=as_user("dev-admin"),
    )
    assert again.status_code == 200, again.text
    assert await session_version(client, first["token"]) == 1


async def test_a_new_round_moves_its_reviewers_to_its_version(
    client, users, reviews_enabled
):
    """Starting the next round is how a reviewer is shown a newer version."""
    first_version = await keep_version(client, FIRST_BUILD)
    later_version = await keep_version(client, LATER_BUILD)
    view = await start(client, version_id=first_version["id"])
    person = reviewer(view, "reader@example.com")
    await start(
        client, version_id=later_version["id"], reviewer_ids=[person["id"]], add=[]
    )
    assert await session_version(client, person["token"]) == 2


async def test_a_later_round_without_a_version_moves_its_reviewer_to_live(
    client, users, reviews_enabled
):
    """The latest round decides, so the panel and the reviewer's page agree."""
    first_version = await keep_version(client, FIRST_BUILD)
    view = await start(client, version_id=first_version["id"])
    person = reviewer(view, "reader@example.com")
    later = await start(client, reviewer_ids=[person["id"]], add=[])
    assert reviewer(later, "reader@example.com")["version"] is None
    assert await session_version(client, person["token"]) is None
    page = await client.get("/blog/review/page", headers=review_bearer(person["token"]))
    assert page.status_code == 404


async def test_a_reviewer_added_without_a_kept_version_reads_the_live_draft(
    client, users, reviews_enabled
):
    """No version is recorded when the Worker kept none, so the link reads live."""
    view = await start(client)
    added = await client.post(
        f"/blog/reviews/rounds/{view['rounds'][0]['id']}/members",
        json={"email": "plain@example.com"},
        headers=as_user("dev-admin"),
    )
    token = reviewer(added.json(), "plain@example.com")["token"]
    assert await session_version(client, token) is None
    page = await client.get("/blog/review/page", headers=review_bearer(token))
    assert page.status_code == 404


async def test_versions_are_numbered_per_post_and_a_build_is_kept_once(
    client, users, reviews_enabled
):
    """A second share of one build finds its version; each post counts from 1."""
    first = await keep_version(client, FIRST_BUILD)
    assert (await keep_version(client, FIRST_BUILD))["id"] == first["id"]
    found = await client.get(
        "/blog/reviews/versions",
        params={"post_path": POST, "build_commit": FIRST_BUILD},
        headers=draft_bearer("dev-admin"),
    )
    assert found.json() == first
    assert (await keep_version(client, LATER_BUILD))["number"] == 2
    other = "/blog/drafts/notes/harness-draft/"
    assert (await keep_version(client, FIRST_BUILD, other))["number"] == 1
    missing = await client.get(
        "/blog/reviews/versions",
        params={"post_path": POST, "build_commit": "1234567"},
        headers=draft_bearer("dev-admin"),
    )
    assert missing.status_code == 404


async def test_a_version_from_another_post_or_a_bad_commit_is_refused(
    client, users, reviews_enabled
):
    """A round can only pin its own post's versions; a commit must look like git's."""
    other = await keep_version(client, FIRST_BUILD, "/blog/drafts/notes/harness-draft/")
    refused = await client.post(
        "/blog/reviews/rounds",
        json=round_body(version_id=other["id"]),
        headers=as_user("dev-admin"),
    )
    assert refused.status_code == 400
    bad = await client.post(
        "/blog/reviews/versions",
        params={"post_path": POST, "build_commit": "unknown"},
        content="<p>page</p>",
        headers=draft_bearer("dev-admin"),
    )
    assert bad.status_code == 400


async def test_build_files_are_stored_once_and_read_back_by_a_reviewer(
    client, users, reviews_enabled
):
    """Only authors store files; a reviewer reads one by name with its content type."""
    view = await start(client)
    token = reviewer(view, "reader@example.com")["token"]
    js = "review-page.D8kT2mQa.js"
    asked = await client.post(
        "/blog/reviews/missing-files",
        json={"names": [CSS, js]},
        headers=draft_bearer("dev-admin"),
    )
    assert asked.json() == {"missing": [CSS, js]}
    url = f"/blog/reviews/files/{CSS}"
    css = {"Content-Type": "text/css"}
    stored = await client.post(
        url, content=b"p{}", headers={**draft_bearer("dev-admin"), **css}
    )
    assert stored.status_code == 204, stored.text
    await client.post(
        url, content=b"later", headers={**draft_bearer("dev-admin"), **css}
    )
    asked = await client.post(
        "/blog/reviews/missing-files",
        json={"names": [CSS, js]},
        headers=draft_bearer("dev-admin"),
    )
    assert asked.json() == {"missing": [js]}
    read = await client.get(f"/blog/review/files/{CSS}", headers=review_bearer(token))
    assert read.status_code == 200 and read.content == b"p{}"
    assert read.headers["content-type"].startswith("text/css")
    assert (
        await client.get(f"/blog/review/files/{js}", headers=review_bearer(token))
    ).status_code == 404
    assert (await client.get(f"/blog/review/files/{CSS}")).status_code == 401
    assert (
        await client.post(url, content=b"x", headers=review_bearer(token))
    ).status_code == 401
    assert (
        await client.post(url, content=b"x", headers=as_user("dev-contributor"))
    ).status_code == 403
    hidden = await client.post(
        "/blog/reviews/files/.env", content=b"x", headers=draft_bearer("dev-admin")
    )
    assert hidden.status_code == 400
    # Rolldown names a bracketed route's script chunk with a leading underscore.
    routed = "_slug_.astro_astro_type_script_index_0_lang.BxtkkQxi.js"
    asked = await client.post(
        "/blog/reviews/missing-files",
        json={"names": [routed]},
        headers=draft_bearer("dev-admin"),
    )
    assert asked.json() == {"missing": [routed]}, asked.text
    kept = await client.post(
        f"/blog/reviews/files/{routed}",
        content=b"chunk",
        headers={**draft_bearer("dev-admin"), "Content-Type": "text/javascript"},
    )
    assert kept.status_code == 204, kept.text
    read = await client.get(
        f"/blog/review/files/{routed}", headers=review_bearer(token)
    )
    assert read.status_code == 200 and read.content == b"chunk"


async def test_an_author_resolves_and_reopens_a_comment(client, users, reviews_enabled):
    """The note shows in the author view, the reviewer's own list and the export."""
    view = await start(client)
    token = reviewer(view, "reader@example.com")["token"]
    stored = await client.post(
        "/blog/review/comments", json=comment_body(), headers=review_bearer(token)
    )
    comment_id = stored.json()["id"]
    assert stored.json()["resolved_at"] is None
    resolved = await client.post(
        f"/blog/reviews/comments/{comment_id}/resolve",
        json={"resolution": "  Done in #1211.  "},
        headers=draft_bearer("dev-dev", Role.DEV),
    )
    assert resolved.status_code == 200, resolved.text
    [comment] = resolved.json()["comments"]
    assert comment["resolved_at"] and comment["resolution"] == "Done in #1211."
    [mine] = (
        await client.get("/blog/review/comments", headers=review_bearer(token))
    ).json()
    assert mine["resolved_at"] and mine["resolution"] == "Done in #1211."
    [row] = (
        await client.get(
            "/blog/reviews/comments",
            params={"post_path": POST},
            headers=as_user("dev-admin"),
        )
    ).json()
    assert row["resolved_at"] and row["resolution"] == "Done in #1211."
    reopened = await client.post(
        f"/blog/reviews/comments/{comment_id}/reopen", headers=as_user("dev-admin")
    )
    [comment] = reopened.json()["comments"]
    assert comment["resolved_at"] is None and comment["resolution"] is None


async def test_only_authors_resolve_and_an_unknown_comment_is_404(
    client, users, reviews_enabled
):
    """A reviewer's link and other roles cannot resolve; a missing id answers 404."""
    view = await start(client)
    token = reviewer(view, "reader@example.com")["token"]
    stored = await client.post(
        "/blog/review/comments", json=comment_body(), headers=review_bearer(token)
    )
    url = f"/blog/reviews/comments/{stored.json()['id']}/resolve"
    assert (
        await client.post(url, json={}, headers=review_bearer(token))
    ).status_code == 401
    assert (
        await client.post(url, json={}, headers=as_user("dev-contributor"))
    ).status_code == 403
    missing = await client.post(
        f"/blog/reviews/comments/{uuid4()}/resolve",
        json={},
        headers=as_user("dev-admin"),
    )
    assert missing.status_code == 404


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
