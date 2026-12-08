"""Mocked review reads, version files, author actions, and lock decisions (C2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import jwt
import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Scalars
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    BlogDraftFile,
    BlogDraftVersion,
    BlogReviewComment,
    BlogReviewer,
    BlogReviewRound,
    BlogReviewRoundMember,
)
from ge_api.services import blog_reviews as reviews
from ge_api.settings import ApiSettings

POST = "/blog/drafts/test-guide/"
OTHER_POST = "/blog/drafts/other-guide/"
NOW = datetime(2026, 12, 8, 9, tzinfo=UTC)
OLD = NOW - timedelta(days=1)
AUTHOR = "test-author"
COMMIT = "a" * 40
SHA = "b" * 64
KEY = "synthetic-test-only-key-" + "k" * 32


@pytest.fixture
def settings():
    """A synthetic key in constructed settings, without reading machine config."""
    return ApiSettings.model_construct(blog_draft_signing_secret=SecretStr(KEY))


def reviewer(**fields):
    """One active reviewer, with the stored identity and post columns."""
    return BlogReviewer(
        **(
            dict(
                id=uuid4(),
                post_path=POST,
                email="reader@example.invalid",
                name="Reader",
                created_by=AUTHOR,
                created_at=OLD,
            )
            | fields
        )
    )


def round_row(**fields):
    """A stored review round pinned to a synthetic draft build."""
    return BlogReviewRound(
        **(
            dict(
                id=uuid4(),
                post_path=POST,
                post_title="Test guide",
                number=2,
                source_sha256=SHA,
                build_commit=COMMIT,
                created_by=AUTHOR,
                created_at=OLD,
            )
            | fields
        )
    )


def version(**fields):
    """A stored version of the draft page and its commit."""
    return BlogDraftVersion(
        **(
            dict(
                id=uuid4(),
                post_path=POST,
                number=3,
                build_commit=COMMIT,
                page_html="<p>Example draft</p>",
                created_by=AUTHOR,
                created_at=OLD,
            )
            | fields
        )
    )


def comment(person, round_, **fields):
    """One reviewer's stored comment on a pinned block."""
    return BlogReviewComment(
        **(
            dict(
                id=uuid4(),
                round_id=round_.id,
                reviewer_id=person.id,
                block_id="first",
                block_kind="paragraph",
                block_order=1,
                block_text="Example",
                source_sha256=SHA,
                body="Clarify this",
                created_at=OLD,
            )
            | fields
        )
    )


def get_session(*rows):
    """Mock identity reads by the requested ORM type and key, never call order."""
    session = Mock(spec=AsyncSession)
    stored = {
        (
            type(row),
            (row.round_id, row.reviewer_id)
            if isinstance(row, BlogReviewRoundMember)
            else row.name
            if isinstance(row, BlogDraftFile)
            else row.id,
        ): row
        for row in rows
    }

    async def get(model, key):
        """The actual row of the selected type and identity."""
        return stored.get((model, key))

    session.get.side_effect = get
    return session


def expect_select(session, expected, result, *, method="scalar"):
    """Accept the expected statement (including bind values), not arbitrary reads."""

    async def selected(statement):
        """Check the query before serving its modeled result."""
        assert statement.compare(expected)
        return result

    getattr(session, method).side_effect = selected


def test_link_mint_passes_the_stored_reviewer_identity(monkeypatch):
    """Delegate the current reviewer's own identity and post to the signing boundary."""
    person = reviewer()
    mint = Mock(return_value="synthetic-link")
    monkeypatch.setattr(reviews.signed_tokens, "mint_without_expiry", mint)
    assert reviews.link_token(person, KEY) == "synthetic-link"
    mint.assert_called_once_with(
        str(person.id), reviews.REVIEW_AUDIENCE, KEY, {"post": POST}
    )


@pytest.mark.parametrize(
    "audience", [reviews.DRAFT_AUDIENCE, reviews.REVIEW_AUDIENCE, None]
)
def test_draft_audience_classification_is_not_credential_validation(
    monkeypatch, audience
):
    """Classify the mocked decoded claim; malformed input does not classify."""
    decode = Mock(return_value={"aud": audience})
    if audience is None:
        decode.side_effect = jwt.DecodeError("synthetic invalid input")
    monkeypatch.setattr(reviews.jwt, "decode", decode)
    assert reviews.presents_draft_token("synthetic-token") is (
        audience == reviews.DRAFT_AUDIENCE
    )
    decode.assert_called_once_with(
        "synthetic-token", options={"verify_signature": False}
    )


@pytest.mark.parametrize("subject", ["test-user", "", 42])
def test_draft_subject_requires_nonempty_string_from_verified_claims(
    monkeypatch, settings, subject
):
    """A classified verified result must still name a real nonempty subject string."""
    verified = Mock(return_value={"sub": subject})
    monkeypatch.setattr(reviews, "_verified", verified)
    if subject == "test-user":
        assert reviews.draft_subject("synthetic-token", settings) == "test-user"
    else:
        with pytest.raises(HTTPException) as exc:
            reviews.draft_subject("synthetic-token", settings)
        assert exc.value.status_code == 401
    verified.assert_called_once_with(
        "synthetic-token", KEY, reviews.DRAFT_AUDIENCE, ["sub", "exp", "iat", "jti"]
    )


async def test_review_link_rejects_malformed_verified_identity_before_lookup(
    monkeypatch, settings
):
    """A verified claim without a usable reviewer row identity cannot read a row."""
    verified = Mock(return_value={"sub": "not-an-id", "post": POST})
    monkeypatch.setattr(reviews, "_verified", verified)
    session = get_session()
    with pytest.raises(HTTPException) as exc:
        await reviews.reviewer_for(session, "synthetic-token", settings)
    assert exc.value.status_code == 401
    session.get.assert_not_awaited()


def test_valid_file_names_and_trimmed_review_fields():
    """Preserve build file order and normalize optional notes and comment text."""
    assert reviews.FileNamesIn(names=["a.123.css", "b.456.js"]).names == [
        "a.123.css",
        "b.456.js",
    ]
    assert reviews.ResolveIn(resolution="  revised  ").resolution == "revised"
    assert reviews.ResolveIn(resolution="  ").resolution is None
    body = reviews.CommentIn(
        block_id="first",
        block_kind="paragraph",
        block_order=1,
        block_text="Example",
        source_sha256=SHA,
        body="  Clarify this  ",
    )
    assert body.body == "Clarify this"


@pytest.mark.parametrize("present", [False, True])
async def test_open_round_selects_only_unclosed_round_of_post_with_row_lock(present):
    """Pin both the SELECT FOR UPDATE and the exact open-round predicate."""
    other = round_row(post_path=OTHER_POST)
    closed = round_row(closed_at=NOW)
    current = round_row(number=3)
    rows = [other, closed] + ([current] if present else [])
    session = get_session()
    expected = (
        sa.select(BlogReviewRound)
        .where(BlogReviewRound.post_path == POST, BlogReviewRound.closed_at.is_(None))
        .with_for_update()
    )
    expect_select(
        session,
        expected,
        next(
            (row for row in rows if row.post_path == POST and row.closed_at is None),
            None,
        ),
    )
    actual = await reviews._open_round(session, POST)
    assert actual is (current if present else None)
    session.scalar.assert_awaited_once()


async def test_post_review_assembles_only_matching_post_and_ordered_comments(
    monkeypatch, settings
):
    """Use the author's selected post for each of its read models."""
    person, round_ = reviewer(), round_row()
    first = comment(person, round_, block_order=1)
    second = comment(person, round_, block_order=2)
    session = get_session()
    where = BlogReviewComment.round_id.in_(
        sa.select(BlogReviewRound.id).where(BlogReviewRound.post_path == POST)
    )
    expect_select(
        session,
        sa.select(BlogReviewComment)
        .where(where)
        .order_by(BlogReviewComment.block_order, BlogReviewComment.created_at),
        Scalars([first, second]),
        method="scalars",
    )
    round_view = reviews.RoundOut(
        id=round_.id,
        number=2,
        post_title="Test guide",
        source_sha256=SHA,
        build_commit=COMMIT,
        created_by=AUTHOR,
        created_at=OLD,
        closed_at=None,
        reviewer_ids=[person.id],
        comment_count=2,
    )
    reviewer_view = reviews.ReviewerOut(
        id=person.id,
        email=person.email,
        name=person.name,
        created_at=OLD,
        revoked_at=None,
        rounds=[2],
        comment_count=2,
        token="synthetic-link",
        version=None,
    )
    rounds = AsyncMock(return_value=[round_view])
    people = AsyncMock(return_value=[reviewer_view])
    monkeypatch.setattr(reviews, "_rounds", rounds)
    monkeypatch.setattr(reviews, "_reviewers", people)
    result = await reviews.post_review(session, POST, settings)
    assert result.post_path == POST
    assert [item.id for item in result.comments] == [first.id, second.id]
    assert [item.body for item in result.comments] == ["Clarify this", "Clarify this"]
    assert result.rounds == [round_view]
    assert result.reviewers == [reviewer_view]
    assert rounds.await_args.args[0] is session
    assert rounds.await_args.args[1].compare(BlogReviewRound.post_path == POST)
    assert people.await_args.args[0] is session
    assert people.await_args.args[1].compare(BlogReviewer.post_path == POST)
    assert people.await_args.args[2] == KEY


async def test_reviewed_posts_reads_recent_aggregate_with_empty_comment_count():
    """The grouped index returns the newest round's title and count of comments."""
    session = get_session()

    latest = (
        sa.select(
            BlogReviewRound.post_path,
            sa.func.count(BlogReviewRound.id).label("rounds"),
            sa.func.max(BlogReviewRound.number).label("last"),
            sa.func.max(BlogReviewRound.created_at).label("last_round_at"),
        )
        .group_by(BlogReviewRound.post_path)
        .subquery()
    )
    counted = (
        sa.select(
            BlogReviewRound.post_path, sa.func.count(BlogReviewComment.id).label("n")
        )
        .join(BlogReviewComment, BlogReviewComment.round_id == BlogReviewRound.id)
        .group_by(BlogReviewRound.post_path)
        .subquery()
    )
    expected = (
        sa.select(
            latest.c.post_path,
            BlogReviewRound.post_title,
            latest.c.rounds,
            sa.func.coalesce(counted.c.n, 0),
            latest.c.last_round_at,
        )
        .join(
            BlogReviewRound,
            (BlogReviewRound.post_path == latest.c.post_path)
            & (BlogReviewRound.number == latest.c.last),
        )
        .outerjoin(counted, counted.c.post_path == latest.c.post_path)
        .order_by(latest.c.last_round_at.desc())
    )
    expect_select(
        session,
        expected,
        Result([(POST, "Latest guide", 3, 0, NOW), (OTHER_POST, "Other", 1, 4, OLD)]),
        method="execute",
    )
    result = await reviews.reviewed_posts(session)
    assert [
        (r.post_path, r.post_title, r.rounds, r.comments, r.last_round_at)
        for r in result
    ] == [
        (POST, "Latest guide", 3, 0, NOW),
        (OTHER_POST, "Other", 1, 4, OLD),
    ]


@pytest.mark.parametrize("case", ["unset", "missing", "foreign", "matching"])
async def test_version_lookup_requires_version_of_selected_post(case):
    """Resolve only the requested build of this post, or reject its identity."""
    row = version(post_path=OTHER_POST if case == "foreign" else POST)
    session = get_session(row)
    key = None if case == "unset" else uuid4() if case == "missing" else row.id
    if case in {"missing", "foreign"}:
        with pytest.raises(HTTPException) as exc:
            await reviews._version_of(session, POST, key)
        assert exc.value.status_code == 400
    else:
        assert await reviews._version_of(session, POST, key) is (
            row if case == "matching" else None
        )
    if key is None:
        session.get.assert_not_awaited()
    else:
        session.get.assert_awaited_once_with(BlogDraftVersion, key)


@pytest.mark.parametrize("found", [False, True])
async def test_find_version_by_post_and_build_commit(found):
    """The build-specific read is scoped to both the post and git commit."""
    row = version()
    session = get_session(row)
    expect_select(
        session,
        sa.select(BlogDraftVersion).where(
            BlogDraftVersion.post_path == POST, BlogDraftVersion.build_commit == COMMIT
        ),
        row if found else None,
    )
    if found:
        out = await reviews.find_version(session, POST, COMMIT)
        assert (out.id, out.number, out.build_commit, out.created_at) == (
            row.id,
            3,
            COMMIT,
            OLD,
        )
    else:
        with pytest.raises(HTTPException) as exc:
            await reviews.find_version(session, POST, COMMIT)
        assert exc.value.status_code == 404
    session.scalar.assert_awaited_once()


async def test_missing_files_preserves_requested_order_and_omits_existing_names():
    """Only matching stored file names are removed from the original order."""
    session = get_session()
    names = ["c.1.js", "a.2.css", "b.3.js", "d.4.css"]
    expect_select(
        session,
        sa.select(BlogDraftFile.name).where(BlogDraftFile.name.in_(names)),
        Scalars(["a.2.css", "d.4.css"]),
        method="scalars",
    )
    out = await reviews.missing_files(session, reviews.FileNamesIn(names=names))
    assert out.missing == ["c.1.js", "b.3.js"]


async def test_store_file_inserts_content_by_name_without_overwriting():
    """The write keeps an already-stored hashed file and sends the new bytes once."""
    from sqlalchemy.dialects.postgresql import insert

    session = get_session()
    name, body = "sample.abc.js", b"const sample = 1;"
    expected = (
        insert(BlogDraftFile)
        .values(name=name, content_type="text/javascript", body=body)
        .on_conflict_do_nothing(index_elements=["name"])
    )
    # The PostgreSQL insert exposes its conflict target and bound values.
    await reviews.store_file(session, name, "text/javascript", body)
    statement = session.execute.await_args.args[0]
    assert statement.table.name == BlogDraftFile.__tablename__
    assert type(statement._post_values_clause) is type(expected._post_values_clause)
    assert statement._post_values_clause.inferred_target_elements == ["name"]
    assert statement.compile().params == expected.compile().params
    session.execute.assert_awaited_once()


async def test_store_file_refuses_invalid_build_name_before_write():
    """A name that does not match a build asset is refused without inserting."""
    session = get_session()
    with pytest.raises(HTTPException) as exc:
        await reviews.store_file(session, "bad name.js", "text/javascript", b"example")
    assert (exc.value.status_code, exc.value.detail) == (
        400,
        "name must be one /_astro/ file name",
    )
    session.execute.assert_not_awaited()


def pin_query(person):
    """The latest joined round's pin, not the newest build of the post globally."""
    return (
        sa.select(BlogReviewRoundMember.version_id)
        .join(BlogReviewRound, BlogReviewRound.id == BlogReviewRoundMember.round_id)
        .where(BlogReviewRoundMember.reviewer_id == person.id)
        .order_by(BlogReviewRound.number.desc())
        .limit(1)
    )


@pytest.mark.parametrize("case", ["live", "missing", "pinned"])
async def test_reviewer_page_reads_only_the_pinned_version(case):
    """The review page follows its membership's build, or reports live draft."""
    person = reviewer()
    row = version()
    session = get_session(row)
    key = None if case == "live" else uuid4() if case == "missing" else row.id
    expect_select(session, pin_query(person), key)
    if case == "pinned":
        assert await reviews.reviewer_page(session, person) == "<p>Example draft</p>"
    else:
        with pytest.raises(HTTPException) as exc:
            await reviews.reviewer_page(session, person)
        assert (exc.value.status_code, exc.value.detail) == (
            404,
            "this link reads the live draft",
        )
    if key is None:
        session.get.assert_not_awaited()
    else:
        session.get.assert_awaited_once_with(BlogDraftVersion, key)


@pytest.mark.parametrize("found", [False, True])
async def test_draft_file_gets_exact_name_or_refuses(found):
    """The file read returns stored body/type only for the requested name."""
    row = BlogDraftFile(
        name="example.abc.js",
        content_type="text/javascript",
        body=b"hello",
        created_at=OLD,
    )
    session = get_session(row)
    key = row.name if found else "other.def.js"
    if found:
        assert await reviews.draft_file(session, key) is row
    else:
        with pytest.raises(HTTPException) as exc:
            await reviews.draft_file(session, key)
        assert exc.value.status_code == 404
    session.get.assert_awaited_once_with(BlogDraftFile, key)


@pytest.fixture
def author_view(monkeypatch, settings):
    """Record a post summary after author-side writes without rebuilding C1 reads."""
    view = reviews.PostReviewOut(post_path=POST, rounds=[], reviewers=[], comments=[])
    summary = AsyncMock(return_value=view)
    monkeypatch.setattr(reviews, "post_review", summary)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(reviews, "datetime", clock)
    return settings, view, summary


@pytest.mark.parametrize("operation", ["revoke", "already-revoked", "delete"])
async def test_reviewer_author_action_flushes_before_returning_matching_post(
    author_view, operation
):
    """Revoke preserves the first timestamp; delete removes only the chosen row."""
    settings, view, summary = author_view
    person = reviewer(revoked_at=OLD if operation == "already-revoked" else None)
    session = get_session(person)
    trace = Mock()
    for name in ("get", "flush", "delete"):
        trace.attach_mock(getattr(session, name), name)
    trace.attach_mock(summary, "summary")
    action = reviews.delete_reviewer if operation == "delete" else reviews.revoke
    assert await action(session, person.id, settings) is view
    expected = [call.get(BlogReviewer, person.id)]
    if operation == "delete":
        expected.append(call.delete(person))
    else:
        assert person.revoked_at == (OLD if operation == "already-revoked" else NOW)
    assert trace.mock_calls == expected + [
        call.flush(),
        call.summary(session, POST, settings),
    ]


@pytest.mark.parametrize("operation", ["revoke", "delete"])
async def test_unknown_reviewer_action_refuses_without_writes(author_view, operation):
    """An absent reviewer is 404, not a flush or author-summary read."""
    settings, _, summary = author_view
    session = get_session()
    key = uuid4()
    action = reviews.delete_reviewer if operation == "delete" else reviews.revoke
    with pytest.raises(HTTPException) as exc:
        await action(session, key, settings)
    assert exc.value.status_code == 404
    session.get.assert_awaited_once_with(BlogReviewer, key)
    session.flush.assert_not_awaited()
    session.delete.assert_not_awaited()
    summary.assert_not_awaited()


@pytest.mark.parametrize("found", [False, True])
async def test_reopen_comment_clears_resolution_and_returns_own_post(
    author_view, found
):
    """Clear the stored resolution before finding its author's post; absent is 404."""
    settings, view, summary = author_view
    round_ = round_row()
    row = comment(
        reviewer(), round_, resolved_at=OLD, resolved_by=AUTHOR, resolution="Done"
    )
    session = get_session(round_, row) if found else get_session(round_)
    trace = Mock()
    trace.attach_mock(session.get, "get")
    trace.attach_mock(session.flush, "flush")
    trace.attach_mock(summary, "summary")
    if found:
        assert await reviews.reopen_comment(session, row.id, settings) is view
        assert (row.resolved_at, row.resolved_by, row.resolution) == (None, None, None)
        assert trace.mock_calls == [
            call.get(BlogReviewComment, row.id),
            call.flush(),
            call.get(BlogReviewRound, round_.id),
            call.summary(session, POST, settings),
        ]
    else:
        with pytest.raises(HTTPException) as exc:
            await reviews.reopen_comment(session, row.id, settings)
        assert exc.value.status_code == 404
        assert trace.mock_calls == [call.get(BlogReviewComment, row.id)]


@pytest.mark.parametrize("case", ["no-open", "not-member", "member"])
async def test_reviewer_session_uses_open_round_membership_and_latest_pin(case):
    """The active membership governs commenting while the latest pin governs reading."""
    person, round_, row = reviewer(), round_row(), version()
    member = BlogReviewRoundMember(
        round_id=round_.id,
        reviewer_id=person.id,
        added_by=AUTHOR,
        added_at=OLD,
        version_id=row.id,
    )
    session = get_session(row, member) if case == "member" else get_session(row)
    open_query = sa.select(BlogReviewRound).where(
        BlogReviewRound.post_path == POST, BlogReviewRound.closed_at.is_(None)
    )

    async def select(statement):
        """Resolve the actual open-round or latest-pin request independently."""
        if statement.compare(open_query):
            return None if case == "no-open" else round_
        assert statement.compare(pin_query(person))
        return None if case == "no-open" else row.id

    session.scalar.side_effect = select
    out = await reviews.reviewer_session(session, person)
    assert (out.reviewer_id, out.email, out.name, out.post_path) == (
        person.id,
        person.email,
        person.name,
        POST,
    )
    assert (out.open_round, out.can_comment, out.version) == (
        (None, False, None) if case == "no-open" else (2, case == "member", 3)
    )
    assert session.get.await_args_list == (
        []
        if case == "no-open"
        else [
            call(BlogReviewRoundMember, (round_.id, person.id)),
            call(BlogDraftVersion, row.id),
        ]
    )
