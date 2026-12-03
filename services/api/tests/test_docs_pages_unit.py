"""Unit checks for documentation page access and revision decisions."""

import pytest
from docs_unit_support import namespace
from fastapi import HTTPException

from ge_api.services import docs_pages


def test_reader_cannot_request_a_draft_view() -> None:
    """Private draft views require an operator."""
    reader = namespace(is_admin=False)
    with pytest.raises(HTTPException) as caught:
        docs_pages.check_view(reader, "draft")
    assert caught.value.status_code == 403
    assert caught.value.detail == "documentation drafts require an admin or dev"


def test_published_view_is_available_to_a_reader_and_draft_to_an_operator() -> None:
    """The draft check does not also block public views or operators."""
    docs_pages.check_view(namespace(is_admin=False), "published")
    docs_pages.check_view(namespace(is_admin=True), "draft")


def test_revision_pointer_tracks_the_requested_audience() -> None:
    """Public reads select the published pointer instead of the private draft."""
    from ge_api.db.tables.docs import DocPage

    assert docs_pages.revision_pointer("published") is DocPage.published_revision_id
    assert docs_pages.revision_pointer("draft") is DocPage.revision_id


def test_expected_revision_rejects_a_stale_editor() -> None:
    """An edit based on an old draft cannot overwrite the newer draft."""
    from uuid import uuid4

    with pytest.raises(HTTPException) as caught:
        docs_pages.expect(namespace(revision_id=uuid4()), uuid4())
    assert caught.value.status_code == 409
    assert "draft changed" in caught.value.detail


def test_expected_revision_accepts_the_current_draft() -> None:
    """The current editor may continue to write."""
    from uuid import uuid4

    revision = uuid4()
    docs_pages.expect(namespace(revision_id=revision), revision)


def test_page_output_hides_source_refs_in_published_view() -> None:
    """Published snapshots expose blocks but never the private source refs."""
    import json
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.services.docs_content import validate_blocks

    revision_id = uuid4()
    page = namespace(id=uuid4(), published_revision_id=revision_id)
    revision = namespace(
        id=revision_id,
        slug="guide",
        title="Guide",
        parent_id=None,
        position=0,
        targets='[{"key":"help","block_id":null}]',
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
        blocks='[{"id":"p","type":"paragraph","content":[]}]',
        source_refs='["private"]',
    )
    validate_blocks(json.loads(revision.blocks))
    public = docs_pages.page_out(page, revision, "published")
    draft = docs_pages.page_out(page, revision, "draft")
    summary = docs_pages.page_out(page, revision, "draft", include_content=False)
    assert public["blocks"] == [{"id": "p", "type": "paragraph", "content": []}]
    assert "source_refs" not in public
    assert draft["source_refs"] == ["private"]
    assert "blocks" not in summary and "source_refs" not in summary


async def test_page_revision_reports_missing_selected_revision() -> None:
    """A missing published pointer returns 404 even when a draft exists."""
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.db.tables.docs import DocPage, DocRevision

    draft_page = namespace(published_revision_id=None)
    draft_revision = namespace()

    async def lookup(statement):
        """A draft-only page has a result only when the query joins its draft."""
        join = statement.get_final_froms()[0]
        draft = not join.onclause.compare(
            DocRevision.id == DocPage.published_revision_id
        )
        row = (draft_page, draft_revision) if draft else None
        return Mock(first=Mock(return_value=row))

    session = namespace(execute=AsyncMock(side_effect=lookup))
    with pytest.raises(HTTPException) as caught:
        await docs_pages.page_revision(session, uuid4(), "published")
    assert caught.value.status_code == 404
    assert session.execute.await_count == 1


async def test_published_slug_falls_back_to_publication_history() -> None:
    """A previous published slug resolves to the selected current public revision."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from sqlalchemy.sql.selectable import Join

    from ge_api.db.tables.docs import DocPage, DocPublication, DocRevision

    live_id = uuid4()
    page = namespace(id=uuid4(), published_revision_id=live_id)
    revision = namespace(
        id=live_id,
        slug="new-name",
        title="Guide",
        parent_id=None,
        position=0,
        targets="[]",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
        blocks="[]",
        source_refs='["secret"]',
    )
    session = namespace(
        execute=AsyncMock(
            side_effect=[
                Mock(first=Mock(return_value=None)),
                Mock(first=Mock(return_value=(page, revision))),
            ]
        )
    )
    result = await docs_pages.read_page(
        session, namespace(is_admin=False), "old-name", "published"
    )
    assert result["slug"] == "new-name"
    assert "source_refs" not in result
    assert session.execute.await_count == 2
    for call in session.execute.await_args_list:
        current = call.args[0].get_final_froms()[0]
        joins = []
        while isinstance(current, Join):
            joins.append(current)
            current = current.left
        assert any(
            join.onclause is not None
            and join.onclause.compare(DocRevision.id == DocPage.published_revision_id)
            for join in joins
        )
    assert any(join.right.compare(DocPublication.__table__) for join in joins)


async def test_missing_draft_slug_does_not_read_publication_history() -> None:
    """An operator's missing draft slug cannot resolve through public history."""
    from unittest.mock import AsyncMock, Mock

    session = namespace(
        execute=AsyncMock(return_value=Mock(first=Mock(return_value=None)))
    )
    with pytest.raises(HTTPException) as caught:
        await docs_pages.read_page(
            session, namespace(is_admin=True), "missing", "draft"
        )
    assert caught.value.status_code == 404
    assert session.execute.await_count == 1


@pytest.mark.parametrize(
    "conflict", ["current_slug", "historical_slug", "target", "cycle", "missing_parent"]
)
async def test_snapshot_rejects_cross_page_conflicts(conflict: str) -> None:
    """A snapshot cannot reuse another page's slug, target or invalid ancestry."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    page_id, other_id, absent_id = uuid4(), uuid4(), uuid4()
    other = namespace(
        page_id=other_id, parent_id=None, slug="other", targets='[{"key":"other"}]'
    )
    body = namespace(
        slug="guide", targets=[namespace(key="help")], parent_id=None, blocks=[]
    )
    history = None
    if conflict == "current_slug":
        other.slug = "guide"
    elif conflict == "historical_slug":
        history = uuid4()
    elif conflict == "target":
        other.targets = '[{"key":"help"}]'
    elif conflict == "cycle":
        body.parent_id = other_id
        other.parent_id = page_id
    else:
        body.parent_id = absent_id
    session = namespace(
        scalars=AsyncMock(return_value=[other]), scalar=AsyncMock(return_value=history)
    )
    with pytest.raises(HTTPException) as caught:
        await docs_pages.validate_snapshot(session, page_id, body)
    assert caught.value.status_code == 409
    expected = {
        "current_slug": "slug",
        "historical_slug": "slug",
        "target": "contextual",
        "cycle": "cycle",
        "missing_parent": "parent",
    }
    assert expected[conflict] in caught.value.detail


async def test_snapshot_accepts_an_existing_parent_and_unique_keys() -> None:
    """A valid parent and disjoint target keys pass without an image lookup."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    page_id, parent = uuid4(), uuid4()
    existing = namespace(
        page_id=parent, parent_id=None, slug="other", targets='[{"key":"other"}]'
    )
    body = namespace(
        slug="guide", targets=[namespace(key="help")], parent_id=parent, blocks=[]
    )
    session = namespace(
        scalars=AsyncMock(return_value=[existing]), scalar=AsyncMock(return_value=None)
    )
    await docs_pages.validate_snapshot(session, page_id, body)
    assert session.scalars.await_count == 1


async def test_unuploaded_media_is_rejected() -> None:
    """An image reference must have uploaded metadata before it is saved."""
    from unittest.mock import AsyncMock

    digest = "a" * 64
    blocks = [
        {
            "id": "img",
            "type": "image",
            "props": {"url": f"/api/ge/docs/images/{digest}"},
        }
    ]
    session = namespace(scalars=AsyncMock(return_value=[]))
    with pytest.raises(HTTPException) as caught:
        await docs_pages.validate_images(session, blocks)
    assert caught.value.status_code == 422
    assert "not been uploaded" in caught.value.detail


async def test_uploaded_media_is_accepted() -> None:
    """An image with matching uploaded metadata passes admission."""
    from unittest.mock import AsyncMock

    digest = "a" * 64
    blocks = [
        {
            "id": "img",
            "type": "image",
            "props": {"url": f"/api/ge/docs/images/{digest}"},
        }
    ]
    session = namespace(scalars=AsyncMock(return_value=[digest]))
    await docs_pages.validate_images(session, blocks)
    assert session.scalars.await_count == 1


async def test_reader_cannot_look_up_a_private_draft():
    """Authorization rejects a draft lookup before any database read."""
    from unittest.mock import AsyncMock

    session = namespace(execute=AsyncMock())
    with pytest.raises(HTTPException) as caught:
        await docs_pages.read_page(session, namespace(is_admin=False), "guide", "draft")
    assert caught.value.status_code == 403
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("query", [None, "hello"])
async def test_page_list_includes_excerpt_only_for_search(query):
    """Search results carry excerpts while neither list exposes snapshot content."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock
    from uuid import uuid4

    page_id, revision_id = uuid4(), uuid4()
    page = namespace(id=page_id, published_revision_id=revision_id)
    revision = namespace(
        id=revision_id,
        slug="guide",
        title="Guide",
        parent_id=None,
        position=0,
        targets="[]",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
        blocks="[]",
        source_refs='["secret"]',
    )
    row = (page, revision) if query is None else (page, revision, "search excerpt")
    from docs_unit_support import has_predicate

    from ge_api.db.tables.docs import DocRevision

    def matches(statement):
        """The fixture matches a search only when its filter is enforced."""
        return query is None or has_predicate(
            statement, DocRevision.search_text.icontains(query, autoescape=True)
        )

    async def count(statement):
        """Return the matched count for the count query."""
        return 1 if matches(statement) else 0

    async def fetch(statement):
        """Return the fixture only when the row query enforces the filter."""
        return [row] if matches(statement) else []

    session = namespace(
        scalar=AsyncMock(side_effect=count), execute=AsyncMock(side_effect=fetch)
    )
    result = await docs_pages.pages(
        session, namespace(is_admin=False), "published", 10, 0, query
    )
    item = result["items"][0]
    assert result["total"] == 1 and item["slug"] == "guide"
    assert "blocks" not in item and "source_refs" not in item
    if query is None:
        assert "excerpt" not in item
    else:
        assert item["excerpt"] == "search excerpt"


def test_stripped_snapshot_removes_only_retired_targets():
    """Retiring one help key keeps the rest of the document and its source refs."""
    revision = namespace(
        slug="guide",
        title="Guide",
        parent_id=None,
        position=1,
        blocks="[]",
        targets='[{"key":"remove"},{"key":"keep"}]',
        source_refs='["source"]',
    )
    snapshot = docs_pages.stripped_snapshot(revision, {"remove"})
    assert snapshot is not None
    assert [target.key for target in snapshot.targets] == ["keep"]
    assert snapshot.source_refs == ["source"]
    assert snapshot.title == "Guide" and snapshot.position == 1


def test_stripped_snapshot_skips_when_no_key_was_removed():
    """No matching target means there is no replacement snapshot to publish."""
    revision = namespace(targets='[{"key":"keep"}]')
    assert docs_pages.stripped_snapshot(revision, {"other"}) is None


@pytest.mark.parametrize("missing", [True, False])
async def test_restore_refuses_missing_or_other_page_revision(missing):
    """A historical revision is never restored onto a different page."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    page_id = uuid4()
    row = None if missing else namespace(page_id=uuid4())
    session = namespace(get=AsyncMock(return_value=row), execute=AsyncMock())
    body = namespace(revision_id=uuid4(), expected_revision_id=uuid4())
    with pytest.raises(HTTPException) as caught:
        await docs_pages.restore(session, namespace(is_admin=True), page_id, body)
    assert caught.value.status_code == 404
    session.execute.assert_not_awaited()
