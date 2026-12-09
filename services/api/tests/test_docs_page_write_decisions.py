"""Documentation page writes and publication, over rows a fake session stores."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from docs_unit_support import (
    PAGE,
    REVISION,
    DocsSession,
    image_block,
    namespace,
    recording_lock,
    stored_page,
    stored_revision,
    text_block,
)
from fastapi import HTTPException

from ge_api.db.tables.docs import DocImage, DocPage, DocPublication, DocRevision
from ge_api.services import docs_pages
from ge_api.services.docs_content import Expected, PageEdit, PageIn, RestoreIn

OTHER_PAGE = UUID("00000000-0000-0000-0000-000000000002")
OLDER = UUID("00000000-0000-0000-0000-000000000004")
DRAFT = UUID("00000000-0000-0000-0000-000000000005")
HELD = UUID("00000000-0000-0000-0000-000000000007")
OPERATOR = namespace(is_admin=True, user_id="u-1", display_name="Operator")
READER = namespace(is_admin=False, user_id="u-2", display_name="Reader")


def page_body(**changes: object) -> PageIn:
    """A complete page snapshot with one text block."""
    values = {
        "slug": "guide",
        "title": "Guide",
        "parent_id": None,
        "position": 0,
        "blocks": [text_block()],
        "targets": [{"key": "help", "block_id": None}],
        "source_refs": [],
    }
    return PageIn.model_validate(values | changes)


def page_edit(expected: UUID, **changes: object) -> PageEdit:
    """A replacement snapshot guarded by the draft it was made from."""
    body = page_body(**changes)
    return PageEdit.model_validate(
        body.model_dump() | {"expected_revision_id": expected}
    )


def cursor_statements(session: Any) -> tuple[list[str], list[str], list[str]]:
    """The DECLARE, FETCH and CLOSE statements a session's cursor was sent."""
    texts = [
        statement.text for statement in session.executed if hasattr(statement, "text")
    ]
    return (
        [text for text in texts if text.startswith("DECLARE")],
        [text for text in texts if text.startswith("FETCH")],
        [text for text in texts if text.startswith("CLOSE")],
    )


def added_revisions(session: Any) -> list[Any]:
    """The revision rows a session would insert."""
    return [row for row in session.added if isinstance(row, DocRevision)]


def added_publications(session: Any) -> list[Any]:
    """The publication records a session would insert."""
    return [row for row in session.added if isinstance(row, DocPublication)]


async def test_create_page_locks_the_domain_first_and_saves_a_private_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new page is locked, validated and saved as a draft nothing publishes."""
    lock = recording_lock(monkeypatch, docs_pages)
    session = DocsSession()
    result = await docs_pages.create_page(session, OPERATOR, page_body())

    (revision,) = added_revisions(session)
    (page,) = [row for row in session.added if isinstance(row, DocPage)]
    assert lock.await_args.args == (session,)
    assert session.events[0] == "lock"
    events = session.events
    assert events.index("add:DocPage") < events.index("add:DocRevision")
    assert events.index("flush") < events.index("add:DocRevision")
    assert page.published_revision_id is None
    assert page.revision_id == revision.id == result["revision_id"]
    assert result["slug"] == "guide" and result["blocks"] == [text_block()]
    assert "source_refs" in result
    assert json.loads(revision.targets) == [{"key": "help", "block_id": None}]
    assert revision.created_by == "u-1" and revision.title == "Guide"
    assert revision.search_text == "Guide\nhello"
    assert session.commits == 1


async def test_create_page_refuses_a_reader_before_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creating documentation is an operator action, so a reader never locks."""
    lock = recording_lock(monkeypatch, docs_pages)
    session = DocsSession()
    with pytest.raises(HTTPException) as caught:
        await docs_pages.create_page(session, READER, page_body())
    assert caught.value.status_code == 403
    assert lock.await_count == 0
    assert session.executed == [] and session.added == []


async def test_edit_page_advances_the_expected_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked edit moves only its own page's draft to a fresh revision and commits."""
    lock = recording_lock(monkeypatch, docs_pages)
    other = stored_revision(HELD, page_id=OTHER_PAGE, slug="other")
    draft = stored_revision()
    page = stored_page(revision=draft)
    session = DocsSession(stored_page(OTHER_PAGE, revision=other), other, page, draft)
    result = await docs_pages.edit_page(
        session, OPERATOR, PAGE, page_edit(REVISION, title="Second")
    )

    (revision,) = added_revisions(session)
    assert lock.await_args.args == (session,)
    assert session.events[0] == "lock"
    assert session.events.index("execute") < session.events.index("add:DocRevision")
    assert page.revision_id == revision.id != REVISION
    assert revision.title == "Second" and result["title"] == "Second"
    assert result["revision_id"] == revision.id
    assert session.commits == 1


async def test_edit_page_refuses_a_stale_draft_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edit made against an older draft fails after the lock and its page read."""
    lock = recording_lock(monkeypatch, docs_pages)
    draft = stored_revision()
    session = DocsSession(stored_page(revision=draft), draft)
    with pytest.raises(HTTPException) as caught:
        await docs_pages.edit_page(session, OPERATOR, PAGE, page_edit(OLDER))

    assert caught.value.status_code == 409
    assert "draft changed" in caught.value.detail
    assert lock.await_args.args == (session,)
    assert session.events[0] == "lock"
    assert "execute" in session.events
    assert not [event for event in session.events if event.startswith("add:")]
    assert session.added == [] and session.commits == 0


async def test_edit_page_refuses_a_reader_before_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader cannot advance a draft, and the refusal precedes the lock."""
    lock = recording_lock(monkeypatch, docs_pages)
    session = DocsSession(stored_page(revision=stored_revision()))
    with pytest.raises(HTTPException) as caught:
        await docs_pages.edit_page(session, READER, PAGE, page_edit(REVISION))
    assert caught.value.status_code == 403
    assert lock.await_count == 0 and session.executed == []


async def test_publish_page_records_who_published_the_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publishing points the page at its draft and records the operator once."""
    lock = recording_lock(monkeypatch, docs_pages)
    draft = stored_revision()
    page = stored_page(revision=draft)
    session = DocsSession(page, draft)
    result = await docs_pages.publish_page(
        session, OPERATOR, PAGE, Expected(expected_revision_id=REVISION)
    )

    (publication,) = added_publications(session)
    assert lock.await_args.args == (session,)
    assert page.published_revision_id == REVISION
    assert publication.revision_id == REVISION
    assert publication.created_by == OPERATOR.user_id
    assert "get:DocPublication" in session.events
    assert result["revision_id"] == REVISION
    assert session.commits == 1


async def test_publish_page_keeps_an_existing_publication_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision already recorded as published is not recorded a second time."""
    lock = recording_lock(monkeypatch, docs_pages)
    draft = stored_revision()
    publication = DocPublication(revision_id=REVISION, created_by="u-0")
    session = DocsSession(stored_page(revision=draft), draft, publication)
    await docs_pages.publish_page(
        session, OPERATOR, PAGE, Expected(expected_revision_id=REVISION)
    )

    assert added_publications(session) == []
    assert lock.await_args.args == (session,)
    assert session.events[0] == "lock"
    assert session.commits == 1


async def test_publishing_a_key_retires_it_from_another_published_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key the holder's draft gave up leaves its live copy, and its draft stays."""
    recording_lock(monkeypatch, docs_pages)
    holding = stored_revision(
        HELD, page_id=OTHER_PAGE, slug="other", targets=("help", "keep")
    )
    given_up = stored_revision(
        DRAFT, page_id=OTHER_PAGE, slug="other", targets=("keep",)
    )
    holder = stored_page(OTHER_PAGE, revision=given_up, published=holding)
    live = stored_revision(targets=("help",))
    page = stored_page(revision=live)
    session = DocsSession(
        page,
        holder,
        live,
        holding,
        given_up,
        DocPublication(revision_id=holding.id, created_by="u-0"),
    )
    await docs_pages.publish_page(
        session, OPERATOR, PAGE, Expected(expected_revision_id=REVISION)
    )

    (retired,) = added_revisions(session)
    assert retired.page_id == OTHER_PAGE
    assert json.loads(retired.targets) == [{"key": "keep", "block_id": None}]
    assert holder.published_revision_id == retired.id
    assert holder.revision_id == DRAFT
    assert page.published_revision_id == REVISION
    published = {row.revision_id for row in added_publications(session)}
    assert published == {retired.id, REVISION}


async def test_publish_page_refuses_a_stale_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish based on an older draft leaves the published pointer alone."""
    recording_lock(monkeypatch, docs_pages)
    draft = stored_revision()
    page = stored_page(revision=draft)
    session = DocsSession(page, draft)
    with pytest.raises(HTTPException) as caught:
        await docs_pages.publish_page(
            session, OPERATOR, PAGE, Expected(expected_revision_id=OLDER)
        )
    assert caught.value.status_code == 409
    assert session.events[0] == "lock"
    assert page.published_revision_id is None
    assert added_publications(session) == [] and session.commits == 0


async def test_retiring_a_key_the_live_revision_lacks_publishes_nothing() -> None:
    """A key the published revision no longer carries needs no replacement copy."""
    live = stored_revision(targets=("keep",))
    page = stored_page(revision=live, published=live)
    session = DocsSession(
        page, live, DocPublication(revision_id=live.id, created_by="u-0")
    )
    await docs_pages.retire_published_targets(session, OPERATOR, page, {"gone"})

    assert session.added == []
    assert "flush" not in session.events and session.commits == 0


async def test_retiring_a_key_keeps_a_newer_draft_where_it_is() -> None:
    """Retiring a key republishes the live revision without moving a newer draft."""
    live = stored_revision(targets=("help", "keep"))
    draft = stored_revision(DRAFT, title="Newer")
    page = stored_page(revision=draft, published=live)
    session = DocsSession(
        page, live, draft, DocPublication(revision_id=live.id, created_by="u-0")
    )
    await docs_pages.retire_published_targets(session, OPERATOR, page, {"help"})

    (retired,) = added_revisions(session)
    assert page.revision_id == DRAFT
    assert page.published_revision_id == retired.id != REVISION
    assert json.loads(retired.targets) == [{"key": "keep", "block_id": None}]
    assert json.loads(retired.blocks) == json.loads(live.blocks)


async def test_history_reads_only_the_pages_own_revisions() -> None:
    """Private history counts and renders this page's revisions with their sources."""
    first = stored_revision(OLDER, source_refs=("first.md",))
    latest = stored_revision(REVISION, source_refs=("second.md",))
    elsewhere = stored_revision(
        DRAFT, page_id=OTHER_PAGE, slug="other", source_refs=("other.md",)
    )
    page = stored_page(revision=latest)
    session = DocsSession(page, first, latest, elsewhere)
    result = await docs_pages.history(session, OPERATOR, PAGE, 5, 0)

    assert result["total"] == 2
    assert {item["id"] for item in result["items"]} == {OLDER, REVISION}
    assert {item["source_refs"][0] for item in result["items"]} == {
        "first.md",
        "second.md",
    }
    assert result["limit"] == 5 and result["offset"] == 0


async def test_history_refuses_a_reader_before_any_read() -> None:
    """Revision history is private metadata, so a reader never reaches the table."""
    session = DocsSession(stored_page(revision=stored_revision()))
    with pytest.raises(HTTPException) as caught:
        await docs_pages.history(session, READER, PAGE, 5, 0)
    assert caught.value.status_code == 403
    assert session.executed == []


async def test_restore_copies_a_historical_revision_into_a_new_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring an older snapshot writes it as a fresh draft and keeps it private."""
    lock = recording_lock(monkeypatch, docs_pages)
    historical = stored_revision(
        OLDER, slug="then", title="Then", blocks=[text_block("a", "older text")]
    )
    current = stored_revision(REVISION)
    page = stored_page(revision=current)
    session = DocsSession(page, historical, current)
    result = await docs_pages.restore(
        session,
        OPERATOR,
        PAGE,
        RestoreIn(revision_id=OLDER, expected_revision_id=REVISION),
    )

    (restored,) = added_revisions(session)
    assert lock.await_args.args == (session,)
    assert session.events[:3] == ["get:DocRevision", "lock", "execute"]
    assert restored.slug == "then" and restored.title == "Then"
    assert json.loads(restored.blocks) == [text_block("a", "older text")]
    assert page.revision_id == restored.id
    assert page.published_revision_id is None
    assert result["revision_id"] == restored.id
    assert session.commits == 1


async def test_published_media_digests_stops_once_every_digest_is_found() -> None:
    """One cursor page holding every digest ends the scan before another fetch."""
    found = {"a" * 64, "b" * 64}
    session = DocsSession(
        fetches=[[json.dumps([image_block("a" * 64), image_block("b" * 64, "two")])]]
    )
    result = await docs_pages.published_media_digests(session, found)

    assert result == found
    assert sorted(session.parameters.values()) == sorted(found)
    declares, fetches, closes = cursor_statements(session)
    declare = declares[0]
    assert declare.startswith(
        "DECLARE ge_docs_image_candidates NO SCROLL CURSOR FOR "
        "SELECT doc_revisions.blocks"
    )
    assert "JOIN doc_pages ON doc_pages.published_revision_id = doc_revisions.id" in (
        declare
    )
    assert declare.count("LIKE") == 2
    assert ":blocks_1" in declare and ":blocks_2" in declare
    assert fetches == ["FETCH FORWARD 8 FROM ge_docs_image_candidates"]
    assert closes == ["CLOSE ge_docs_image_candidates"]


async def test_published_media_digests_returns_the_digests_it_found() -> None:
    """A scan that fetches nothing more returns the digests it saw, not the wanted."""
    session = DocsSession(fetches=[[json.dumps([image_block("a" * 64)])], []])
    result = await docs_pages.published_media_digests(session, {"a" * 64, "b" * 64})

    assert result == {"a" * 64}
    _, fetches, closes = cursor_statements(session)
    assert fetches == ["FETCH FORWARD 8 FROM ge_docs_image_candidates"] * 2
    assert len(closes) == 1


async def test_a_failed_cursor_close_is_raised() -> None:
    """A close that fails after a complete scan is the error the caller sees."""
    session = DocsSession(
        fetches=[[json.dumps([image_block("a" * 64)])]],
        close_error=RuntimeError("close failed"),
    )
    with pytest.raises(RuntimeError, match="close failed"):
        await docs_pages.published_media_digests(session, {"a" * 64})
    assert len(cursor_statements(session)[2]) == 1


async def test_a_failed_close_does_not_hide_a_failed_scan() -> None:
    """The scan's own error survives a close that also fails."""
    session = DocsSession(
        fetch_error=RuntimeError("fetch failed"),
        close_error=RuntimeError("close failed"),
    )
    with pytest.raises(RuntimeError, match="fetch failed"):
        await docs_pages.published_media_digests(session, {"a" * 64})
    assert len(cursor_statements(session)[2]) == 1


async def test_the_write_lock_serializes_on_the_documentation_key() -> None:
    """Every documentation write takes the domain's own advisory transaction lock."""
    session = DocsSession()
    await docs_pages.write_lock(session)

    (statement,) = session.executed
    assert statement.text == ("SELECT pg_advisory_xact_lock(hashtext('ge.docs'))")


async def test_create_page_saves_an_image_that_was_uploaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft may reference an uploaded asset, which the save keeps in its blocks."""
    recording_lock(monkeypatch, docs_pages)
    digest = "c" * 64
    session = DocsSession(DocImage(sha256="d" * 64), DocImage(sha256=digest))
    body = page_body(blocks=[image_block(digest)])
    result = await docs_pages.create_page(session, OPERATOR, body)

    (revision,) = added_revisions(session)
    assert json.loads(revision.blocks) == [image_block(digest)]
    assert result["blocks"] == [image_block(digest)]
    assert session.commits == 1


@pytest.mark.parametrize(
    ("limit", "offset", "expected"),
    [(1, 0, [REVISION]), (1, 1, [OLDER]), (5, 0, [REVISION, OLDER])],
)
async def test_history_pages_by_its_order_and_window(
    limit: int, offset: int, expected: list[UUID]
) -> None:
    """History returns the newest revisions its order and window name."""
    older = stored_revision(OLDER, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    newer = stored_revision(REVISION, created_at=datetime(2026, 2, 1, tzinfo=UTC))
    page = stored_page(revision=newer)
    session = DocsSession(page, older, newer)
    result = await docs_pages.history(session, OPERATOR, PAGE, limit, offset)

    assert result["total"] == 2
    assert [item["id"] for item in result["items"]] == expected
    assert result["limit"] == limit and result["offset"] == offset


async def test_publishing_a_child_sees_the_copy_retirement_just_flushed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired parent copy is visible to the validation that follows it."""
    recording_lock(monkeypatch, docs_pages)
    holding = stored_revision(
        HELD, page_id=OTHER_PAGE, slug="other", targets=("help", "keep")
    )
    holder = stored_page(OTHER_PAGE, revision=holding, published=holding)
    child = stored_revision(targets=("help",), parent_id=OTHER_PAGE)
    page = stored_page(revision=child)
    session = DocsSession(
        page,
        holder,
        child,
        holding,
        DocPublication(revision_id=holding.id, created_by="u-0"),
    )
    await docs_pages.publish_page(
        session, OPERATOR, PAGE, Expected(expected_revision_id=REVISION)
    )

    (retired,) = added_revisions(session)
    assert retired.page_id == OTHER_PAGE
    assert json.loads(retired.targets) == [{"key": "keep", "block_id": None}]
    assert holder.published_revision_id == retired.id == holder.revision_id
    assert page.published_revision_id == REVISION
    assert session.commits == 1
