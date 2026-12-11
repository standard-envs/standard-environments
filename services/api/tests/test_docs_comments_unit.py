"""Unit checks for documentation discussion anchors and audience boundaries."""

from datetime import UTC, datetime
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from docs_unit_support import namespace
from fastapi import HTTPException

from ge_api.services import docs_comments


def comment(**changes):
    """Supply the persisted comment fields used by the response projection."""
    fields = dict(
        id=uuid4(),
        page_id=uuid4(),
        revision_id=uuid4(),
        block_id="intro",
        quote=None,
        start=None,
        end=None,
        original_text="One two",
        body="Question",
        parent_id=None,
        resolved=False,
        public=True,
        author_id="reader",
        author_name="Reader",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
    )
    return namespace(**(fields | changes))


@pytest.mark.parametrize(
    ("text", "quote", "start", "end", "expected"),
    [
        (" One  two ", None, None, None, "current"),
        ("One two", "two", 4, 7, "current"),
        ("One two", "one", 4, 7, "earlier"),
        ("Different", None, None, None, "earlier"),
        (None, None, None, None, "earlier"),
    ],
)
def test_comment_anchor_tracks_text_and_exact_selection(
    text, quote, start, end, expected
):
    """Changed blocks or selections stay attached to earlier text."""
    row = comment(quote=quote, start=start, end=end)
    current = namespace(blocks="[]")
    blocks = {} if text is None else {"intro": text}
    result = docs_comments.comment_out(row, current, blocks=blocks)
    assert result["anchor_status"] == expected
    assert result["body"] == "Question"


def test_comment_anchor_marks_changed_media_as_earlier():
    """Replacing an image changes its anchor even when its caption is unchanged."""
    row = comment(original_text="Caption")
    result = docs_comments.comment_out(
        row,
        namespace(blocks="[]"),
        blocks={"intro": "Caption"},
        current_images={"intro": "/new"},
        original_images={"intro": "/old"},
    )
    assert result["anchor_status"] == "earlier"


def test_page_level_comment_stays_current_without_a_revision():
    """A comment on the page itself has no block anchor to become stale."""
    result = docs_comments.comment_out(comment(block_id=None), None)
    assert result["anchor_status"] == "current"


@pytest.mark.parametrize("view", ["draft", "published"])
def test_contribution_view_requires_its_current_revision(view):
    """An explicitly selected audience cannot submit against its old pointer."""
    page = namespace(revision_id="draft-now", published_revision_id="live-now")
    with pytest.raises(HTTPException) as caught:
        docs_comments.check_contribution_view(page, namespace(id="older"), view)
    assert caught.value.status_code == 409
    assert "reload" in caught.value.detail


@pytest.mark.parametrize(
    ("view", "revision"),
    [("draft", "draft-now"), ("published", "live-now"), (None, "older")],
)
def test_contribution_view_allows_matching_or_unselected_audience(view, revision):
    """A matching selected revision or an unspecified view proceeds."""
    page = namespace(revision_id="draft-now", published_revision_id="live-now")
    docs_comments.check_contribution_view(page, namespace(id=revision), view)


async def test_reader_cannot_contribute_to_a_stale_revision():
    """A reader's stale revision is refused before the revision is loaded."""
    page_id, live_id, old_id = uuid4(), uuid4(), uuid4()
    page = namespace(id=page_id, published_revision_id=live_id)
    live = namespace(id=live_id, page_id=page_id)
    session = namespace(
        execute=AsyncMock(return_value=Mock(first=Mock(return_value=(page, live)))),
        get=AsyncMock(),
    )
    with pytest.raises(HTTPException) as caught:
        await docs_comments.revision_for_collaboration(
            session, namespace(is_admin=False), page_id, old_id
        )
    assert caught.value.status_code == 409
    session.get.assert_not_awaited()


async def test_collaboration_refuses_a_revision_from_another_page():
    """Matching revision IDs cannot authorize a revision owned by another page."""
    page_id, live_id = uuid4(), uuid4()
    page = namespace(id=page_id, published_revision_id=live_id)
    live = namespace(id=live_id, page_id=page_id)
    foreign = namespace(id=live_id, page_id=uuid4())
    session = namespace(
        execute=AsyncMock(return_value=Mock(first=Mock(return_value=(page, live)))),
        get=AsyncMock(return_value=foreign),
    )
    with pytest.raises(HTTPException) as caught:
        await docs_comments.revision_for_collaboration(
            session, namespace(is_admin=False), page_id, live_id
        )
    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "problem", ["missing", "other_page", "nested", "private", "wrong_view"]
)
async def test_reply_rejects_invalid_or_inaccessible_threads(problem):
    """Replies must target an accessible root thread on the same page and view."""
    from ge_api.services.docs_content import CommentIn

    page_id, revision_id, parent_id = uuid4(), uuid4(), uuid4()
    page = namespace(
        id=page_id, revision_id=revision_id, published_revision_id=revision_id
    )
    revision = namespace(id=revision_id, page_id=page_id)
    parent = namespace(
        page_id=page_id,
        parent_id=None,
        public=True,
        revision_id=revision_id,
    )
    is_admin = problem == "wrong_view"
    view: Literal["draft", "published"] = "draft" if is_admin else "published"
    if problem == "missing":
        parent = None
    elif problem == "other_page":
        parent.page_id = uuid4()
    elif problem == "nested":
        parent.parent_id = uuid4()
    elif problem == "private":
        parent.public = False
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, revision)))]
        ),
        get=AsyncMock(return_value=parent),
        commit=AsyncMock(),
    )
    body = CommentIn(revision_id=revision_id, body="Reply", parent_id=parent_id)
    with pytest.raises(HTTPException) as caught:
        await docs_comments.add_comment(
            session, namespace(is_admin=is_admin), page_id, body, view
        )
    expected = {
        "missing": 422,
        "other_page": 422,
        "nested": 422,
        "private": 404,
        "wrong_view": 409,
    }
    assert caught.value.status_code == expected[problem]
    session.commit.assert_not_awaited()


async def test_reply_refuses_a_different_original_revision():
    """A reply must retain the revision pinned by its thread."""
    from ge_api.services.docs_content import CommentIn

    page_id, current_id, original_id, wrong_id, parent_id = (uuid4() for _ in range(5))
    page = namespace(
        id=page_id, revision_id=current_id, published_revision_id=current_id
    )
    current = namespace(id=current_id, page_id=page_id)
    original = namespace(id=original_id, page_id=page_id)
    parent = namespace(
        page_id=page_id, parent_id=None, public=True, revision_id=original_id
    )
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, current)))]
        ),
        get=AsyncMock(side_effect=[parent, original]),
        commit=AsyncMock(),
    )
    body = CommentIn(revision_id=wrong_id, body="Reply", parent_id=parent_id)
    with pytest.raises(HTTPException) as caught:
        await docs_comments.add_comment(
            session, namespace(is_admin=False), page_id, body, "published"
        )
    assert caught.value.status_code == 409
    assert "original revision" in caught.value.detail
    session.commit.assert_not_awaited()


async def test_public_thread_uses_the_current_published_revision():
    """An operator viewing a draft checks public anchors against the public copy."""
    from ge_api.db.tables.docs import DocPage, DocRevision

    page_id, draft_id, live_id = uuid4(), uuid4(), uuid4()
    page = namespace(id=page_id, published_revision_id=live_id)
    draft = namespace(id=draft_id)
    live = namespace(id=live_id)
    session = namespace(
        execute=AsyncMock(return_value=Mock(first=Mock(return_value=(page, live))))
    )
    result = await docs_comments.thread_revision(session, page, draft, True)
    assert result.id == live_id
    selected = session.execute.await_args.args[0].get_final_froms()[0]
    assert selected.onclause.compare(DocRevision.id == DocPage.published_revision_id)


async def test_private_thread_keeps_its_selected_revision_without_a_read():
    """A private discussion stays attached to the operator's draft."""
    page = namespace(published_revision_id=uuid4())
    draft = namespace(id=uuid4())
    session = namespace(execute=AsyncMock())
    result = await docs_comments.thread_revision(session, page, draft, False)
    assert result is draft
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("kind", ["missing", "reply"])
async def test_resolve_rejects_missing_or_non_root_comments(kind):
    """An operator can resolve a thread root, never a missing row or reply."""
    row = None if kind == "missing" else namespace(parent_id=uuid4())
    session = namespace(
        execute=AsyncMock(), get=AsyncMock(return_value=row), commit=AsyncMock()
    )
    with pytest.raises(HTTPException) as caught:
        await docs_comments.resolve_comment(
            session,
            namespace(is_admin=True),
            uuid4(),
            namespace(resolved=True),
        )
    assert caught.value.status_code == 404
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("problem", ["missing_block", "wrong_quote"])
async def test_new_thread_refuses_an_invalid_anchor(problem):
    """A new comment must name an existing block and its exact selected text."""
    import json

    from ge_api.services.docs_content import CommentIn

    page_id, revision_id = uuid4(), uuid4()
    page = namespace(
        id=page_id, published_revision_id=revision_id, revision_id=revision_id
    )
    blocks = [
        {
            "id": "intro",
            "type": "paragraph",
            "content": [{"type": "text", "text": "Hello world", "styles": {}}],
        }
    ]
    revision = namespace(id=revision_id, page_id=page_id, blocks=json.dumps(blocks))
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, revision)))]
        ),
        get=AsyncMock(return_value=revision),
        commit=AsyncMock(),
    )
    body = CommentIn(
        revision_id=revision_id,
        body="Question",
        block_id="missing" if problem == "missing_block" else "intro",
        quote=None if problem == "missing_block" else "Hello",
        start=None if problem == "missing_block" else 6,
        end=None if problem == "missing_block" else 11,
    )
    with pytest.raises(HTTPException) as caught:
        await docs_comments.add_comment(
            session, namespace(is_admin=False), page_id, body, "published"
        )
    assert caught.value.status_code == 422
    assert (
        "block is not" if problem == "missing_block" else "exactly match"
    ) in caught.value.detail
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("view", ["published", "draft"])
async def test_comment_listing_applies_public_and_publication_guards(view):
    """Published counts and candidates exclude private or unpublished threads."""
    import sqlalchemy as sa
    from docs_unit_support import has_predicate

    from ge_api.db.tables.docs import DocComment, DocPublication

    page_id, live_id = uuid4(), uuid4()
    page = namespace(id=page_id, published_revision_id=live_id)
    revision = namespace(id=live_id, page_id=page_id)
    selected = Mock(first=Mock(return_value=(page, revision)))
    candidates = Mock(tuples=Mock(return_value=[]))
    session = namespace(
        scalar=AsyncMock(return_value=0),
        execute=AsyncMock(side_effect=[selected, candidates]),
        scalars=AsyncMock(),
    )
    result = await docs_comments.comments(
        session, namespace(is_admin=True), page_id, None, 10, 0, view
    )
    assert result["items"] == [] and result["total"] == 0
    public = DocComment.public.is_(True)
    published = sa.exists().where(DocPublication.revision_id == DocComment.revision_id)
    for statement in (
        session.scalar.await_args.args[0],
        session.execute.await_args_list[1].args[0],
    ):
        assert has_predicate(statement, public) is (view == "published")
        assert has_predicate(statement, published) is (view == "published")
    session.scalars.assert_not_awaited()


def fake_comment_model(monkeypatch):
    """Replace only ORM construction with a production-shaped in-memory record."""
    from datetime import UTC, datetime

    def construct(**values):
        """Supply generated fields and retain the actual write values."""
        return comment(
            id=uuid4(), created_at=datetime(2026, 12, 3, tzinfo=UTC), **values
        )

    monkeypatch.setattr(docs_comments, "DocComment", construct)


async def test_create_public_thread_persists_the_selected_anchor(monkeypatch):
    """A valid public selection is recorded and returned as a current anchor."""
    import json

    from ge_api.services.docs_content import CommentIn

    fake_comment_model(monkeypatch)
    page_id, revision_id = uuid4(), uuid4()
    page = namespace(
        id=page_id, published_revision_id=revision_id, revision_id=revision_id
    )
    blocks = [
        {
            "id": "intro",
            "type": "paragraph",
            "content": [{"type": "text", "text": "Hello world", "styles": {}}],
        }
    ]
    revision = namespace(id=revision_id, page_id=page_id, blocks=json.dumps(blocks))
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, revision)))]
        ),
        get=AsyncMock(return_value=revision),
        add=Mock(),
        commit=AsyncMock(),
    )
    body = CommentIn(
        revision_id=revision_id,
        body="  Explain  ",
        block_id="intro",
        quote="world",
        start=6,
        end=11,
    )
    principal = namespace(is_admin=False, user_id="reader", display_name="Reader")
    result = await docs_comments.add_comment(
        session, principal, page_id, body, "published"
    )
    assert result["body"] == "Explain" and result["public"] is True
    assert result["block_id"] == "intro" and result["quote"] == "world"
    assert (
        result["original_text"] == "Hello world"
        and result["anchor_status"] == "current"
    )
    stored = session.add.call_args.args[0]
    assert stored.author_id == "reader" and stored.page_id == page_id
    session.commit.assert_awaited_once()


async def test_create_reply_inherits_its_public_thread_anchor(monkeypatch):
    """A reply keeps its root's audience, revision, resolution and selection."""
    import json

    from ge_api.services.docs_content import CommentIn

    fake_comment_model(monkeypatch)
    page_id, revision_id, parent_id = uuid4(), uuid4(), uuid4()
    page = namespace(
        id=page_id, published_revision_id=revision_id, revision_id=revision_id
    )
    blocks = [
        {
            "id": "intro",
            "type": "paragraph",
            "content": [{"type": "text", "text": "Hello world", "styles": {}}],
        }
    ]
    revision = namespace(id=revision_id, page_id=page_id, blocks=json.dumps(blocks))
    parent = comment(
        id=parent_id,
        page_id=page_id,
        revision_id=revision_id,
        public=True,
        block_id="intro",
        quote="world",
        start=6,
        end=11,
        resolved=True,
    )
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, revision)))]
        ),
        get=AsyncMock(side_effect=[parent, revision]),
        add=Mock(),
        commit=AsyncMock(),
    )
    body = CommentIn(revision_id=revision_id, body="Reply", parent_id=parent_id)
    principal = namespace(is_admin=False, user_id="reader", display_name="Reader")
    result = await docs_comments.add_comment(
        session, principal, page_id, body, "published"
    )
    assert result["parent_id"] == parent_id and result["revision_id"] == revision_id
    assert result["public"] is True and result["resolved"] is True
    assert (result["block_id"], result["quote"], result["start"], result["end"]) == (
        "intro",
        "world",
        6,
        11,
    )
    assert result["anchor_status"] == "current"
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("resolved", [False, True])
async def test_resolve_root_updates_the_whole_thread_and_commits(resolved):
    """An operator sets the requested state on the root and its replies."""
    import sqlalchemy as sa
    from sqlalchemy.sql.dml import Update
    from sqlalchemy.sql.selectable import Select

    from ge_api.db.tables.docs import DocComment
    from ge_api.services.docs_content import ResolveIn

    page_id, revision_id, thread_id = uuid4(), uuid4(), uuid4()
    root = comment(
        id=thread_id,
        page_id=page_id,
        revision_id=revision_id,
        parent_id=None,
        block_id=None,
        public=True,
        resolved=not resolved,
    )
    page = namespace(
        id=page_id, revision_id=revision_id, published_revision_id=revision_id
    )
    revision = namespace(id=revision_id, page_id=page_id)

    async def execute(statement):
        """Simulate session synchronization using the actual update value."""
        if isinstance(statement, Update):
            root.resolved = statement.compile().params["resolved"]
        elif isinstance(statement, Select):
            return Mock(first=Mock(return_value=(page, revision)))
        return None

    session = namespace(
        execute=AsyncMock(side_effect=execute),
        get=AsyncMock(return_value=root),
        commit=AsyncMock(),
    )
    result = await docs_comments.resolve_comment(
        session, namespace(is_admin=True), thread_id, ResolveIn(resolved=resolved)
    )
    update = session.execute.await_args_list[1].args[0]
    expected = sa.or_(DocComment.id == thread_id, DocComment.parent_id == thread_id)
    assert update.whereclause.compare(expected)
    assert update.compile().params["resolved"] is resolved
    assert result["id"] == thread_id
    assert result["resolved"] is resolved
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("text", "status"), [("One two", "current"), ("Changed", "earlier")]
)
async def test_comment_listing_projects_returned_anchor(text, status):
    """A returned thread reports whether its current block still matches."""
    import json

    page_id, revision_id, comment_id = uuid4(), uuid4(), uuid4()
    page = namespace(id=page_id, published_revision_id=revision_id)
    revision = namespace(
        id=revision_id,
        page_id=page_id,
        blocks=json.dumps(
            [
                {
                    "id": "intro",
                    "type": "paragraph",
                    "content": [{"type": "text", "text": text, "styles": {}}],
                }
            ]
        ),
    )
    row = comment(id=comment_id, page_id=page_id, revision_id=revision_id)
    session = namespace(
        scalar=AsyncMock(return_value=1),
        execute=AsyncMock(
            side_effect=[
                Mock(first=Mock(return_value=(page, revision))),
                Mock(tuples=Mock(return_value=[(comment_id, 1)])),
                Mock(all=Mock(return_value=[(row, revision_id)])),
            ]
        ),
        scalars=AsyncMock(return_value=[revision]),
    )
    result = await docs_comments.comments(
        session, namespace(is_admin=False), page_id, None, 10, 0
    )
    assert result["total"] == 1
    assert [(item["id"], item["anchor_status"]) for item in result["items"]] == [
        (comment_id, status)
    ]
    session.scalars.assert_awaited_once()


async def test_reply_marks_replaced_public_media_as_earlier():
    """Replies compare the original image with the currently published image."""
    from docs_unit_support import DocsSession, image_block, stored_page, stored_revision

    from ge_api.db.tables.docs import DocComment
    from ge_api.services.docs_content import CommentIn

    old = stored_revision(uuid4(), blocks=[image_block("a" * 64)])
    live = stored_revision(uuid4(), blocks=[image_block("b" * 64)])
    page = stored_page(revision=live, published=live)
    root = DocComment(
        id=uuid4(),
        page_id=page.id,
        revision_id=old.id,
        block_id="img",
        quote=None,
        start=None,
        end=None,
        original_text="",
        body="Question",
        parent_id=None,
        resolved=False,
        public=True,
        author_id="reader",
        author_name="Reader",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
    )
    session = DocsSession(page, old, live, root)
    body = CommentIn(revision_id=old.id, body="Reply", parent_id=root.id)
    principal = namespace(is_admin=False, user_id="reader", display_name="Reader")

    result = await docs_comments.add_comment(session, principal, page.id, body)

    assert result["anchor_status"] == "earlier"
    assert result["revision_id"] == old.id and result["public"] is True
    assert session.commits == 1


async def test_reply_refuses_missing_original_revision(monkeypatch):
    """A failed original-revision lookup cannot create a reply."""
    from docs_unit_support import DocsSession, stored_page, stored_revision

    from ge_api.db.tables.docs import DocComment, DocRevision
    from ge_api.services.docs_content import CommentIn

    old = stored_revision(uuid4())
    live = stored_revision(uuid4())
    page = stored_page(revision=live, published=live)
    root = DocComment(
        id=uuid4(),
        page_id=page.id,
        revision_id=old.id,
        block_id=None,
        quote=None,
        start=None,
        end=None,
        original_text=None,
        body="Question",
        parent_id=None,
        resolved=False,
        public=True,
        author_id="reader",
        author_name="Reader",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
    )
    session = DocsSession(page, old, live, root)
    get = session.get

    async def missing_revision(model, key):
        """Simulate an absent original revision without changing stored fixtures."""
        return None if model is DocRevision and key == old.id else await get(model, key)

    monkeypatch.setattr(session, "get", missing_revision)
    body = CommentIn(revision_id=old.id, body="Reply", parent_id=root.id)
    with pytest.raises(HTTPException) as caught:
        await docs_comments.add_comment(
            session, namespace(is_admin=False), page.id, body
        )
    assert caught.value.status_code == 404
    assert caught.value.detail == "documentation revision not found"
    assert session.commits == 0 and not session.added


@pytest.mark.parametrize("problem", ["blank", "quote"])
async def test_comment_service_defends_against_invalid_input(problem):
    """Service guards also refuse malformed input normally stopped by the schema."""
    from docs_unit_support import DocsSession, stored_page, stored_revision

    from ge_api.services.docs_content import CommentIn

    revision = stored_revision()
    page = stored_page(revision=revision, published=revision)
    session = DocsSession(page, revision)
    body = CommentIn.model_construct(
        revision_id=revision.id,
        body="   " if problem == "blank" else "Question",
        block_id=None if problem == "blank" else "a",
        quote=None if problem == "blank" else "absent",
    )
    with pytest.raises(HTTPException) as caught:
        await docs_comments.add_comment(
            session,
            namespace(is_admin=False, user_id="reader", display_name="Reader"),
            page.id,
            body,
        )
    assert caught.value.status_code == 422
    assert caught.value.detail == (
        "comment body cannot be empty"
        if problem == "blank"
        else "selected text must belong to the anchored block"
    )
    assert session.commits == 0 and not session.added


async def test_published_queue_filters_resolution_and_compares_image_history():
    """The operator queue selects unresolved public threads and checks their images."""
    from docs_unit_support import DocsSession, image_block, stored_page, stored_revision

    from ge_api.db.tables.docs import DocComment, DocPublication

    old = stored_revision(uuid4(), blocks=[image_block("a" * 64)])
    live = stored_revision(uuid4(), blocks=[image_block("b" * 64)])
    page = stored_page(revision=live, published=live)
    publication = DocPublication(
        revision_id=old.id,
        created_by="editor",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    live_publication = DocPublication(
        revision_id=live.id,
        created_by="editor",
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
    )

    def stored_comment(*, resolved, public, revision):
        """Create a persisted thread with a media anchor."""
        return DocComment(
            id=uuid4(),
            page_id=page.id,
            revision_id=revision.id,
            block_id="img",
            quote=None,
            start=None,
            end=None,
            original_text="",
            body="Question",
            parent_id=None,
            resolved=resolved,
            public=public,
            author_id="reader",
            author_name="Reader",
            created_at=datetime(2026, 12, 3, tzinfo=UTC),
        )

    wanted = stored_comment(resolved=False, public=True, revision=old)
    resolved = stored_comment(resolved=True, public=True, revision=old)
    private = stored_comment(resolved=False, public=False, revision=old)
    session = DocsSession(
        page, old, live, publication, live_publication, wanted, resolved, private
    )
    result = await docs_comments.comments(
        session, namespace(is_admin=True), None, False, 10, 0
    )
    assert result["total"] == 1
    assert [(item["id"], item["anchor_status"]) for item in result["items"]] == [
        (wanted.id, "earlier")
    ]


async def test_comment_queue_requires_operator():
    """A reader cannot enumerate the cross-page discussion queue."""
    from docs_unit_support import DocsSession

    with pytest.raises(HTTPException) as caught:
        await docs_comments.comments(
            DocsSession(), namespace(is_admin=False), None, None, 10, 0
        )
    assert caught.value.status_code == 403
