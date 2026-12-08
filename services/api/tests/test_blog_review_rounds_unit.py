"""Blog review round and version behavior with input-aware session doubles."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from fastapi import HTTPException
from human_review_session_support import REVIEWER

from ge_api.db.tables import BlogReviewRound
from ge_api.services import blog_reviews as reviews


async def test_adding_member_refuses_closed_round_with_locked_lookup(monkeypatch):
    """A closed round cannot acquire a member, and its lookup asks for a lock."""
    round_id = uuid4()
    closed = SimpleNamespace(closed_at=object())

    async def get(model, key, **kwargs):
        """Return this round only for a locked lookup by its id."""
        assert (model, key, kwargs) == (
            BlogReviewRound,
            round_id,
            {"with_for_update": True},
        )
        return closed

    session = SimpleNamespace(
        get=AsyncMock(side_effect=get), add=Mock(), flush=AsyncMock()
    )
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))
    with pytest.raises(HTTPException) as refused:
        await reviews.add_member(
            session,
            REVIEWER,
            round_id,
            reviews.MemberIn(email="reader@example.com"),
            object(),
        )
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "this round has closed; start a new one",
    )
    session.get.assert_awaited_once_with(
        BlogReviewRound, round_id, with_for_update=True
    )
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


def _where(statement, column, operator, value):
    """Find an exact column, operator and value in a SQL expression tree."""
    from sqlalchemy.sql import visitors

    return any(
        getattr(getattr(node, "left", None), "name", None) == column
        and getattr(node, "operator", None) is operator
        and getattr(getattr(node, "right", None), "value", None) == value
        for node in visitors.iterate(statement)
    )


class _Factory:
    """Keep a model selectable while building lightweight test values."""

    def __init__(self, model, build):
        """Keep the mapped model's columns and the replacement constructor."""
        self.model = model
        self.build = Mock(side_effect=build)

    def __clause_element__(self):
        """Expose the real model's table when SQLAlchemy builds a select."""
        return self.model.__table__

    def __getattr__(self, name):
        """Expose real mapped columns to the statement builder."""
        return getattr(self.model, name)

    def __call__(self, **fields):
        """Construct a lightweight value instead of a mapped database row."""
        return self.build(**fields)


async def test_upsert_reviewer_creates_or_reactivates_by_address(monkeypatch):
    """A reviewer is unique to a post and email; a revoked one can return."""
    import operator

    path = "/blog/drafts/example/"
    person = reviews.ReviewerIn(email="reader@example.com", name="Reader")
    existing = SimpleNamespace(
        email=person.email, post_path=path, name="Old", revoked_at=object()
    )
    selected = SimpleNamespace(row=None)

    async def scalar(statement):
        """Find only the matching post and address."""
        assert _where(statement, "post_path", operator.eq, path)
        assert _where(statement, "email", operator.eq, person.email)
        return selected.row

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar), add=Mock(), flush=AsyncMock()
    )
    real = reviews.BlogReviewer
    factory = _Factory(real, lambda **fields: SimpleNamespace(**fields))
    monkeypatch.setattr(reviews, "BlogReviewer", factory)
    created = await reviews._upsert_reviewer(session, REVIEWER, path, person)
    assert (created.post_path, created.email, created.name, created.created_by) == (
        path,
        person.email,
        "Reader",
        REVIEWER.user_id,
    )
    session.add.assert_called_once_with(created)
    session.flush.assert_awaited_once()
    selected.row = existing
    session.add.reset_mock()
    session.flush.reset_mock()
    assert await reviews._upsert_reviewer(session, REVIEWER, path, person) is existing
    assert existing.name == "Reader" and existing.revoked_at is None
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


async def test_reviewer_insert_race_reports_conflict(monkeypatch):
    """A concurrent insert returns the specific retryable conflict."""
    import operator

    from sqlalchemy.exc import IntegrityError

    path = "/blog/drafts/example/"
    person = reviews.ReviewerIn(email="reader@example.com")

    async def scalar(statement):
        """Report no match only for the intended post and email."""
        assert _where(statement, "post_path", operator.eq, path)
        assert _where(statement, "email", operator.eq, person.email)
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        add=Mock(),
        flush=AsyncMock(side_effect=IntegrityError("insert", {}, Exception())),
    )
    real = reviews.BlogReviewer
    factory = _Factory(real, lambda **fields: SimpleNamespace(**fields))
    monkeypatch.setattr(reviews, "BlogReviewer", factory)
    with pytest.raises(HTTPException) as refused:
        await reviews._upsert_reviewer(session, REVIEWER, path, person)
    assert (
        refused.value.status_code == 409 and "another request" in refused.value.detail
    )


async def test_store_version_reuses_build_and_numbers_new_version(monkeypatch):
    """Existing builds keep their version; a new build takes the next number."""
    import operator
    from datetime import UTC, datetime

    path, commit = "/blog/drafts/example/", "abcdef123"
    existing = SimpleNamespace(
        id=uuid4(),
        number=2,
        build_commit=commit,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    selected = SimpleNamespace(row=existing)
    real = reviews.BlogDraftVersion
    factory = _Factory(
        real,
        lambda **fields: SimpleNamespace(
            id=uuid4(), created_at=existing.created_at, **fields
        ),
    )
    monkeypatch.setattr(reviews, "BlogDraftVersion", factory)

    async def scalar(statement):
        """Read only this post's matching build or its latest version number."""
        assert _where(statement, "post_path", operator.eq, path)
        if _where(statement, "build_commit", operator.eq, commit):
            return selected.row
        assert "max(" in str(statement).lower()
        return 2

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar), add=Mock(), flush=AsyncMock()
    )
    reused = await reviews.store_version(session, REVIEWER, path, commit, "old html")
    assert (reused.id, reused.number, reused.build_commit) == (existing.id, 2, commit)
    session.add.assert_not_called()
    selected.row = None
    created = await reviews.store_version(session, REVIEWER, path, commit, "new html")
    assert (created.number, created.build_commit) == (3, commit)
    assert factory.build.call_args.kwargs == {
        "post_path": path,
        "number": 3,
        "build_commit": commit,
        "page_html": "new html",
        "created_by": REVIEWER.user_id,
    }
    session.flush.assert_awaited_once()


async def test_store_version_rejects_invalid_commit_and_insert_race(monkeypatch):
    """Bad hashes write nothing and concurrent version creation reports 409."""
    import operator

    from sqlalchemy.exc import IntegrityError

    path, commit = "/blog/drafts/example/", "abcdef123"
    session = SimpleNamespace(scalar=AsyncMock(), add=Mock(), flush=AsyncMock())
    with pytest.raises(HTTPException) as bad:
        await reviews.store_version(session, REVIEWER, path, "nope", "html")
    assert bad.value.status_code == 400
    session.scalar.assert_not_awaited()
    real = reviews.BlogDraftVersion
    factory = _Factory(real, lambda **fields: SimpleNamespace(**fields))
    monkeypatch.setattr(reviews, "BlogDraftVersion", factory)

    async def scalar(statement):
        """Return no existing build and no latest version for this post."""
        assert _where(statement, "post_path", operator.eq, path)
        assert (
            _where(statement, "build_commit", operator.eq, commit)
            or "max(" in str(statement).lower()
        )
        return None

    session.scalar.side_effect = scalar
    session.flush.side_effect = IntegrityError("insert", {}, Exception())
    with pytest.raises(HTTPException) as race:
        await reviews.store_version(session, REVIEWER, path, commit, "html")
    assert race.value.status_code == 409 and "shared twice" in race.value.detail


async def test_add_member_pins_new_reviewer_and_keeps_existing_pin(monkeypatch):
    """Only a new member gets the requested pin, under the round lock."""
    round_id, reviewer_id, version_id = uuid4(), uuid4(), uuid4()
    path = "/blog/drafts/example/"
    round_row = SimpleNamespace(id=round_id, post_path=path, closed_at=None)
    reviewer = SimpleNamespace(id=reviewer_id, post_path=path)
    person = reviews.MemberIn(email="reader@example.com", version_id=version_id)
    present = SimpleNamespace(value=None)
    member_model = reviews.BlogReviewRoundMember
    member_factory = _Factory(member_model, lambda **fields: SimpleNamespace(**fields))
    monkeypatch.setattr(reviews, "BlogReviewRoundMember", member_factory)

    async def get(model, key, **kwargs):
        """Fetch only the locked round or its exact reviewer membership."""
        if model is reviews.BlogReviewRound:
            assert (key, kwargs) == (round_id, {"with_for_update": True})
            return round_row
        assert (
            model is member_factory and key == (round_id, reviewer_id) and kwargs == {}
        )
        return present.value

    session = SimpleNamespace(
        get=AsyncMock(side_effect=get), add=Mock(), flush=AsyncMock()
    )
    settings = object()
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))
    version = AsyncMock()
    upsert = AsyncMock(return_value=reviewer)
    read = AsyncMock(return_value="view")
    monkeypatch.setattr(reviews, "_version_of", version)
    monkeypatch.setattr(reviews, "_upsert_reviewer", upsert)
    monkeypatch.setattr(reviews, "post_review", read)
    assert (
        await reviews.add_member(session, REVIEWER, round_id, person, settings)
        == "view"
    )
    assert member_factory.build.call_args.kwargs == {
        "round_id": round_id,
        "reviewer_id": reviewer_id,
        "added_by": REVIEWER.user_id,
        "version_id": version_id,
    }
    version.assert_awaited_once_with(session, path, version_id)
    upsert.assert_awaited_once_with(session, REVIEWER, path, person)
    read.assert_awaited_once_with(session, path, settings)
    assert session.add.call_count == 1 and session.flush.await_count == 1
    present.value = object()
    session.add.reset_mock()
    member_factory.build.reset_mock()
    assert (
        await reviews.add_member(session, REVIEWER, round_id, person, settings)
        == "view"
    )
    session.add.assert_not_called()
    member_factory.build.assert_not_called()


async def test_add_member_rejects_unknown_round(monkeypatch):
    """A missing locked round returns 404 before any member or version work."""
    round_id = uuid4()

    async def get(model, key, **kwargs):
        """No round exists at the exact locked key."""
        assert (model, key, kwargs) == (
            reviews.BlogReviewRound,
            round_id,
            {"with_for_update": True},
        )
        return None

    session = SimpleNamespace(
        get=AsyncMock(side_effect=get), add=Mock(), flush=AsyncMock()
    )
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))
    with pytest.raises(HTTPException) as refused:
        await reviews.add_member(
            session,
            REVIEWER,
            round_id,
            reviews.MemberIn(email="reader@example.com"),
            object(),
        )
    assert refused.value.status_code == 404
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


async def test_start_round_closes_previous_pins_members_and_blocks(monkeypatch):
    """Close the locked round, then create one pinned copy per distinct reviewer."""
    import operator

    from sqlalchemy.sql import operators

    path, reviewer_id, version_id = "/blog/drafts/example/", uuid4(), uuid4()
    body = reviews.RoundIn(
        post_path=path,
        post_title="Title",
        source_sha256="a" * 64,
        build_commit="abcdef123",
        blocks=[reviews.BlockIn(id="one", kind="p", text="Text")],
        reviewer_ids=[reviewer_id],
        add=[reviews.ReviewerIn(email="reader@example.com")],
        version_id=version_id,
    )
    previous = SimpleNamespace(closed_at=None)
    chosen = SimpleNamespace(id=reviewer_id, post_path=path, revoked_at=None)
    new_id = uuid4()
    round_factory = _Factory(
        reviews.BlogReviewRound, lambda **fields: SimpleNamespace(id=new_id, **fields)
    )
    block_factory = _Factory(
        reviews.BlogReviewRoundBlock, lambda **fields: SimpleNamespace(**fields)
    )
    member_factory = _Factory(
        reviews.BlogReviewRoundMember, lambda **fields: SimpleNamespace(**fields)
    )
    monkeypatch.setattr(reviews, "BlogReviewRound", round_factory)
    monkeypatch.setattr(reviews, "BlogReviewRoundBlock", block_factory)
    monkeypatch.setattr(reviews, "BlogReviewRoundMember", member_factory)
    settings = object()
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))

    async def locked(received_session, received_path):
        """Return the previous round only for the requested draft."""
        assert (received_session, received_path) == (session, path)
        return previous

    open_round = AsyncMock(side_effect=locked)
    version = AsyncMock()
    upsert = AsyncMock(return_value=chosen)
    read = AsyncMock(return_value="view")
    monkeypatch.setattr(reviews, "_open_round", open_round)
    monkeypatch.setattr(reviews, "_version_of", version)
    monkeypatch.setattr(reviews, "_upsert_reviewer", upsert)
    monkeypatch.setattr(reviews, "post_review", read)

    async def scalar(statement):
        """Find the highest round number only for the requested draft."""
        assert (
            _where(statement, "post_path", operator.eq, path)
            and "max(" in str(statement).lower()
        )
        return 3

    async def scalars(statement):
        """Return only requested reviewers, based on the IN predicate."""
        assert _where(statement, "id", operators.in_op, [reviewer_id])
        return SimpleNamespace(all=lambda: [chosen])

    batches = []
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        scalars=AsyncMock(side_effect=scalars),
        add=Mock(),
        add_all=Mock(side_effect=lambda rows: batches.append(list(rows))),
        flush=AsyncMock(),
    )
    tracker = Mock()
    tracker.attach_mock(open_round, "open_round")
    tracker.attach_mock(session.scalar, "scalar")
    tracker.attach_mock(session.flush, "flush")
    tracker.attach_mock(session.scalars, "scalars")
    tracker.attach_mock(version, "version")
    assert await reviews.start_round(session, REVIEWER, body, settings) == "view"
    assert previous.closed_at is not None
    assert (
        tracker.mock_calls.index(call.open_round(session, path))
        < tracker.mock_calls.index(call.scalar(session.scalar.await_args.args[0]))
        < tracker.mock_calls.index(call.flush())
        < tracker.mock_calls.index(call.scalars(session.scalars.await_args.args[0]))
    )
    version.assert_awaited_once_with(session, path, version_id)
    upsert.assert_awaited_once_with(session, REVIEWER, path, body.add[0])
    assert round_factory.build.call_args.kwargs == {
        "post_path": path,
        "post_title": "Title",
        "number": 4,
        "source_sha256": "a" * 64,
        "build_commit": "abcdef123",
        "created_by": REVIEWER.user_id,
    }
    assert [vars(row) for row in batches[0]] == [
        {
            "round_id": new_id,
            "position": 0,
            "block_id": "one",
            "block_kind": "p",
            "text": "Text",
        }
    ]
    assert [vars(row) for row in batches[1]] == [
        {
            "round_id": new_id,
            "reviewer_id": reviewer_id,
            "added_by": REVIEWER.user_id,
            "version_id": version_id,
        }
    ]
    assert session.flush.await_count == 3
    read.assert_awaited_once_with(session, path, settings)


async def test_start_round_rejects_invalid_or_empty_members(monkeypatch):
    """A round needs reviewers who are active and belong to the same draft."""
    import operator

    from sqlalchemy.sql import operators

    path, reviewer_id = "/blog/drafts/example/", uuid4()
    selected = SimpleNamespace(rows=[])
    body = reviews.RoundIn(
        post_path=path,
        post_title="Title",
        source_sha256="a" * 64,
        build_commit="abcdef123",
        blocks=[reviews.BlockIn(id="p", kind="p", text="Text")],
        reviewer_ids=[reviewer_id],
    )

    async def scalar(statement):
        """Read the last number only for the requested draft."""
        assert (
            _where(statement, "post_path", operator.eq, path)
            and "max(" in str(statement).lower()
        )
        return None

    async def scalars(statement):
        """Return only the requested reviewer IDs."""
        assert _where(statement, "id", operators.in_op, body.reviewer_ids)
        return SimpleNamespace(all=lambda: list(selected.rows))

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        scalars=AsyncMock(side_effect=scalars),
        add=Mock(),
        flush=AsyncMock(),
    )
    lock = AsyncMock(return_value=None)
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))
    monkeypatch.setattr(reviews, "_open_round", lock)
    for rows in (
        [],
        [
            SimpleNamespace(
                id=reviewer_id, post_path="/blog/drafts/other/", revoked_at=None
            )
        ],
        [SimpleNamespace(id=reviewer_id, post_path=path, revoked_at=object())],
    ):
        selected.rows = rows
        with pytest.raises(HTTPException) as refused:
            await reviews.start_round(session, REVIEWER, body, object())
        assert (
            refused.value.status_code == 400
            and "active reviewers" in refused.value.detail
        )
    body.reviewer_ids = []
    selected.rows = []
    with pytest.raises(HTTPException) as empty:
        await reviews.start_round(session, REVIEWER, body, object())
    assert (
        empty.value.status_code == 400 and "at least one reviewer" in empty.value.detail
    )
    lock.assert_awaited_with(session, path)
    session.add.assert_not_called()


async def test_start_round_insert_race_reports_conflict(monkeypatch):
    """A concurrent round insert returns a reload conflict."""
    import operator

    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.sql import operators

    path, reviewer_id = "/blog/drafts/example/", uuid4()
    body = reviews.RoundIn(
        post_path=path,
        post_title="Title",
        source_sha256="a" * 64,
        build_commit="abcdef123",
        blocks=[reviews.BlockIn(id="p", kind="p", text="Text")],
        reviewer_ids=[reviewer_id],
    )
    row = SimpleNamespace(id=reviewer_id, post_path=path, revoked_at=None)
    factory = _Factory(
        reviews.BlogReviewRound, lambda **fields: SimpleNamespace(**fields)
    )
    monkeypatch.setattr(reviews, "BlogReviewRound", factory)
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))
    monkeypatch.setattr(reviews, "_open_round", AsyncMock(return_value=None))
    monkeypatch.setattr(reviews, "_version_of", AsyncMock())

    async def scalar(statement):
        """Read only the requested draft's last round."""
        assert (
            _where(statement, "post_path", operator.eq, path)
            and "max(" in str(statement).lower()
        )
        return 1

    async def scalars(statement):
        """Return only the requested reviewer."""
        assert _where(statement, "id", operators.in_op, [reviewer_id])
        return SimpleNamespace(all=lambda: [row])

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        scalars=AsyncMock(side_effect=scalars),
        add=Mock(),
        flush=AsyncMock(side_effect=IntegrityError("insert", {}, Exception())),
    )
    with pytest.raises(HTTPException) as refused:
        await reviews.start_round(session, REVIEWER, body, object())
    assert refused.value.status_code == 409 and "another round" in refused.value.detail


async def test_resolve_comment_records_author_note_and_reads_post(monkeypatch):
    """Resolve or replace a note as the caller, then refresh the right post."""
    comment_id, round_id = uuid4(), uuid4()
    path = "/blog/drafts/example/"
    comment = SimpleNamespace(
        round_id=round_id, resolved_at=None, resolved_by=None, resolution=None
    )
    settings = object()
    lookup = AsyncMock(return_value=comment)
    read = AsyncMock(return_value="view")
    monkeypatch.setattr(reviews, "_post_comment", lookup)
    monkeypatch.setattr(reviews, "post_review", read)

    async def get(model, key):
        """Read only the resolved comment's round."""
        assert (model, key) == (reviews.BlogReviewRound, round_id)
        return SimpleNamespace(post_path=path)

    session = SimpleNamespace(get=AsyncMock(side_effect=get), flush=AsyncMock())
    assert (
        await reviews.resolve_comment(
            session,
            REVIEWER,
            comment_id,
            reviews.ResolveIn(resolution="done"),
            settings,
        )
        == "view"
    )
    assert (
        comment.resolved_at is not None
        and comment.resolved_by == REVIEWER.user_id
        and comment.resolution == "done"
    )
    lookup.assert_awaited_once_with(session, comment_id)
    session.flush.assert_awaited_once()
    read.assert_awaited_once_with(session, path, settings)


async def test_add_comment_requires_open_membership_and_returns_saved_comment(
    monkeypatch,
):
    """Only a member of the open round can save a comment under that round."""
    import operator
    from datetime import UTC, datetime

    from sqlalchemy.sql import operators

    path, round_id, reviewer_id = "/blog/drafts/example/", uuid4(), uuid4()
    reviewer = SimpleNamespace(id=reviewer_id, post_path=path)
    body = reviews.CommentIn(
        block_id="p",
        block_kind="p",
        block_order=0,
        block_text="Text",
        source_sha256="a" * 64,
        body="Feedback",
    )
    state = SimpleNamespace(round=None, member=None)

    async def scalar(statement):
        """Find only the open round for the reviewer's post."""
        assert _where(statement, "post_path", operator.eq, path)
        assert _where(statement, "closed_at", operators.is_, None)
        return state.round

    async def get(model, key):
        """Read only this reviewer's membership in this round."""
        assert (model, key) == (reviews.BlogReviewRoundMember, (round_id, reviewer_id))
        return state.member

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        get=AsyncMock(side_effect=get),
        add=Mock(),
        flush=AsyncMock(),
        refresh=AsyncMock(),
    )
    with pytest.raises(HTTPException) as no_round:
        await reviews.add_comment(session, reviewer, body)
    assert no_round.value.status_code == 409
    state.round = SimpleNamespace(id=round_id, number=4)
    with pytest.raises(HTTPException) as no_member:
        await reviews.add_comment(session, reviewer, body)
    assert no_member.value.status_code == 403
    session.add.assert_not_called()
    state.member = object()
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    factory = _Factory(
        reviews.BlogReviewComment,
        lambda **fields: SimpleNamespace(
            id=uuid4(), created_at=stamp, resolved_at=None, resolution=None, **fields
        ),
    )
    monkeypatch.setattr(reviews, "BlogReviewComment", factory)
    saved = await reviews.add_comment(session, reviewer, body)
    assert (saved.round_id, saved.reviewer_id, saved.round_number, saved.body) == (
        round_id,
        reviewer_id,
        4,
        "Feedback",
    )
    assert factory.build.call_args.kwargs == {
        "round_id": round_id,
        "reviewer_id": reviewer_id,
        **body.model_dump(),
    }
    session.flush.assert_awaited_once()
    session.refresh.assert_awaited_once()


async def test_rounds_group_members_and_comment_counts_by_round():
    """Each round reports its own ordered members and zero for missing counts."""
    import operator
    from datetime import UTC, datetime

    from sqlalchemy.sql import operators

    path = "/blog/drafts/example/"
    first, second, a, b = uuid4(), uuid4(), uuid4(), uuid4()
    stamp = datetime(2026, 1, 1, tzinfo=UTC)

    def row(round_id, number):
        """Build the attributes a round summary reads."""
        return SimpleNamespace(
            id=round_id,
            number=number,
            post_title="Title",
            source_sha256="a" * 64,
            build_commit="abcdef123",
            created_by="author",
            created_at=stamp,
            closed_at=None,
        )

    async def scalars(statement):
        """Read rounds only for the requested path in number order."""
        assert _where(statement, "post_path", operator.eq, path)
        assert len(statement._order_by_clauses) == 1 and statement._order_by_clauses[
            0
        ].compare(reviews.BlogReviewRound.number.__clause_element__())
        return SimpleNamespace(all=lambda: [row(first, 1), row(second, 2)])

    async def execute(statement):
        """Return memberships or counts only for the selected rounds."""
        assert _where(statement, "round_id", operators.in_op, [first, second])
        columns = list(statement.selected_columns)
        if columns[1].name == "reviewer_id":
            assert len(
                statement._order_by_clauses
            ) == 1 and statement._order_by_clauses[0].compare(
                reviews.BlogReviewRoundMember.added_at.__clause_element__()
            )
            return [(first, a), (first, b), (second, b)]
        assert columns[1].name == "count" and "GROUP BY" in str(statement)
        return [(first, 3)]

    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=scalars), execute=AsyncMock(side_effect=execute)
    )
    result = await reviews._rounds(session, reviews.BlogReviewRound.post_path == path)
    assert [
        (item.id, item.number, item.reviewer_ids, item.comment_count) for item in result
    ] == [(first, 1, [a, b], 3), (second, 2, [b], 0)]


async def test_reviewers_group_rounds_latest_versions_and_revoked_tokens(monkeypatch):
    """A reviewer has their own round list, latest pin, count and active link."""
    import operator
    from datetime import UTC, datetime

    from sqlalchemy.sql import operators

    path, a, b = "/blog/drafts/example/", uuid4(), uuid4()
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [
        SimpleNamespace(
            id=a,
            post_path=path,
            email="a@example.com",
            name="A",
            created_at=stamp,
            revoked_at=None,
        ),
        SimpleNamespace(
            id=b,
            post_path=path,
            email="b@example.com",
            name=None,
            created_at=stamp,
            revoked_at=stamp,
        ),
    ]

    async def scalars(statement):
        """Read only the post's reviewers in creation order."""
        assert _where(statement, "post_path", operator.eq, path)
        assert len(statement._order_by_clauses) == 1 and statement._order_by_clauses[
            0
        ].compare(reviews.BlogReviewer.created_at.__clause_element__())
        return SimpleNamespace(all=lambda: rows)

    async def execute(statement):
        """Return only selected reviewers' round, version or count rows."""
        assert _where(statement, "reviewer_id", operators.in_op, [a, b])
        columns = list(statement.selected_columns)
        if columns[1].name == "count":
            assert "GROUP BY" in str(statement)
            return [(a, 2)]
        assert len(statement._order_by_clauses) == 1 and statement._order_by_clauses[
            0
        ].compare(reviews.BlogReviewRound.number.__clause_element__())
        if columns[1].table.name == reviews.BlogReviewRound.__tablename__:
            return [(a, 1), (b, 2), (a, 3)]
        assert columns[1].table.name == reviews.BlogDraftVersion.__tablename__
        return [(a, 1), (b, 2), (a, 4)]

    token = Mock(side_effect=lambda row, key: f"{row.email}:{key}")
    monkeypatch.setattr(reviews, "link_token", token)
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=scalars), execute=AsyncMock(side_effect=execute)
    )
    result = await reviews._reviewers(
        session, reviews.BlogReviewer.post_path == path, "key"
    )
    assert [
        (item.id, item.rounds, item.version, item.comment_count, item.token)
        for item in result
    ] == [(a, [1, 3], 4, 2, "a@example.com:key"), (b, [2], 2, 0, None)]
    token.assert_called_once_with(rows[0], "key")


async def test_round_detail_reads_only_requested_round_and_blocks(monkeypatch):
    """A missing round is 404; a present one joins its own blocks and views."""
    import operator
    from datetime import UTC, datetime

    round_id = uuid4()
    path, settings = "/blog/drafts/example/", object()
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    summary = reviews.RoundOut(
        id=round_id,
        number=2,
        post_title="Title",
        source_sha256="a" * 64,
        build_commit="abcdef123",
        created_by="author",
        created_at=stamp,
        closed_at=None,
        reviewer_ids=[],
        comment_count=0,
    )
    state = SimpleNamespace(round=None)

    async def get(model, key):
        """Read only the requested round."""
        assert (model, key) == (reviews.BlogReviewRound, round_id)
        return state.round

    async def scalars(statement):
        """Return only the selected round's blocks in position order."""
        assert _where(statement, "round_id", operator.eq, round_id)
        assert len(statement._order_by_clauses) == 1 and statement._order_by_clauses[
            0
        ].compare(reviews.BlogReviewRoundBlock.position.__clause_element__())
        return [SimpleNamespace(position=0, block_id="p", block_kind="p", text="Text")]

    async def rounds(session, where):
        """Return only the requested round's summary."""
        assert _where(where, "id", operator.eq, round_id)
        return [summary]

    async def reviewers(session, where, key):
        """Return reviewers whose membership selects this round."""
        assert _where(where, "round_id", operator.eq, round_id) and key == "key"
        return []

    async def comments(session, where):
        """Return only comments belonging to this round."""
        assert _where(where, "round_id", operator.eq, round_id)
        return []

    session = SimpleNamespace(
        get=AsyncMock(side_effect=get), scalars=AsyncMock(side_effect=scalars)
    )
    monkeypatch.setattr(reviews, "_rounds", AsyncMock(side_effect=rounds))
    monkeypatch.setattr(reviews, "_reviewers", AsyncMock(side_effect=reviewers))
    monkeypatch.setattr(reviews, "_comments", AsyncMock(side_effect=comments))
    monkeypatch.setattr(reviews, "review_key", Mock(return_value="key"))
    with pytest.raises(HTTPException) as refused:
        await reviews.round_detail(session, round_id, settings)
    assert refused.value.status_code == 404
    session.scalars.assert_not_awaited()
    state.round = SimpleNamespace(post_path=path)
    detail = await reviews.round_detail(session, round_id, settings)
    assert detail.post_path == path and detail.round == summary
    assert [
        (block.position, block.block_id, block.text) for block in detail.blocks
    ] == [(0, "p", "Text")]
    assert detail.reviewers == [] and detail.comments == []
