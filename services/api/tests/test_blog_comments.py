"""Public comments on published posts: posted from the site; admins and devs delete."""

import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from ge_api.db.tables import BlogPostComment
from ge_api.services.blog_comments import (
    COMMENT_AUDIENCE,
    WORKER_ISSUER,
)
from ge_api.settings import ApiSettings
from ge_api.testing import as_user

KEY = "blog-comment-test-key-that-is-at-least-32-bytes"
LEGACY_COMMENT_AUDIENCE = "ge-blog-comment"
# A published post's href as landing/src/lib/posts.ts toPost writes it.
POST = "/blog/evaluation-refinement-loops/"


@pytest.fixture
def comments_enabled(api_app):
    """Configure the draft signing key, which the Worker also signs comments with."""
    api_app.state.api_settings = ApiSettings(blog_draft_signing_secret=SecretStr(KEY))


def site(
    post: str = POST, *, key: str = KEY, ttl: int = 60, legacy: bool = False, **claims
) -> dict:
    """The bearer landing/worker/comments.ts mints for a comment on `post`."""
    now = int(time.time())
    body = {
        "iss": WORKER_ISSUER,
        "aud": LEGACY_COMMENT_AUDIENCE if legacy else COMMENT_AUDIENCE,
        "post": post,
        "client": "a" * 64,
        "iat": now,
        "exp": now + ttl,
        "jti": str(uuid4()),
        **claims,
    }
    if legacy:
        del body["client"]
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


async def test_comment_post_path_length_boundary(client, users, comments_enabled):
    """Accept a 512-character post path and reject one character beyond the limit."""
    valid = f"/blog/{'a' * 505}/"
    too_long = f"/blog/{'a' * 506}/"
    assert len(valid) == 512
    assert len(too_long) == 513

    accepted = await say(client, "At the limit", post=valid)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["post_path"] == valid

    rejected = await say(client, "Over the limit", post=too_long)
    assert rejected.status_code == 422
    assert (
        await client.get("/blog/comments", params={"post": valid})
    ).status_code == 200
    assert (
        await client.get("/blog/comments", params={"post": too_long})
    ).status_code == 422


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


@pytest.mark.parametrize(("name", "body"), [("a" * 81, "Hi"), (None, "a" * 5001)])
async def test_comment_fields_have_limits(client, users, comments_enabled, name, body):
    """New public comments reject overlong names and bodies."""
    response = await say(client, body, name=name)
    assert response.status_code == 422


async def test_public_comment_reads_are_paged_without_losing_deleted_cursors(
    client, users, session
):
    """Tied timestamps page correctly after deleting the cursor row."""
    stamp = datetime(2026, 10, 25, 20, tzinfo=UTC)
    session.add_all(
        BlogPostComment(post_path=POST, body=str(i), created_at=stamp)
        for i in range(101)
    )
    await session.flush()
    first = await client.get("/blog/comments", params={"post": POST, "limit": 50})
    assert len(first.json()) == 50
    cursor = first.headers["x-next-cursor"]
    deleted = first.json()[-1]["id"]
    await client.delete(f"/blog/comments/{deleted}", headers=as_user("dev-admin"))
    second = await client.get("/blog/comments", params={"post": POST, "cursor": cursor})
    third = await client.get(
        "/blog/comments",
        params={"post": POST, "cursor": second.headers["x-next-cursor"]},
    )
    assert len(second.json()) == 50 and len(third.json()) == 1
    assert (
        len({c["id"] for response in [first, second, third] for c in response.json()})
        == 101
    )
    assert "x-next-cursor" not in third.headers


@pytest.mark.parametrize("claimed", [None, "attacker", 17])
async def test_an_unsigned_client_identity_is_refused(
    client, users, comments_enabled, claimed
):
    """Only an edge-signed HMAC identity may consume an anonymous quota."""
    response = await client.post(
        "/blog/comments",
        json={"post": POST, "body": "Hi", "client": "b" * 64},
        headers=site(client=claimed),
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "audience",
    [
        [COMMENT_AUDIENCE],
        [LEGACY_COMMENT_AUDIENCE],
        [COMMENT_AUDIENCE, LEGACY_COMMENT_AUDIENCE],
    ],
)
async def test_comment_signatures_require_one_exact_audience(
    client, comments_enabled, audience
):
    """Array audiences cannot make a new token acceptable to an old API."""
    response = await client.post(
        "/blog/comments",
        json={"post": POST, "body": "Hi"},
        headers=site(aud=audience),
    )
    assert response.status_code == 401


def test_new_worker_signature_is_rejected_by_old_api_verifier():
    """Worker-first deployments cannot write through the old audience check."""
    token = site()["Authorization"].removeprefix("Bearer ")
    with pytest.raises(jwt.InvalidAudienceError):
        jwt.decode(
            token,
            KEY,
            algorithms=["HS256"],
            audience=LEGACY_COMMENT_AUDIENCE,
            issuer=WORKER_ISSUER,
            options={"require": ["post", "iat", "exp"]},
        )


async def test_a_new_comment_token_cannot_fall_back_to_legacy_without_a_client(
    client, comments_enabled
):
    """A v2 signature without the required client identity is refused."""
    response = await client.post(
        "/blog/comments",
        json={"post": POST, "body": "Hi"},
        headers=site(legacy=True, aud=COMMENT_AUDIENCE),
    )
    assert response.status_code == 401


@pytest.mark.parametrize("declared", [None, "1", "65537", "9" * 5000])
async def test_api_rejects_oversized_streams_before_json_parsing(
    client, comments_enabled, declared
):
    """Missing or dishonest Content-Length cannot bypass the API body bound."""
    consumed = 0

    async def chunks():
        """Supply more bytes than allowed, without allocating an unbounded body."""
        nonlocal consumed
        for _ in range(4):
            consumed += 1
            yield b" " * (32 * 1024)

    headers = site()
    if declared is not None:
        headers["content-length"] = declared
    response = await client.post("/blog/comments", content=chunks(), headers=headers)
    assert response.status_code == 413
    assert consumed == (3 if declared in (None, "1") else 0)


async def test_field_limits_apply_after_trimming(client, users, comments_enabled):
    """Ordinary names and comments remain valid at each normalized boundary."""
    response = await say(client, " " + "x" * 5000 + " ", name=" " + "a" * 80 + " ")
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "a" * 80
    assert response.json()["body"] == "x" * 5000


async def test_client_rate_is_shared_across_posts_and_survives_moderation(
    client, users, comments_enabled
):
    """Deleting comments never refunds the client's durable quota."""
    for i in range(5):
        made = await say(client, "Hi", post=f"/blog/post-{i}/")
        assert made.status_code == 200, made.text
        assert (
            await client.delete(
                f"/blog/comments/{made.json()['id']}", headers=as_user("dev-admin")
            )
        ).status_code == 200
    refused = await say(client, "One more")
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["retry-after"]) <= 600


async def test_post_rate_is_shared_across_clients(client, users, comments_enabled):
    """Thirty accepted comments exhaust a post's window, even from different clients."""
    for i in range(30):
        response = await client.post(
            "/blog/comments",
            json={"post": POST, "body": "Hi"},
            headers=site(client=f"{i:064x}"),
        )
        assert response.status_code == 200, response.text
    refused = await say(client, "Another")
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["retry-after"]) <= 3600


@pytest.mark.parametrize(
    ("client_count", "client_seconds", "post_count", "post_seconds", "retry"),
    [
        (5, 20, 30, 900, 900),
        (5, 500, 30, 80, 500),
        (5, 20, 30, 900.25, 901),
        (5, -1, 30, 900, 900),
        (4, 500, 30, 900, 900),
        (5, 500, 30, -1, 500),
        (5, 500, 29, 900, 500),
    ],
)
async def test_refused_admission_waits_for_every_quota_without_charging_either(
    session, monkeypatch, client_count, client_seconds, post_count, post_seconds, retry
):
    """Retry waits for all exhausted windows; refusal leaves both quotas untouched."""
    import sqlalchemy as sa
    from fastapi import HTTPException

    from ge_api.db.tables import BlogCommentRate
    from ge_api.services import blog_comments

    now = datetime(2026, 10, 30, 12, tzinfo=UTC)

    async def fixed_clock(_session):
        """Keep expiry rounding independent of test runtime or the host clock."""
        return now

    monkeypatch.setattr(blog_comments, "database_now", fixed_clock)
    expected = {
        "client:" + "a" * 64: (client_count, now + timedelta(seconds=client_seconds)),
        "post:" + POST: (post_count, now + timedelta(seconds=post_seconds)),
    }
    session.add_all(
        BlogCommentRate(key=key, accepted=count, expires_at=expiry)
        for key, (count, expiry) in expected.items()
    )
    await session.flush()
    with pytest.raises(HTTPException) as raised:
        await blog_comments.add_comment(
            session,
            blog_comments.PublicCommentIn(post=POST, body="Refused"),
            (POST, "a" * 64),
        )
    assert raised.value.status_code == 429
    assert raised.value.headers == {"Retry-After": str(retry)}
    # Even a caller that catches the refusal cannot persist a reset or increment.
    await session.flush()
    rows = await session.scalars(
        sa.select(BlogCommentRate).execution_options(populate_existing=True)
    )
    assert {row.key: (row.accepted, row.expires_at) for row in rows} == expected
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(BlogPostComment))
        == 0
    )


async def test_expired_rate_windows_are_cleaned_and_restart(
    client, users, comments_enabled, session
):
    """Expired quota rows release clients and posts and are reclaimed on admission."""
    from ge_api.db.tables import BlogCommentRate

    expired = datetime.now(UTC) - timedelta(seconds=1)
    session.add_all(
        [
            BlogCommentRate(key="client:" + "a" * 64, accepted=5, expires_at=expired),
            BlogCommentRate(key="post:" + POST, accepted=30, expires_at=expired),
            BlogCommentRate(key="client:" + "b" * 64, accepted=5, expires_at=expired),
        ]
    )
    await session.flush()
    assert (await say(client, "New window")).status_code == 200
    assert await session.get(BlogCommentRate, "client:" + "b" * 64) is None
    assert (await session.get(BlogCommentRate, "client:" + "a" * 64)).accepted == 1


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"cursor": "broken"},
        {"cursor": "2026-10-25T20:00:00|" + str(uuid4())},
    ],
)
async def test_invalid_comment_pages_are_refused(client, params):
    """Page sizes are bounded and cursor timestamps must carry their timezone."""
    response = await client.get("/blog/comments", params={"post": POST, **params})
    assert response.status_code in (400, 422)


async def test_preexisting_comments_above_the_cap_remain_readable_and_moderatable(
    client, users, comments_enabled, session
):
    """Capacity limits apply only to new writes, preserving every legacy comment."""
    session.add_all(BlogPostComment(post_path=POST, body=str(i)) for i in range(1001))
    await session.flush()
    assert (await say(client, "New comment")).status_code == 409
    found = []
    cursor = None
    while True:
        params = {"post": POST, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = await client.get("/blog/comments", params=params)
        found.extend(page.json())
        cursor = page.headers.get("x-next-cursor")
        if not cursor:
            break
    assert len(found) == 1001
    for comment in found[-2:]:
        assert (
            await client.delete(
                f"/blog/comments/{comment['id']}", headers=as_user("dev-admin")
            )
        ).status_code == 200
    assert (await say(client, "A slot reopened")).status_code == 200


@pytest.mark.parametrize("scope", ["client", "post", "capacity"])
async def test_parallel_transactions_cannot_overrun_client_post_or_capacity_limits(
    isolated_engine, scope
):
    """Independent connections cannot exceed any shared quota."""
    import asyncio

    import sqlalchemy as sa
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import BlogCommentRate
    from ge_api.services.blog_comments import PublicCommentIn, add_comment

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    post = f"/blog/race-{scope}/"
    async with factory.begin() as setup:
        if scope == "capacity":
            setup.add_all(
                BlogPostComment(post_path=post, body="Existing") for _ in range(999)
            )
        else:
            key = "client:" + "c" * 64 if scope == "client" else f"post:{post}"
            setup.add(
                BlogCommentRate(
                    key=key,
                    accepted=4 if scope == "client" else 29,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )

    async def write(i):
        """Admit through an independent transaction, as another replica does."""
        client = "c" * 64 if scope == "client" else f"{i + 1:064x}"
        path = f"/blog/race-client-{i}/" if scope == "client" else post
        try:
            async with factory.begin() as connection:
                await add_comment(
                    connection,
                    PublicCommentIn(post=path, body="Contender"),
                    (path, client),
                )
            return 200, None
        except HTTPException as exc:
            return exc.status_code, exc.detail

    outcomes = await asyncio.wait_for(
        asyncio.gather(*(write(i) for i in range(8))), timeout=10
    )
    assert sum(status == 200 for status, _ in outcomes) == 1, (scope, outcomes)
    # After contention ends, retries must reach the real quota or capacity refusal.
    for i, (_, detail) in enumerate(outcomes):
        if detail == "Comments are busy. Try again in a second.":
            outcomes[i] = await write(i)
    statuses = [status for status, _ in outcomes]
    assert statuses.count(200) == 1, (scope, statuses)
    assert statuses.count(409 if scope == "capacity" else 429) == 7
    async with factory() as check:
        total = await check.scalar(
            sa.select(sa.func.count()).select_from(BlogPostComment)
        )
        assert total == (1000 if scope == "capacity" else 1)
        if scope != "capacity":
            assert (await check.get(BlogCommentRate, key)).accepted == (
                5 if scope == "client" else 30
            )


async def test_unrelated_admissions_finish_before_an_open_transaction_commits(
    isolated_engine,
):
    """Holding one client's post transaction does not reject or delay another pair."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.blog_comments import PublicCommentIn, add_comment

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory.begin() as held:
        await add_comment(
            held, PublicCommentIn(post=POST, body="Held"), (POST, "a" * 64)
        )

        async def unrelated():
            """Commit an unrelated comment while the first transaction remains open."""
            post = "/blog/independent/"
            async with factory.begin() as other:
                return await add_comment(
                    other,
                    PublicCommentIn(post=post, body="Independent"),
                    (post, "b" * 64),
                )

        made = await asyncio.wait_for(unrelated(), timeout=3)
        assert made.body == "Independent"


@pytest.mark.parametrize("scope", ["client", "post"])
async def test_contended_quota_locks_reject_promptly_without_charging_or_leaking(
    isolated_engine, scope
):
    """A held client or post rejects contention while unrelated work still commits."""
    import asyncio

    import sqlalchemy as sa
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import BlogCommentRate
    from ge_api.services.blog_comments import PublicCommentIn, add_comment

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    other_post = "/blog/independent/"
    contender_post = other_post if scope == "client" else POST
    contender_client = "a" * 64 if scope == "client" else "b" * 64

    async def contender():
        """Close the failed transaction so any earlier acquired key is released."""
        with pytest.raises(HTTPException) as raised:
            async with factory.begin() as connection:
                await add_comment(
                    connection,
                    PublicCommentIn(post=contender_post, body="Contender"),
                    (contender_post, contender_client),
                )
        assert raised.value.status_code == 429
        assert raised.value.headers == {"Retry-After": "1"}
        assert raised.value.detail == "Comments are busy. Try again in a second."

    async with factory.begin() as held:
        await add_comment(
            held, PublicCommentIn(post=POST, body="Held"), (POST, "a" * 64)
        )
        await asyncio.wait_for(
            asyncio.gather(*(contender() for _ in range(8))), timeout=3
        )
        # This pair reuses the contender's free key, proving rollback releases it.
        async with factory.begin() as independent:
            made = await asyncio.wait_for(
                add_comment(
                    independent,
                    PublicCommentIn(post=other_post, body="Independent"),
                    (other_post, "b" * 64),
                ),
                timeout=3,
            )
        assert made.body == "Independent"
    async with factory.begin() as retry:
        await add_comment(
            retry,
            PublicCommentIn(post=contender_post, body="Retried"),
            (contender_post, contender_client),
        )
    async with factory() as check:
        assert (
            await check.scalar(sa.select(sa.func.count()).select_from(BlogPostComment))
            == 3
        )
        rates = {
            row.key: row.accepted
            for row in await check.scalars(sa.select(BlogCommentRate))
        }
        assert rates == {
            "client:" + "a" * 64: 2 if scope == "client" else 1,
            "client:" + "b" * 64: 1 if scope == "client" else 2,
            "post:" + POST: 1 if scope == "client" else 2,
            "post:" + other_post: 2 if scope == "client" else 1,
        }


async def test_expired_cleanup_skips_locked_rows_and_bounds_each_batch(isolated_engine):
    """A locked expired quota cannot stall an unrelated admission's bounded sweep."""
    import asyncio

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import BlogCommentRate
    from ge_api.services.blog_comments import (
        RATE_CLEANUP_LIMIT,
        PublicCommentIn,
        add_comment,
    )

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    expired = datetime.now(UTC) - timedelta(hours=1)
    async with factory.begin() as setup:
        setup.add_all(
            BlogCommentRate(key=f"client:{i:064x}", accepted=5, expires_at=expired)
            for i in range(RATE_CLEANUP_LIMIT + 2)
        )
    async with factory.begin() as held:
        await held.scalar(
            sa.select(BlogCommentRate)
            .where(BlogCommentRate.key == f"client:{0:064x}")
            .with_for_update()
        )

        async def unrelated():
            """Exercise cleanup without sharing the held client's identity or post."""
            async with factory.begin() as other:
                await add_comment(
                    other,
                    PublicCommentIn(post=POST, body="Independent"),
                    (POST, "a" * 64),
                )

        await asyncio.wait_for(unrelated(), timeout=3)
        async with factory() as check:
            remaining = list(
                await check.scalars(
                    sa.select(BlogCommentRate.key).where(
                        BlogCommentRate.expires_at <= expired
                    )
                )
            )
        assert len(remaining) == 2
        assert f"client:{0:064x}" in remaining


async def test_cleanup_cannot_delete_an_uncommitted_renewed_window(isolated_engine):
    """A sweep skips a renewed window whose committed version still looks expired."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import BlogCommentRate
    from ge_api.services.blog_comments import PublicCommentIn, _admit, add_comment

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    key = "client:" + "a" * 64
    async with factory.begin() as setup:
        setup.add(
            BlogCommentRate(
                key=key, accepted=5, expires_at=datetime.now(UTC) - timedelta(hours=1)
            )
        )
    async with factory.begin() as renewed:
        await _admit(renewed, POST, "a" * 64)
        await renewed.flush()

        async def unrelated():
            """Sweep from a second transaction while the fresh window is uncommitted."""
            post = "/blog/sweeper/"
            async with factory.begin() as other:
                await add_comment(
                    other, PublicCommentIn(post=post, body="Sweep"), (post, "b" * 64)
                )

        await asyncio.wait_for(unrelated(), timeout=3)
    async with factory() as check:
        bucket = await check.get(BlogCommentRate, key)
        assert bucket is not None and bucket.accepted == 1
        assert bucket.expires_at > datetime.now(UTC)


@pytest.mark.parametrize("claimed", [None, "a" * 64])
async def test_old_worker_tokens_are_refused_without_charging_public_quotas(
    client, comments_enabled, session, claimed
):
    """Old signatures cannot exhaust a shared quota, even with a claimed client."""
    import sqlalchemy as sa

    from ge_api.db.tables import BlogCommentRate

    for i in range(6):
        post = f"/blog/legacy-{i}/"
        response = await client.post(
            "/blog/comments",
            json={"post": post, "body": "Old page"},
            headers=site(
                post,
                legacy=claimed is None,
                aud=LEGACY_COMMENT_AUDIENCE,
                client=claimed,
            ),
        )
        assert response.status_code == 401, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(BlogCommentRate))
        == 0
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(BlogPostComment))
        == 0
    )
    assert (await client.get("/blog/comments", params={"post": POST})).json() == []
    assert (await say(client, "New Worker has its own quota")).status_code == 200


@pytest.mark.parametrize(
    "claims",
    [
        {},
        {"ttl": 61},
        {"ttl": -1},
        {"iat": int(time.time()) + 120, "exp": int(time.time()) + 180},
        {"iat": str(int(time.time()))},
        {"exp": str(int(time.time()) + 60)},
    ],
)
async def test_old_worker_signatures_are_refused_regardless_of_lifetime(
    client, users, comments_enabled, claims
):
    """Neither current nor malformed legacy timestamps allow an old signature."""
    response = await client.post(
        "/blog/comments",
        json={"post": POST, "body": "Hi"},
        headers=site(legacy=True, **claims),
    )
    assert response.status_code == 401


async def test_legacy_readers_keep_the_complete_array_within_bounds(client, session):
    """Old scripts retain complete arrays within both compatibility ceilings."""
    session.add_all(BlogPostComment(post_path=POST, body=str(i)) for i in range(101))
    await session.flush()
    legacy = await client.get("/blog/comments", params={"post": POST})
    assert legacy.status_code == 200 and len(legacy.json()) == 101
    assert "x-next-cursor" not in legacy.headers
    paged = await client.get("/blog/comments", params={"post": POST, "limit": 50})
    assert len(paged.json()) == 50
    assert 'rel="next"' in paged.headers["link"]


@pytest.mark.parametrize("kind", ["rows", "bytes", "escaped-bytes"])
async def test_oversized_legacy_arrays_require_explicit_pagination(
    client, session, monkeypatch, kind
):
    """Metadata rejects oversized arrays before loading their comment bodies."""
    from ge_api.services import blog_comments

    monkeypatch.setattr(blog_comments, "COMMENT_POST_LIMIT", 3)
    monkeypatch.setattr(
        blog_comments, "LEGACY_RESPONSE_BYTES", 512 if kind != "rows" else 8192
    )
    bodies = (
        ["Small"] * 4
        if kind == "rows"
        else ["x" * 600 if kind == "bytes" else "\n" * 200]
    )
    session.add_all(BlogPostComment(post_path=POST, body=body) for body in bodies)
    await session.flush()
    legacy = await client.get("/blog/comments", params={"post": POST})
    assert legacy.status_code == 409
    assert "pagination" in legacy.json()["detail"]
    assert 'rel="first"' in legacy.headers["link"]
    page = await client.get("/blog/comments", params={"post": POST, "limit": 1})
    assert page.status_code == 200 and page.json()[0]["body"] in bodies


async def test_page_byte_budget_continues_all_historical_comments(
    client, session, monkeypatch
):
    """A byte-limited page still continues through every historical row."""
    from ge_api.services import blog_comments

    monkeypatch.setattr(blog_comments, "COMMENT_PAGE_BYTES", 700)
    stamp = datetime(2026, 10, 25, 20, tzinfo=UTC)
    session.add_all(
        BlogPostComment(
            post_path=POST, body=str(i) * 100, created_at=stamp + timedelta(seconds=i)
        )
        for i in range(3)
    )
    await session.flush()
    found = []
    cursor = None
    while True:
        params = {"post": POST, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = await client.get("/blog/comments", params=params)
        assert page.status_code == 200
        assert len(page.content) <= 700
        assert len(page.json()) == 1
        found.extend(c["body"] for c in page.json())
        cursor = page.headers.get("x-next-cursor")
        if not cursor:
            break
    assert found == [str(i) * 100 for i in range(3)]


async def test_one_oversized_historical_row_is_reported_and_retained(
    client, session, monkeypatch
):
    """An exceptional row is identified explicitly and later comments stay reachable."""
    from ge_api.services import blog_comments

    monkeypatch.setattr(blog_comments, "COMMENT_PAGE_BYTES", 700)
    stamp = datetime(2026, 10, 25, 20, tzinfo=UTC)
    large = BlogPostComment(post_path=POST, body="x" * 800, created_at=stamp)
    session.add_all(
        [
            large,
            BlogPostComment(
                post_path=POST, body="Later", created_at=stamp + timedelta(seconds=1)
            ),
        ]
    )
    await session.flush()
    response = await client.get("/blog/comments", params={"post": POST, "limit": 50})
    assert response.status_code == 413
    assert str(large.id) in response.json()["detail"]
    assert "remains stored" in response.json()["detail"]
    assert (await session.get(BlogPostComment, large.id)).body == "x" * 800
    later = await client.get(
        "/blog/comments",
        params={"post": POST, "limit": 50, "cursor": response.headers["x-next-cursor"]},
    )
    assert [c["body"] for c in later.json()] == ["Later"]
