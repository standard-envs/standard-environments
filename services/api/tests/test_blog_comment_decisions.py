"""Mocked public comment paging, quota writes and cleanup (C2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Scalars
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import BlogCommentRate, BlogPostComment
from ge_api.services import blog_comments as comments

POST = "/blog/test-guide/"
OTHER = "/blog/other-guide/"
CLIENT = "a" * 64
NOW = datetime(2026, 12, 8, 9, tzinfo=UTC)
CLIENT_KEY = f"client:{CLIENT}"
POST_KEY = f"post:{POST}"


def comment_row(identifier, **fields):
    """A stored comment with deterministic identity and a UTC timestamp."""
    return BlogPostComment(
        **(
            dict(
                id=UUID(int=identifier),
                post_path=POST,
                name="Reader",
                body=f"Comment {identifier}",
                created_at=NOW,
            )
            | fields
        )
    )


def cursor_for(row):
    """The timestamp and identifier of a comment boundary."""
    return f"{row.created_at.isoformat()}|{row.id}"


def legacy_query():
    """One bounded snapshot of the requested post's aggregate and display rows."""
    limited = (
        sa.select(BlogPostComment.body, BlogPostComment.name, BlogPostComment.post_path)
        .where(BlogPostComment.post_path == POST)
        .limit(comments.COMMENT_POST_LIMIT + 1)
        .subquery()
    )
    totals = (
        sa.select(
            sa.func.count().label("comments"),
            sa.func.coalesce(
                sa.func.sum(
                    comments._json_size(
                        limited.c.body, limited.c.name, limited.c.post_path
                    )
                ),
                0,
            ).label("bytes"),
        )
        .select_from(limited)
        .subquery()
    )
    fits = sa.and_(
        totals.c.comments <= comments.COMMENT_POST_LIMIT,
        totals.c.bytes + 2 <= comments.LEGACY_RESPONSE_BYTES,
    )
    return (
        sa.select(fits, BlogPostComment)
        .select_from(totals)
        .outerjoin(BlogPostComment, sa.and_(fits, BlogPostComment.post_path == POST))
        .order_by(BlogPostComment.created_at, BlogPostComment.id)
        .limit(comments.COMMENT_POST_LIMIT + 1)
    )


@pytest.mark.parametrize("case", ["empty", "fits", "count-bound", "byte-bound"])
async def test_legacy_comments_returns_complete_array_or_explicit_no_fit(case):
    """The one aggregate/outer-join read never returns a silently cut-off array."""
    session = Mock(spec=AsyncSession)
    rows = [comment_row(1), comment_row(2), comment_row(3, post_path=OTHER)]
    # Model the aggregate result, not thousands of actual body rows.
    count = (
        comments.COMMENT_POST_LIMIT + 1
        if case == "count-bound"
        else 0
        if case == "empty"
        else 2
    )
    size = comments.LEGACY_RESPONSE_BYTES if case == "byte-bound" else 256 * count

    async def execute(statement):
        """Model the join's result only when the complete bounded query matches."""
        assert statement.compare(legacy_query())
        fits = (
            count <= comments.COMMENT_POST_LIMIT
            and size + 2 <= comments.LEGACY_RESPONSE_BYTES
        )
        selected = (
            [row for row in rows if row.post_path == POST] if fits and count else []
        )
        return Result([(True, row) for row in selected] or [(fits, None)])

    session.execute.side_effect = execute
    actual = await comments.legacy_comments(session, POST)
    if case in {"count-bound", "byte-bound"}:
        assert actual is None
    else:
        assert [row.id for row in actual] == (
            [rows[0].id, rows[1].id] if case == "fits" else []
        )
    session.execute.assert_awaited_once()
    session.scalars.assert_not_awaited()


class PageRead:
    """A session serving exactly the scoped metadata and body queries for one page."""

    def __init__(self, rows, sizes, *, limit, boundary=None, selected=(), deleted=()):
        """Model immutable rows and independent serialized size metadata."""
        self.rows = rows
        self.sizes = sizes
        self.limit = limit
        self.boundary = boundary
        self.selected = list(selected)
        self.deleted = set(deleted)
        self.session = Mock(spec=AsyncSession)
        self.session.execute.side_effect = self.metadata
        self.session.scalars.side_effect = self.bodies

    def scoped(self):
        """Select one post and, when present, its strict tuple cursor boundary."""
        query = sa.select(BlogPostComment).where(BlogPostComment.post_path == POST)
        if self.boundary is not None:
            stamp, identifier = self.boundary
            query = query.where(
                sa.tuple_(BlogPostComment.created_at, BlogPostComment.id)
                > sa.tuple_(sa.literal(stamp), sa.literal(identifier))
            )
        return query

    def eligible(self):
        """The modeled result of the post and cursor predicates, oldest first."""
        return sorted(
            (
                row
                for row in self.rows
                if row.post_path == POST
                and (self.boundary is None or (row.created_at, row.id) > self.boundary)
            ),
            key=lambda row: (row.created_at, row.id),
        )

    async def metadata(self, statement):
        """Return only the matching page's bounded metadata projection."""
        expected = (
            self.scoped()
            .with_only_columns(
                BlogPostComment.id,
                BlogPostComment.created_at,
                comments._json_size(
                    BlogPostComment.body,
                    BlogPostComment.name,
                    BlogPostComment.post_path,
                ),
            )
            .order_by(BlogPostComment.created_at, BlogPostComment.id)
            .limit(self.limit + 1)
        )
        assert statement.compare(expected)
        return Result(
            [
                (row.id, row.created_at, self.sizes[row.id])
                for row in self.eligible()[: self.limit + 1]
            ]
        )

    async def bodies(self, statement):
        """Read only the independently expected selected IDs, excluding deleted rows."""
        expected = (
            self.scoped()
            .where(BlogPostComment.id.in_(self.selected))
            .order_by(BlogPostComment.created_at, BlogPostComment.id)
        )
        assert statement.compare(expected)
        return Scalars(
            [
                row
                for row in self.eligible()
                if row.id in self.selected and row.id not in self.deleted
            ]
        )


@pytest.mark.parametrize(
    "cursor",
    [
        "broken",
        "2026-12-08T09:00:00|00000000-0000-0000-0000-000000000001",
        f"{NOW.isoformat()}|bad-id",
    ],
)
async def test_list_comments_refuses_invalid_cursor_before_read(cursor):
    """A cursor must have a timezone-aware timestamp and a valid row identity."""
    session = Mock(spec=AsyncSession)
    with pytest.raises(HTTPException) as exc:
        await comments.list_comments(session, POST, limit=2, cursor=cursor)
    assert (exc.value.status_code, exc.value.detail) == (400, "invalid comment cursor")
    session.execute.assert_not_awaited()
    session.scalars.assert_not_awaited()


@pytest.mark.parametrize("case", ["terminal", "count", "bytes", "deleted-boundary"])
async def test_page_bounds_and_cursor_use_ordered_metadata_before_body_read(case):
    """Page by count or bytes, without losing ties or a deleted selected row."""
    first = comment_row(1)
    second = comment_row(3)
    third = comment_row(4, created_at=NOW + timedelta(seconds=1))
    foreign = comment_row(9, post_path=OTHER)
    rows = [third, foreign, second, first]
    boundary = (NOW, UUID(int=2)) if case == "deleted-boundary" else None
    sizes = {row.id: 300 for row in rows}
    if case == "bytes":
        # Only logical metadata is large, not an actual large object.
        sizes[first.id] = comments.COMMENT_PAGE_BYTES - 100
    if case == "terminal":
        rows.remove(third)
    selected = (
        [first.id]
        if case == "bytes"
        else [second.id, third.id]
        if boundary
        else [first.id, second.id]
    )
    page = PageRead(
        rows,
        sizes,
        limit=2,
        boundary=boundary,
        selected=selected,
        deleted=[second.id] if case == "deleted-boundary" else [],
    )
    result, next_cursor = await comments.list_comments(
        page.session,
        POST,
        limit=2,
        cursor=f"{NOW.isoformat()}|{UUID(int=2)}" if boundary else None,
    )
    assert [row.id for row in result] == (
        [third.id] if case == "deleted-boundary" else selected
    )
    assert next_cursor == (
        cursor_for(first)
        if case == "bytes"
        else cursor_for(second)
        if case == "count"
        else None
    )
    page.session.execute.assert_awaited_once()
    page.session.scalars.assert_awaited_once()


async def test_page_empty_metadata_never_reads_bodies():
    """An empty scoped page returns a terminal empty array without a body query."""
    foreign = comment_row(3, post_path=OTHER)
    page = PageRead([foreign], {foreign.id: 300}, limit=2)
    assert await comments.list_comments(page.session, POST, limit=2) == ([], None)
    page.session.scalars.assert_not_awaited()


async def test_oversized_first_comment_returns_notice_and_cursor_without_body():
    """An exceptional old row remains stored and supplies a continuation."""
    huge, later = comment_row(1), comment_row(2)
    page = PageRead(
        [huge, later],
        {huge.id: comments.COMMENT_PAGE_BYTES + 1, later.id: 300},
        limit=2,
    )
    with pytest.raises(HTTPException) as exc:
        await comments.list_comments(page.session, POST, limit=2)
    assert exc.value.status_code == 413
    assert str(huge.id) in exc.value.detail and "remains stored" in exc.value.detail
    assert exc.value.headers["X-Next-Cursor"] == cursor_for(huge)
    link = exc.value.headers["Link"]
    assert link.endswith('>; rel="next"')
    query = urlsplit(link.split(">", 1)[0][1:]).query
    assert parse_qs(query) == {
        "post": [POST],
        "limit": ["2"],
        "cursor": [cursor_for(huge)],
    }
    page.session.scalars.assert_not_awaited()
    page.session.delete.assert_not_awaited()


def test_explicit_anonymous_name_and_invalid_nontext_body():
    """Null names are valid and non-text bodies remain invalid."""
    assert comments.PublicCommentIn(post=POST, body="Text", name=None).name is None
    with pytest.raises(ValidationError):
        comments.PublicCommentIn(post=POST, body=23)


class QuotaRead:
    """Respond to the exact lock, count and bucket statements for one reservation."""

    def __init__(self, monkeypatch, *, buckets=(), count=0, busy=False):
        """Model stored quotas and record the actual reservation operation sequence."""
        self.session = Mock(spec=AsyncSession)
        self.buckets = {row.key: row for row in buckets}
        self.count = count
        self.busy = busy
        self.locks = sorted(
            {comments._rate_lock(CLIENT_KEY), comments._rate_lock(POST_KEY)}
        )
        self.log = []
        self.session.scalar.side_effect = self.scalar
        self.session.add.side_effect = self.add
        self.now = AsyncMock(side_effect=self.database_now)
        monkeypatch.setattr(comments, "database_now", self.now)

    async def database_now(self, session):
        """Use the fixed database clock after the locks were requested."""
        assert session is self.session
        self.log.append("clock")
        return NOW

    async def scalar(self, statement):
        """Answer only the actual lock key, post count or keyed bucket query."""
        for lock in self.locks:
            if statement.compare(sa.select(sa.func.pg_try_advisory_xact_lock(lock))):
                self.log.append(("lock", lock))
                return not self.busy
        count_query = sa.select(sa.func.count()).select_from(
            sa.select(BlogPostComment.id)
            .where(BlogPostComment.post_path == POST)
            .limit(comments.COMMENT_POST_LIMIT)
            .subquery()
        )
        if statement.compare(count_query):
            self.log.append("count")
            return self.count
        for key in (CLIENT_KEY, POST_KEY):
            expected = (
                sa.select(BlogCommentRate)
                .where(BlogCommentRate.key == key)
                .with_for_update()
            )
            if statement.compare(expected):
                assert statement.get_execution_options()["populate_existing"] is True
                self.log.append(("bucket", key))
                return self.buckets.get(key)
        pytest.fail("unexpected quota statement")

    def add(self, row):
        """Keep a newly inserted quota only under its actual key."""
        assert row.key not in self.buckets
        self.buckets[row.key] = row
        self.log.append(("add", row.key))

    async def admit(self):
        """Reserve once for these synthetic post and client identities."""
        return await comments._admit(self.session, POST, CLIENT)


async def test_admit_busy_lock_refuses_before_clock_or_quota_read(monkeypatch):
    """Lock contention produces the retry notice and performs no writes."""
    q = QuotaRead(monkeypatch, busy=True)
    with pytest.raises(HTTPException) as exc:
        await q.admit()
    assert exc.value.status_code == 429 and exc.value.headers == {"Retry-After": "1"}
    assert q.log == [("lock", q.locks[0])]
    q.now.assert_not_awaited()
    q.session.add.assert_not_called()


async def test_admit_full_post_refuses_before_reading_quota_rows(monkeypatch):
    """A post already at the stored capacity does not spend quota."""
    q = QuotaRead(monkeypatch, count=comments.COMMENT_POST_LIMIT)
    with pytest.raises(HTTPException) as exc:
        await q.admit()
    assert exc.value.status_code == 409
    assert q.log == [("lock", lock) for lock in q.locks] + ["clock", "count"]
    q.session.add.assert_not_called()


@pytest.mark.parametrize("case", ["new", "expired-and-live", "live-and-expired"])
async def test_admit_locks_in_order_then_updates_each_quota_window(monkeypatch, case):
    """Record lock order before reading/writing each individual stored window."""
    client = BlogCommentRate(
        key=CLIENT_KEY,
        accepted=2,
        expires_at=NOW if case == "expired-and-live" else NOW + timedelta(seconds=59),
    )
    post = BlogCommentRate(
        key=POST_KEY,
        accepted=3,
        expires_at=NOW if case == "live-and-expired" else NOW + timedelta(seconds=71),
    )
    q = QuotaRead(monkeypatch, buckets=[] if case == "new" else [client, post])
    assert await q.admit() == NOW
    expected_log = [
        *[("lock", lock) for lock in q.locks],
        "clock",
        "count",
        ("bucket", CLIENT_KEY),
        ("bucket", POST_KEY),
    ]
    if case == "new":
        expected_log += [("add", CLIENT_KEY), ("add", POST_KEY)]
    assert q.log == expected_log
    client_after, post_after = q.buckets[CLIENT_KEY], q.buckets[POST_KEY]
    assert (client_after.accepted, client_after.expires_at) == (
        (1, NOW + timedelta(seconds=comments.CLIENT_WINDOW_SECONDS))
        if case in {"new", "expired-and-live"}
        else (3, NOW + timedelta(seconds=59))
    )
    assert (post_after.accepted, post_after.expires_at) == (
        (1, NOW + timedelta(seconds=comments.POST_WINDOW_SECONDS))
        if case in {"new", "live-and-expired"}
        else (4, NOW + timedelta(seconds=71))
    )


@pytest.mark.parametrize("busy", [True, False])
async def test_prune_rates_requests_expired_batch_only_with_cleanup_lock(
    busy,
):
    """Cleanup takes its try-lock and requests an ordered skip-locked batch."""
    session = Mock(spec=AsyncSession)

    async def scalar(statement):
        """Answer only the cleanup lock query."""
        assert statement.compare(
            sa.select(sa.func.pg_try_advisory_xact_lock(comments._rate_lock("cleanup")))
        )
        return not busy

    session.scalar.side_effect = scalar
    trace = Mock()
    trace.attach_mock(session.scalar, "scalar")
    trace.attach_mock(session.execute, "execute")
    await comments._prune_rates(session, NOW)
    if busy:
        session.execute.assert_not_awaited()
        assert [item[0] for item in trace.mock_calls] == ["scalar"]
    else:
        expected = sa.delete(BlogCommentRate).where(
            BlogCommentRate.key.in_(
                sa.select(BlogCommentRate.key)
                .where(BlogCommentRate.expires_at <= NOW)
                .order_by(BlogCommentRate.expires_at, BlogCommentRate.key)
                .limit(comments.RATE_CLEANUP_LIMIT)
                .with_for_update(skip_locked=True)
            )
        )
        session.execute.assert_awaited_once()
        assert session.execute.await_args.args[0].compare(expected)
        assert [item[0] for item in trace.mock_calls] == ["scalar", "execute"]


@pytest.mark.parametrize("found", [False, True])
async def test_delete_comment_deletes_exact_row_without_refunding_quota(found):
    """A moderator delete selects one comment ID, not its persisted rate buckets."""
    session = Mock(spec=AsyncSession)
    row = comment_row(1)
    stored = {(BlogPostComment, row.id): row} if found else {}

    async def get(model, key):
        """Return the row for that table and requested identity."""
        return stored.get((model, key))

    session.get.side_effect = get
    trace = Mock()
    for name in ("get", "delete", "flush"):
        trace.attach_mock(getattr(session, name), name)
    if found:
        await comments.delete_comment(session, row.id)
        assert trace.mock_calls == [
            call.get(BlogPostComment, row.id),
            call.delete(row),
            call.flush(),
        ]
    else:
        with pytest.raises(HTTPException) as exc:
            await comments.delete_comment(session, row.id)
        assert exc.value.status_code == 404
        assert trace.mock_calls == [call.get(BlogPostComment, row.id)]
    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()
