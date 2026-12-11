"""Unit checks for documentation proposal decisions and snapshots."""

from datetime import UTC, datetime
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
        blocks='[ {"id": "intro", "type": "paragraph", "content": []} ]',
        title=None,
        slug=None,
        parent_id=None,
        position=0,
        status="pending",
        author_id="author",
        author_name="Author",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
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


@pytest.mark.parametrize("is_admin", [False, True])
async def test_proposal_listing_hides_private_accepted_revision_from_readers(is_admin):
    """Readers never get a draft revision ID, while operators retain it."""
    accepted_revision = uuid4()
    row = proposal(status="accepted", accepted_revision_id=accepted_revision)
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
    assert result["items"][0]["accepted_revision_id"] == (
        accepted_revision if is_admin else None
    )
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


def fake_proposal_table(monkeypatch, row):
    """Keep model columns while using the supplied proposal constructor."""
    model = docs_proposals.DocProposal

    class ProposalTable:
        """Delegate SQL expressions and construct a lightweight record."""

        def __getattr__(self, name):
            """Expose the real SQL expression for the requested model attribute."""
            return getattr(model, name)

        def __call__(self, **values):
            """Construct the record from the submitted values."""
            return row(**values)

    monkeypatch.setattr(docs_proposals, "DocProposal", ProposalTable())


def public_media_inputs(monkeypatch, published: bool):
    """Build a public proposal and fake session with actual published-page blocks."""
    import json

    from ge_api.services.docs_content import ProposalIn

    fake_proposal_table(monkeypatch, proposal)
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
    assert join.onclause is not None
    assert join.onclause.compare(DocPage.published_revision_id == DocRevision.id)


@pytest.mark.parametrize("stale", [False, True])
async def test_submit_existing_page_proposal_checks_base_and_saves_snapshot(
    monkeypatch, stale
):
    """A reader can suggest against the live base, but not a stale revision."""
    import json
    from datetime import UTC, datetime
    from functools import partial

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
    fake_proposal_table(
        monkeypatch,
        partial(proposal, id=uuid4(), created_at=datetime(2026, 12, 3, tzinfo=UTC)),
    )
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


@pytest.mark.parametrize("problem", ["missing_target", "duplicate_block"])
async def test_submission_refuses_missing_targets_and_snapshot_conflicts(problem):
    """A proposal must address a real block and leave the complete snapshot valid."""
    from docs_unit_support import DocsSession, stored_page, stored_revision, text_block

    from ge_api.services.docs_content import ProposalIn

    revision = stored_revision(blocks=[text_block("a"), text_block("b")])
    page = stored_page(revision=revision, published=revision)
    session = DocsSession(page, revision)
    body = ProposalIn(
        page_id=page.id,
        base_revision_id=revision.id,
        kind="replace",
        target_block_id="missing" if problem == "missing_target" else "a",
        blocks=[text_block("new"), text_block("b")],
    )
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.add_proposal(
            session,
            namespace(is_admin=False, user_id="reader", display_name="Reader"),
            body,
        )
    assert caught.value.status_code == 422
    assert caught.value.detail == (
        "proposal target is not in the base revision"
        if problem == "missing_target"
        else "proposal conflicts with base blocks or contextual targets"
    )
    assert session.commits == 0 and not session.added


async def test_acceptance_refuses_conflicting_snapshot():
    """Accepting a stored proposal cannot create duplicate block IDs."""
    import json

    from docs_unit_support import DocsSession, stored_page, stored_revision, text_block

    from ge_api.db.tables.docs import DocProposal
    from ge_api.services.docs_content import AcceptIn

    revision = stored_revision(blocks=[text_block("a"), text_block("b")])
    page = stored_page(revision=revision, published=revision)
    row = DocProposal(
        id=uuid4(),
        page_id=page.id,
        base_revision_id=revision.id,
        kind="replace",
        target_block_id="a",
        blocks=json.dumps([text_block("new"), text_block("b")]),
        title=None,
        slug=None,
        parent_id=None,
        position=0,
        status="pending",
        public=True,
        author_id="reader",
        author_name="Reader",
        created_at=datetime(2026, 12, 3, tzinfo=UTC),
    )
    session = DocsSession(page, revision, row)
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.accept_proposal(
            session,
            namespace(is_admin=True),
            row.id,
            AcceptIn(expected_revision_id=revision.id),
        )
    assert caught.value.status_code == 409
    assert (
        caught.value.detail
        == "proposal conflicts with current block IDs or contextual targets"
    )
    assert row.status == "pending" and session.commits == 0 and not session.added


async def test_proposal_listing_filters_page_status_and_audience():
    """A reader sees pending public proposals on the requested published page."""
    from docs_unit_support import DocsSession, stored_page, stored_revision

    from ge_api.db.tables.docs import DocProposal

    revision = stored_revision()
    page = stored_page(revision=revision, published=revision)
    other_revision = stored_revision(uuid4(), page_id=uuid4())
    other_page = stored_page(
        other_revision.page_id, revision=other_revision, published=other_revision
    )

    def row(page_id, status, public):
        """Build a stored block proposal for the requested filter combination."""
        return DocProposal(
            id=uuid4(),
            page_id=page_id,
            base_revision_id=revision.id if page_id == page.id else other_revision.id,
            kind="replace",
            target_block_id="a",
            blocks='[{"id":"new","type":"paragraph","content":[]}]',
            title=None,
            slug=None,
            parent_id=None,
            position=0,
            status=status,
            public=public,
            decision_note="No" if status == "rejected" else None,
            author_id="reader",
            author_name="Reader",
            created_at=datetime(2026, 12, 3, tzinfo=UTC),
        )

    wanted = row(page.id, "pending", True)
    session = DocsSession(
        page,
        revision,
        other_page,
        other_revision,
        wanted,
        row(page.id, "rejected", True),
        row(page.id, "pending", False),
        row(other_page.id, "pending", True),
    )
    result = await docs_proposals.proposals(
        session, namespace(is_admin=False), page.id, "pending", 10, 0
    )
    assert result["total"] == 1
    assert [item["id"] for item in result["items"]] == [wanted.id]


@pytest.mark.parametrize("is_admin", [False, True])
async def test_new_page_slug_ownership_respects_visibility(is_admin):
    """Public aliases block all authors; private draft slugs block operators only."""
    from docs_unit_support import DocsSession, stored_page, stored_revision, text_block

    from ge_api.db.tables.docs import DocPublication
    from ge_api.services.docs_content import ProposalIn

    private = stored_revision(uuid4(), slug="private")
    private_page = stored_page(revision=private)
    public = stored_revision(uuid4(), page_id=uuid4(), slug="public")
    public_page = stored_page(public.page_id, revision=public, published=public)
    publication = DocPublication(
        revision_id=public.id,
        created_by="editor",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    principal = namespace(is_admin=is_admin, user_id="reader", display_name="Reader")
    for slug in ("public", "private"):
        session = DocsSession(private, private_page, public, public_page, publication)
        body = ProposalIn(
            kind="new_page", title="Guide", slug=slug, blocks=[text_block()]
        )
        if slug == "public" or is_admin:
            with pytest.raises(HTTPException) as caught:
                await docs_proposals.add_proposal(session, principal, body)
            assert caught.value.status_code == 409
            assert not session.added and session.commits == 0
        else:
            result = await docs_proposals.add_proposal(session, principal, body)
            assert result["slug"] == "private" and session.commits == 1
            assert session.added[0].public is True


@pytest.mark.parametrize("parent_public", [False, True])
async def test_operator_new_page_inherits_parent_visibility(parent_public):
    """A new suggestion inherits the parent page's visibility."""
    from docs_unit_support import DocsSession, stored_page, stored_revision, text_block

    from ge_api.services.docs_content import ProposalIn

    revision = stored_revision()
    page = stored_page(revision=revision, published=revision if parent_public else None)
    session = DocsSession(page, revision)
    body = ProposalIn(
        kind="new_page",
        title="Child",
        slug="child",
        parent_id=page.id,
        blocks=[text_block()],
    )
    result = await docs_proposals.add_proposal(
        session, namespace(is_admin=True, user_id="editor", display_name="Editor"), body
    )
    assert result["parent_id"] == page.id
    assert session.added[0].public is parent_public and session.commits == 1


async def test_proposal_listing_rejects_inaccessible_page():
    """A page-filtered listing requires the reader's published page to exist."""
    from docs_unit_support import DocsSession, stored_page, stored_revision

    revision = stored_revision()
    page = stored_page(revision=revision)
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.proposals(
            DocsSession(page, revision), namespace(is_admin=False), page.id, None, 10, 0
        )
    assert caught.value.status_code == 404


async def test_new_page_proposal_rejects_missing_parent():
    """A new suggestion cannot point to a parent that cannot be read."""
    from docs_unit_support import DocsSession, text_block

    from ge_api.services.docs_content import ProposalIn

    session = DocsSession()
    body = ProposalIn(
        kind="new_page",
        title="Child",
        slug="child",
        parent_id=uuid4(),
        blocks=[text_block()],
    )
    with pytest.raises(HTTPException) as caught:
        await docs_proposals.add_proposal(
            session,
            namespace(is_admin=True, user_id="editor", display_name="Editor"),
            body,
        )
    assert caught.value.status_code == 404
    assert not session.added and session.commits == 0
