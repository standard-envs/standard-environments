"""Guide target migration and media behavior with input-aware doubles."""

import json
import operator
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from human_review_session_support import REVIEWER
from sqlalchemy.sql import visitors

from ge_api.services import docs_seed as seed


def _has_filter(statement, column, op, value):
    """Match a column comparison and its input value in a SQL expression."""
    return any(
        getattr(getattr(node, "left", None), "name", None) == column
        and getattr(node, "operator", None) is op
        and getattr(getattr(node, "right", None), "value", None) == value
        for node in visitors.iterate(statement)
    )


async def test_claim_targets_skips_occupied_and_historical_keys(monkeypatch):
    """Only a free, never-owned retired target moves, without a missing anchor."""
    page_id = uuid4()
    page = object()
    draft = SimpleNamespace(
        blocks="[]",
        targets="[]",
        slug="guide",
        title="Guide",
        parent_id=None,
        position=0,
        source_refs="[]",
    )
    entry = {
        "targets": [
            {"key": "free", "block_id": "removed"},
            {"key": "occupied", "block_id": None},
            {"key": "history", "block_id": None},
        ]
    }
    occupied = {"occupied"}

    async def scalars(statement):
        """Return history only when selecting this page's revisions."""
        assert _has_filter(statement, "page_id", operator.eq, page_id)
        assert list(statement.selected_columns)[0].name == "targets"
        return [json.dumps([{"key": "history", "block_id": None}])]

    session = SimpleNamespace(scalars=AsyncMock(side_effect=scalars))

    async def page_revision(received_session, received_page, view):
        """Read this page's draft only."""
        assert (received_session, received_page, view) == (session, page_id, "draft")
        return page, draft

    lookup = AsyncMock(side_effect=page_revision)
    append = AsyncMock()
    monkeypatch.setattr(seed.docs_pages, "page_revision", lookup)
    monkeypatch.setattr(seed.docs_pages, "append_revision", append)
    await seed._claim_retired_targets(
        session, REVIEWER, page_id, entry, {"free", "occupied", "history"}, occupied
    )
    assert occupied == {"free", "occupied"}
    assert append.await_args is not None
    args = append.await_args.args
    assert (args[0], args[1], args[3]) == (session, page, REVIEWER)
    assert [(target.key, target.block_id) for target in args[2].targets] == [
        ("free", None)
    ]
    lookup.assert_awaited_once_with(session, page_id, "draft")
    append.assert_awaited_once()


async def test_claim_new_task_targets_preserves_existing_block_anchor(monkeypatch):
    """A qualifying task guide gains its new keys without dropping its old target."""
    page_id = uuid4()
    page = object()
    blocks = [{"id": "create-custom-benchmark", "type": "paragraph", "content": []}]
    draft = SimpleNamespace(
        blocks=json.dumps(blocks),
        targets=json.dumps(
            [{"key": "tasks-custom-benchmarks", "block_id": "create-custom-benchmark"}]
        ),
        slug="tasks",
        title="Tasks",
        parent_id=None,
        position=0,
        source_refs="[]",
    )
    entry = {
        "targets": [
            {"key": "tasks-create-benchmark", "block_id": "create-custom-benchmark"},
            {"key": "tasks-build-agent", "block_id": "removed"},
            {"key": "tasks-refinements", "block_id": "tasks-refinements"},
        ]
    }

    async def scalars(statement):
        """Return only this page's empty historical target list."""
        assert _has_filter(statement, "page_id", operator.eq, page_id)
        assert list(statement.selected_columns)[0].name == "targets"
        return ["[]"]

    session = SimpleNamespace(scalars=AsyncMock(side_effect=scalars))

    async def page_revision(received_session, received_page, view):
        """Read the requested page's current draft."""
        assert (received_session, received_page, view) == (session, page_id, "draft")
        return page, draft

    append = AsyncMock()
    monkeypatch.setattr(
        seed.docs_pages, "page_revision", AsyncMock(side_effect=page_revision)
    )
    monkeypatch.setattr(seed.docs_pages, "append_revision", append)
    occupied: set[str] = set()
    await seed._claim_retired_targets(
        session, REVIEWER, page_id, entry, set(), occupied
    )
    assert append.await_args is not None
    snapshot = append.await_args.args[2]
    assert [(target.key, target.block_id) for target in snapshot.targets] == [
        ("tasks-custom-benchmarks", "create-custom-benchmark"),
        ("tasks-create-benchmark", "create-custom-benchmark"),
        ("tasks-build-agent", None),
        ("tasks-refinements", None),
    ]
    assert occupied == {
        "tasks-create-benchmark",
        "tasks-build-agent",
        "tasks-refinements",
    }


async def test_claim_targets_does_not_append_when_nothing_is_claimable(monkeypatch):
    """A retired target that the page already owned is never attached again."""
    page_id = uuid4()
    page, draft = (
        object(),
        SimpleNamespace(
            blocks="[]",
            targets="[]",
            slug="guide",
            title="Guide",
            parent_id=None,
            position=0,
            source_refs="[]",
        ),
    )

    async def scalars(statement):
        """Return history only for this page."""
        assert _has_filter(statement, "page_id", operator.eq, page_id)
        assert list(statement.selected_columns)[0].name == "targets"
        return ['[{"key":"old","block_id":null}]']

    session = SimpleNamespace(scalars=AsyncMock(side_effect=scalars))

    async def page_revision(received_session, received_page, view):
        """Read only this page's draft."""
        assert (received_session, received_page, view) == (session, page_id, "draft")
        return page, draft

    append = AsyncMock()
    monkeypatch.setattr(
        seed.docs_pages, "page_revision", AsyncMock(side_effect=page_revision)
    )
    monkeypatch.setattr(seed.docs_pages, "append_revision", append)
    occupied: set[str] = set()
    await seed._claim_retired_targets(
        session,
        REVIEWER,
        page_id,
        {"targets": [{"key": "old", "block_id": None}]},
        {"old"},
        occupied,
    )
    append.assert_not_awaited()
    assert occupied == set()


async def test_retire_legacy_targets_respects_new_owners_and_published_history(
    monkeypatch,
):
    """Draft changes append once; a published-only target is still made claimable."""
    legacy_a, legacy_b, new_a, new_b = (uuid4() for _ in range(4))
    known = {"legacy-a": legacy_a, "legacy-b": legacy_b, "new-a": new_a, "new-b": new_b}
    source = [
        {"slug": "new-a", "targets": [{"key": "a"}]},
        {"slug": "new-b", "targets": [{"key": "b"}]},
        {"slug": "legacy-a", "targets": [{"key": "keep"}]},
    ]
    page_a = SimpleNamespace(published_revision_id=None)
    page_b = SimpleNamespace(published_revision_id=uuid4())
    draft_a, draft_b = object(), object()
    published_b = SimpleNamespace(targets=json.dumps([{"key": "b"}, {"key": "other"}]))
    snapshot = object()
    session = object()
    monkeypatch.setattr(
        seed.docs_pages,
        "LEGACY_SPLIT_SLUGS",
        {"legacy-a": {"a", "keep"}, "legacy-b": {"b"}, "missing": {"x"}},
    )

    async def page_revision(received_session, page_id, view):
        """Read the matching legacy draft or its published revision."""
        assert received_session is session
        choices = {
            (legacy_a, "draft"): (page_a, draft_a),
            (legacy_b, "draft"): (page_b, draft_b),
            (legacy_b, "published"): (page_b, published_b),
        }
        assert (page_id, view) in choices
        return choices[(page_id, view)]

    def stripped(revision, keys):
        """Only the first draft still holds its transferred target."""
        assert (revision, frozenset(keys)) in {
            (draft_a, frozenset({"a"})),
            (draft_b, frozenset({"b"})),
        }
        return snapshot if revision is draft_a else None

    from unittest.mock import Mock

    lookup, append = AsyncMock(side_effect=page_revision), AsyncMock()
    monkeypatch.setattr(seed.docs_pages, "page_revision", lookup)
    monkeypatch.setattr(
        seed.docs_pages, "stripped_snapshot", Mock(side_effect=stripped)
    )
    monkeypatch.setattr(seed.docs_pages, "append_revision", append)
    assert await seed._retire_legacy_split_targets(
        session, REVIEWER, known, source
    ) == {"a", "b"}
    append.assert_awaited_once_with(session, page_a, snapshot, REVIEWER)
    assert lookup.await_count == 3


async def test_release_targets_updates_draft_and_optional_published(
    monkeypatch,
):
    """Only non-guide pages are inspected and only published pages are retired."""
    from unittest.mock import Mock

    from sqlalchemy.sql import operators

    guide_id, a_id, b_id = uuid4(), uuid4(), uuid4()
    a = SimpleNamespace(id=a_id, revision_id=uuid4(), published_revision_id=uuid4())
    b = SimpleNamespace(id=b_id, revision_id=uuid4(), published_revision_id=None)
    draft_a, draft_b, snapshot = object(), object(), object()
    managed = {"key-a", "key-b"}

    async def scalars(statement):
        """Select draft-bearing pages except those managed by the guide files."""
        assert _has_filter(statement, "revision_id", operators.is_not, None)
        filters = [
            node
            for node in visitors.iterate(statement)
            if getattr(getattr(node, "left", None), "name", None) == "id"
            and getattr(node, "operator", None) is operators.not_in_op
        ]
        assert len(filters) == 1 and set(filters[0].right.value) == {guide_id}
        return [a, b]

    session = SimpleNamespace(scalars=AsyncMock(side_effect=scalars))

    async def page_revision(received_session, page_id, view):
        """Read the matching unmanaged page's draft."""
        assert (
            received_session is session and view == "draft" and page_id in {a_id, b_id}
        )
        return (a, draft_a) if page_id == a_id else (b, draft_b)

    def stripped(draft, keys):
        """Remove the managed keys only from the first draft."""
        assert draft in {draft_a, draft_b} and keys == managed
        return snapshot if draft is draft_a else None

    append, retire = AsyncMock(), AsyncMock()
    monkeypatch.setattr(
        seed.docs_pages, "page_revision", AsyncMock(side_effect=page_revision)
    )
    monkeypatch.setattr(
        seed.docs_pages, "stripped_snapshot", Mock(side_effect=stripped)
    )
    monkeypatch.setattr(seed.docs_pages, "append_revision", append)
    monkeypatch.setattr(seed.docs_pages, "retire_published_targets", retire)
    await seed._release_targets_outside_files(
        session, REVIEWER, managed, {guide_id}, True
    )
    append.assert_awaited_once_with(session, a, snapshot, REVIEWER)
    retire.assert_awaited_once_with(session, REVIEWER, a, managed)
    append.reset_mock()
    retire.reset_mock()
    await seed._release_targets_outside_files(
        session, REVIEWER, managed, {guide_id}, False
    )
    append.assert_awaited_once_with(session, a, snapshot, REVIEWER)
    retire.assert_not_awaited()


async def test_store_seed_media_skips_existing_and_uploads_each_missing_digest_once(
    tmp_path, monkeypatch
):
    """Nested duplicate blocks create one correctly typed, digest-checked media row."""
    import hashlib
    from unittest.mock import Mock

    from sqlalchemy.sql import operators

    payload = b"small image"
    missing = hashlib.sha256(payload).hexdigest()
    present = hashlib.sha256(b"already stored").hexdigest()
    path = tmp_path / f"{missing}.png"
    path.write_bytes(payload)
    (tmp_path / f"{present}.png").write_bytes(b"already stored")
    source = [
        {
            "blocks": [
                {
                    "id": "parent",
                    "type": "paragraph",
                    "children": [
                        {
                            "id": "one",
                            "type": "image",
                            "props": {"url": f"/api/ge/docs/images/{missing}"},
                        },
                        {
                            "id": "two",
                            "type": "image",
                            "props": {"url": f"/api/ge/docs/images/{present}"},
                        },
                        {
                            "id": "three",
                            "type": "image",
                            "props": {"url": f"/api/ge/docs/images/{missing}"},
                        },
                    ],
                }
            ]
        }
    ]
    monkeypatch.setattr(seed, "SEED_MEDIA", tmp_path)
    real = seed.DocImage
    factory = Mock(side_effect=lambda **fields: SimpleNamespace(**fields))
    factory.sha256 = real.sha256
    monkeypatch.setattr(seed, "DocImage", factory)

    async def scalars(statement):
        """Return the existing digest only when both requested hashes are selected."""
        filters = [
            node
            for node in visitors.iterate(statement)
            if getattr(getattr(node, "left", None), "name", None) == "sha256"
            and getattr(node, "operator", None) is operators.in_op
        ]
        assert len(filters) == 1 and set(filters[0].right.value) == {missing, present}
        assert list(statement.selected_columns)[0].name == "sha256"
        return [present]

    async def put_file(received_path, *, expected_digest, content_type):
        """Store the requested file only if its bytes match the digest and type."""
        assert received_path == path and received_path.read_bytes() == payload
        assert expected_digest == "sha256:" + hashlib.sha256(payload).hexdigest()
        assert content_type == "image/png"

    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=scalars), add=Mock(), flush=AsyncMock()
    )
    storage = SimpleNamespace(put_file=AsyncMock(side_effect=put_file))
    await seed.store_seed_media(session, storage, REVIEWER, source)
    storage.put_file.assert_awaited_once_with(
        path, expected_digest=f"sha256:{missing}", content_type="image/png"
    )
    assert factory.call_args.kwargs == {
        "sha256": missing,
        "content_type": "image/png",
        "size_bytes": len(payload),
        "created_by": REVIEWER.user_id,
    }
    session.add.assert_called_once()
    session.flush.assert_awaited_once()


async def test_store_seed_media_refuses_missing_or_unsupported_file_and_skips_no_media(
    tmp_path, monkeypatch
):
    """No media does no work; an absent or unsupported file reports its digest."""
    from unittest.mock import Mock

    import pytest
    from fastapi import HTTPException
    from sqlalchemy.sql import operators

    digest = "a" * 64
    source = [
        {
            "blocks": [
                {
                    "id": "image",
                    "type": "image",
                    "props": {"url": f"/api/ge/docs/images/{digest}"},
                }
            ]
        }
    ]
    monkeypatch.setattr(seed, "SEED_MEDIA", tmp_path)

    async def scalars(statement):
        """Return no existing row for the one requested digest."""
        filters = [
            node
            for node in visitors.iterate(statement)
            if getattr(getattr(node, "left", None), "name", None) == "sha256"
            and getattr(node, "operator", None) is operators.in_op
        ]
        assert len(filters) == 1 and set(filters[0].right.value) == {digest}
        return []

    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=scalars), add=Mock(), flush=AsyncMock()
    )
    storage = SimpleNamespace(put_file=AsyncMock())
    await seed.store_seed_media(session, storage, REVIEWER, [{"blocks": []}])
    session.scalars.assert_not_awaited()
    for unsupported in (False, True):
        if unsupported:
            (tmp_path / f"{digest}.txt").write_bytes(b"not media")
        with pytest.raises(HTTPException) as refused:
            await seed.store_seed_media(session, storage, REVIEWER, source)
        assert refused.value.status_code == 422 and digest in refused.value.detail
    storage.put_file.assert_not_awaited()
    session.add.assert_not_called()
    session.flush.assert_not_awaited()
