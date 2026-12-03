"""Unit checks for documentation proposal decisions and snapshots."""

from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from docs_unit_support import namespace
from fastapi import HTTPException

from ge_api.services import docs_proposals


def proposal(**changes):
    """Supply the fields written for a proposal and read by its projection."""
    fields = dict(
        id=uuid4(),
        page_id=uuid4(),
        base_revision_id=uuid4(),
        kind="replace",
        target_block_id="intro",
        blocks="[]",
        title=None,
        slug=None,
        parent_id=None,
        position=0,
        status="pending",
        author_id="author",
        author_name="Author",
        created_at="time",
        accepted_revision_id=None,
        decision_note=None,
        decided_by=None,
        decided_by_name=None,
        decided_at=None,
    )
    return namespace(**(fields | changes))


def test_replace_preserves_target_id_and_nested_neighbors():
    """A replacement keeps the existing anchor and leaves siblings in order."""
    from ge_api.services.docs_content import validate_blocks

    source: list[dict[str, Any]] = [
        {
            "id": "parent",
            "type": "paragraph",
            "content": [],
            "children": [
                {"id": "intro", "type": "paragraph", "content": []},
                {"id": "next", "type": "paragraph", "content": []},
            ],
        }
    ]
    replacements: list[dict[str, Any]] = [
        {
            "id": "new",
            "type": "paragraph",
            "content": [{"type": "text", "text": "new text", "styles": {}}],
        },
        {"id": "extra", "type": "paragraph", "content": []},
    ]
    validate_blocks(source)
    validate_blocks(replacements)
    result = docs_proposals.apply_blocks(source, "intro", replacements, "replace")
    assert result == [
        {
            "id": "parent",
            "type": "paragraph",
            "content": [],
            "children": [
                {
                    "id": "intro",
                    "type": "paragraph",
                    "content": [{"type": "text", "text": "new text", "styles": {}}],
                },
                {"id": "extra", "type": "paragraph", "content": []},
                {"id": "next", "type": "paragraph", "content": [], "children": []},
            ],
        }
    ]
    assert source[0]["children"] == [
        {"id": "intro", "type": "paragraph", "content": []},
        {"id": "next", "type": "paragraph", "content": []},
    ]


def test_insert_keeps_the_target_and_adds_new_blocks_after_it():
    """Insertion preserves the original target before the proposed blocks."""
    from ge_api.services.docs_content import validate_blocks

    source: list[dict[str, Any]] = [
        {
            "id": "intro",
            "type": "paragraph",
            "props": {"textAlignment": "center"},
            "content": [{"type": "text", "text": "Original", "styles": {}}],
        },
        {"id": "next", "type": "paragraph", "content": []},
    ]
    additions: list[dict[str, Any]] = [
        {"id": "added", "type": "paragraph", "content": []}
    ]
    validate_blocks(source)
    validate_blocks(additions)
    result = docs_proposals.apply_blocks(source, "intro", additions, "insert")
    assert [block["id"] for block in result] == ["intro", "added", "next"]
    assert result[0] == {
        "id": "intro",
        "type": "paragraph",
        "props": {"textAlignment": "center"},
        "content": [{"type": "text", "text": "Original", "styles": {}}],
    }


def test_proposal_snapshot_keeps_existing_target_binding():
    """Replacing text preserves a help target bound to the original block ID."""
    revision = namespace(
        slug="guide",
        title="Guide",
        parent_id=None,
        position=0,
        blocks='[{"id":"intro","type":"paragraph","content":[{"type":"text","text":"Old","styles":{}}]}]',
        targets='[{"key":"help","block_id":"intro"}]',
        source_refs='["source"]',
    )
    replacement = [
        {
            "id": "new",
            "type": "paragraph",
            "content": [{"type": "text", "text": "New", "styles": {}}],
        }
    ]
    result = docs_proposals.block_proposal_snapshot(
        revision, "intro", replacement, "replace"
    )
    assert result.blocks[0]["id"] == "intro"
    assert result.blocks[0]["content"][0]["text"] == "New"
    assert result.targets[0].key == "help" and result.targets[0].block_id == "intro"
    assert result.source_refs == ["source"]


@pytest.mark.parametrize("action", ["accept", "reject"])
async def test_a_reader_cannot_decide_a_proposal(action):
    """A non-operator cannot accept or reject a documentation proposal."""
    session = namespace(execute=AsyncMock(), get=AsyncMock(), commit=AsyncMock())
    principal = namespace(is_admin=False)
    decide = getattr(docs_proposals, f"{action}_proposal")
    with pytest.raises(HTTPException) as caught:
        await decide(
            session,
            principal,
            uuid4(),
            namespace(reason="reason", expected_revision_id=None),
        )
    assert caught.value.status_code == 403
    session.execute.assert_not_awaited()
    session.get.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("action", ["accept", "reject"])
@pytest.mark.parametrize(
    ("row", "status"),
    [
        (None, 404),
        (proposal(status="accepted"), 409),
        (proposal(status="rejected"), 409),
    ],
)
async def test_decisions_refuse_missing_or_already_handled_proposals(
    action, row, status
):
    """Only an existing pending proposal can receive an operator decision."""
    session = namespace(
        execute=AsyncMock(), get=AsyncMock(return_value=row), commit=AsyncMock()
    )
    principal = namespace(is_admin=True)
    decide = getattr(docs_proposals, f"{action}_proposal")
    with pytest.raises(HTTPException) as caught:
        await decide(
            session,
            principal,
            uuid4(),
            namespace(reason="reason", expected_revision_id=None),
        )
    assert caught.value.status_code == status
    session.commit.assert_not_awaited()


async def test_rejection_records_trimmed_reason_and_operator():
    """A rejection records its decision without creating a document revision."""
    row = proposal()
    principal = namespace(is_admin=True, user_id="operator", display_name="Operator")
    session = namespace(
        execute=AsyncMock(), get=AsyncMock(return_value=row), commit=AsyncMock()
    )
    result = await docs_proposals.reject_proposal(
        session, principal, row.id, namespace(reason="  Needs evidence  ")
    )
    assert result["status"] == "rejected"
    assert result["decision_note"] == "Needs evidence"
    assert result["decided_by"] == "operator"
    assert result["decided_by_name"] == "Operator"
    assert result["accepted_revision_id"] is None
    session.commit.assert_awaited_once()


async def test_rejection_refuses_an_empty_reason_without_committing():
    """A blank rejection cannot become a persisted decision."""
    row = proposal()
    session = namespace(
        execute=AsyncMock(), get=AsyncMock(return_value=row), commit=AsyncMock()
    )
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.reject_proposal(
            session,
            namespace(is_admin=True),
            row.id,
            namespace(reason="  "),
        )
    assert caught.value.status_code == 422
    assert row.status == "pending"
    session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    ("is_admin", "expected_revision"), [(False, None), (True, "private-draft")]
)
async def test_proposal_listing_hides_private_accepted_revision_from_readers(
    is_admin, expected_revision
):
    """Readers never get a draft revision ID, while operators retain it."""
    row = proposal(accepted_revision_id="private-draft")
    result_rows = Mock(tuples=Mock(return_value=[(row.id, 1)]))
    session = namespace(
        scalar=AsyncMock(return_value=1),
        execute=AsyncMock(return_value=result_rows),
        scalars=AsyncMock(return_value=[row]),
    )
    result = await docs_proposals.proposals(
        session, namespace(is_admin=is_admin), None, None, 10, 0
    )
    assert result["total"] == 1
    assert result["items"][0]["accepted_revision_id"] == expected_revision
    assert result["items"][0]["id"] == row.id


async def test_accepting_a_stale_proposal_does_not_commit():
    """An operator cannot apply a proposal based on an older draft."""
    page_id, current_id, old_id = uuid4(), uuid4(), uuid4()
    row = proposal(page_id=page_id, base_revision_id=old_id)
    page = namespace(id=page_id, revision_id=current_id)
    previous = namespace(id=current_id)
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, previous)))]
        ),
        get=AsyncMock(return_value=row),
        commit=AsyncMock(),
    )
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.accept_proposal(
            session,
            namespace(is_admin=True),
            row.id,
            namespace(expected_revision_id=current_id),
        )
    assert caught.value.status_code == 409
    assert "earlier text" in caught.value.detail
    assert row.status == "pending"
    session.commit.assert_not_awaited()


async def test_new_page_proposal_rejects_a_draft_base():
    """A new-page proposal cannot be accepted with an existing draft revision."""
    row = proposal(kind="new_page", slug="new-guide", title="New guide")
    session = namespace(
        execute=AsyncMock(),
        get=AsyncMock(return_value=row),
        add=Mock(),
        commit=AsyncMock(),
    )
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.accept_proposal(
            session,
            namespace(is_admin=True),
            row.id,
            namespace(expected_revision_id=uuid4()),
        )
    assert caught.value.status_code == 422
    assert row.status == "pending"
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


async def test_block_proposal_requires_the_current_draft_revision():
    """Accepting a block proposal requires an explicit expected revision."""
    page_id, current_id = uuid4(), uuid4()
    row = proposal(page_id=page_id, base_revision_id=current_id)
    page = namespace(id=page_id, revision_id=current_id)
    revision = namespace(id=current_id)
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, revision)))]
        ),
        get=AsyncMock(return_value=row),
        commit=AsyncMock(),
    )
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.accept_proposal(
            session,
            namespace(is_admin=True),
            row.id,
            namespace(expected_revision_id=None),
        )
    assert caught.value.status_code == 422
    assert "expected_revision_id" in caught.value.detail
    session.commit.assert_not_awaited()


def public_media_inputs(monkeypatch, published: bool):
    """Build a public proposal and fake session with actual published-page blocks."""
    import json

    from ge_api.services.docs_content import ProposalIn

    model = docs_proposals.DocProposal

    class ProposalTable:
        """Retain model columns while constructing a lightweight proposal fake."""

        def __getattr__(self, name):
            """Expose the real SQL expression for the requested model attribute."""
            return getattr(model, name)

        def __call__(self, **values):
            """Represent a newly saved proposal without constructing a database row."""
            return proposal(**values)

    monkeypatch.setattr(docs_proposals, "DocProposal", ProposalTable())
    first, second = "a" * 64, "b" * 64
    blocks = [
        {
            "id": "one",
            "type": "image",
            "props": {"url": f"/api/ge/docs/images/{first}"},
        },
        {
            "id": "two",
            "type": "image",
            "props": {"url": f"/api/ge/docs/images/{second}"},
        },
    ]
    visible = blocks if published else blocks[:1]
    batch = Mock(
        scalars=Mock(return_value=Mock(all=Mock(return_value=[json.dumps(visible)])))
    )
    empty = Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=[]))))
    operations = (
        [None, None, batch, None] if published else [None, None, batch, empty, None]
    )
    session = namespace(
        execute=AsyncMock(side_effect=operations),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=[first, second]),
        add=Mock(),
        commit=AsyncMock(),
    )
    principal = namespace(is_admin=False, user_id="reader", display_name="Reader")
    body = ProposalIn(kind="new_page", title="Guide", slug="guide", blocks=blocks)
    return session, principal, body


async def test_public_proposal_rejects_any_unpublished_image(monkeypatch):
    """An uploaded but unpublished image cannot be exposed by a public suggestion."""
    session, principal, body = public_media_inputs(monkeypatch, published=False)
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.add_proposal(session, principal, body, "published")
    assert caught.value.status_code == 422
    assert "only published images and videos" in caught.value.detail
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


async def test_public_proposal_accepts_when_every_image_is_published(monkeypatch):
    """A suggestion can use uploaded images already visible on published pages."""
    session, principal, body = public_media_inputs(monkeypatch, published=True)
    result = await docs_proposals.add_proposal(session, principal, body, "published")
    assert result["status"] == "pending"
    assert result["author_id"] == "reader"
    assert result["blocks"] == body.blocks
    session.add.assert_called_once()
    assert session.add.call_args.args[0].public is True
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("is_admin", [False, True])
async def test_proposal_listing_filters_nonoperators_to_public_rows(is_admin):
    """Both count and candidates apply the public guard only to readers."""
    from docs_unit_support import has_predicate

    from ge_api.db.tables.docs import DocProposal

    candidates = Mock(tuples=Mock(return_value=[]))
    session = namespace(
        scalar=AsyncMock(return_value=0),
        execute=AsyncMock(return_value=candidates),
        scalars=AsyncMock(),
    )
    result = await docs_proposals.proposals(
        session, namespace(is_admin=is_admin), None, None, 10, 0
    )
    assert result["items"] == [] and result["total"] == 0
    predicate = DocProposal.public.is_(True)
    assert has_predicate(session.scalar.await_args.args[0], predicate) is (not is_admin)
    assert has_predicate(session.execute.await_args.args[0], predicate) is (
        not is_admin
    )
    session.scalars.assert_not_awaited()


async def test_accept_new_page_creates_a_private_draft_and_records_decision(
    monkeypatch,
):
    """An accepted new page advances a draft and records who accepted it."""
    import json
    from datetime import UTC, datetime

    from ge_api.services import docs_pages
    from ge_api.services.docs_content import AcceptIn

    page_id, revision_id = uuid4(), uuid4()
    page = namespace(id=page_id, revision_id=None, published_revision_id=None)
    row = proposal(
        kind="new_page",
        page_id=None,
        base_revision_id=None,
        target_block_id=None,
        slug="new-guide",
        title="New guide",
        blocks=json.dumps([{"id": "intro", "type": "paragraph", "content": []}]),
    )

    def construct_page():
        """Supply a page without constructing an ORM row."""
        return page

    monkeypatch.setattr(docs_proposals, "DocPage", construct_page)

    def construct_revision(**values):
        """Supply generated fields without constructing an ORM row."""
        return namespace(
            id=revision_id, created_at=datetime(2026, 12, 3, tzinfo=UTC), **values
        )

    async def no_historical_owner(_statement):
        """Let the real validation finish before swapping only row construction."""
        monkeypatch.setattr(docs_pages, "DocRevision", construct_revision)
        return None

    session = namespace(
        execute=AsyncMock(),
        get=AsyncMock(return_value=row),
        add=Mock(),
        flush=AsyncMock(),
        scalars=AsyncMock(return_value=[]),
        scalar=AsyncMock(side_effect=no_historical_owner),
        commit=AsyncMock(),
    )
    principal = namespace(is_admin=True, user_id="operator", display_name="Operator")
    result = await docs_proposals.accept_proposal(
        session, principal, row.id, AcceptIn()
    )
    assert result["slug"] == "new-guide" and result["revision_id"] == revision_id
    assert page.revision_id == revision_id and page.published_revision_id is None
    assert row.status == "accepted" and row.accepted_revision_id == revision_id
    assert row.decided_by == "operator" and row.decided_by_name == "Operator"
    assert result["decided_at"] is not None
    assert session.add.call_count == 2
    session.commit.assert_awaited_once()


async def test_published_media_lookup_joins_the_current_published_revision(monkeypatch):
    """The media lookup selects only each page's current published revision."""
    from sqlalchemy.sql.selectable import Join, Select

    from ge_api.db.tables.docs import DocPage, DocRevision
    from ge_api.services import docs_pages

    compile_select = Select.compile
    statements = []

    def capture_compile(statement, *args, **kwargs):
        """Capture the completed select as it is compiled into a cursor."""
        statements.append(statement)
        return compile_select(statement, *args, **kwargs)

    monkeypatch.setattr(Select, "compile", capture_compile)
    session = namespace(
        execute=AsyncMock(
            side_effect=[
                None,
                Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=[])))),
                None,
            ]
        )
    )
    assert await docs_pages.published_media_digests(session, {"a" * 64}) == set()
    join = statements[0].get_final_froms()[0]
    assert isinstance(join, Join)
    assert join.onclause.compare(DocPage.published_revision_id == DocRevision.id)


@pytest.mark.parametrize("stale", [False, True])
async def test_submit_existing_page_proposal_checks_base_and_saves_snapshot(
    monkeypatch, stale
):
    """A reader can suggest against the live base, but not a stale revision."""
    import json
    from datetime import UTC, datetime

    from ge_api.services.docs_content import ProposalIn

    page_id, live_id, old_id = uuid4(), uuid4(), uuid4()
    blocks = [
        {
            "id": "intro",
            "type": "paragraph",
            "content": [{"type": "text", "text": "Old", "styles": {}}],
        }
    ]
    replacement = [
        {
            "id": "new",
            "type": "paragraph",
            "content": [{"type": "text", "text": "New", "styles": {}}],
        }
    ]
    page = namespace(id=page_id, published_revision_id=live_id)
    revision = namespace(
        id=live_id,
        page_id=page_id,
        slug="guide",
        title="Guide",
        parent_id=None,
        position=0,
        blocks=json.dumps(blocks),
        targets="[]",
        source_refs="[]",
    )
    body = ProposalIn(
        kind="replace",
        page_id=page_id,
        base_revision_id=old_id if stale else live_id,
        target_block_id="intro",
        blocks=replacement,
    )
    model = docs_proposals.DocProposal

    class ProposalTable:
        """Keep query columns while replacing only ORM row construction."""

        def __getattr__(self, name):
            """Expose the actual model's SQL expressions."""
            return getattr(model, name)

        def __call__(self, **values):
            """Provide generated fields on a lightweight persisted record."""
            return proposal(
                id=uuid4(), created_at=datetime(2026, 12, 3, tzinfo=UTC), **values
            )

    monkeypatch.setattr(docs_proposals, "DocProposal", ProposalTable())
    session = namespace(
        execute=AsyncMock(
            side_effect=[None, Mock(first=Mock(return_value=(page, revision)))]
        ),
        scalar=AsyncMock(return_value=0),
        get=AsyncMock(return_value=revision),
        add=Mock(),
        commit=AsyncMock(),
    )
    principal = namespace(is_admin=False, user_id="reader", display_name="Reader")
    if stale:
        with pytest.raises(HTTPException) as caught:
            await docs_proposals.add_proposal(session, principal, body, "published")
        assert caught.value.status_code == 409
        session.get.assert_not_awaited()
        session.add.assert_not_called()
        session.commit.assert_not_awaited()
    else:
        result = await docs_proposals.add_proposal(
            session, principal, body, "published"
        )
        assert result["page_id"] == page_id and result["base_revision_id"] == live_id
        assert result["target_block_id"] == "intro" and result["blocks"] == replacement
        assert session.add.call_args.args[0].public is True
        session.commit.assert_awaited_once()
