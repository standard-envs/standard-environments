"""Importing, updating and publishing checked-in guides, over rows a fake session
stores."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from docs_unit_support import (
    PAGE,
    REVISION,
    DocsSession,
    namespace,
    stored_page,
    stored_revision,
    text_block,
)
from fastapi import HTTPException
from pydantic import ValidationError

from ge_api.db.tables.docs import DocPage, DocPublication, DocRevision
from ge_api.deps import get_current_user, get_object_storage, get_session
from ge_api.main import create_app
from ge_api.services import docs_seed
from ge_api.services.docs_content import PageIn

OTHER_PAGE = UUID(int=2)
OTHER, EARLIER = UUID(int=21), UUID(int=22)
OPERATOR = namespace(is_admin=True, user_id="u-1", display_name="Operator")
READER = namespace(is_admin=False, user_id="u-2", display_name="Reader")
#: The guides here name no media, so nothing reads or writes object storage.
STORAGE: Any = None


def guide(slug: str, *keys: str, **fields: Any) -> dict[str, Any]:
    """One guide file whose snapshot equals `stored_revision`'s, bar *fields*."""
    return {
        "slug": slug,
        "title": "Guide",
        "position": 0,
        "blocks": [text_block()],
        "targets": [{"key": key, "block_id": None} for key in keys],
        "source_refs": [],
    } | fields


def publication(revision: DocRevision) -> DocPublication:
    """The record that *revision* was once published."""
    return DocPublication(revision_id=revision.id, created_by="u-0")


def keys(revision: DocRevision) -> list[str]:
    """The help keys a stored revision holds."""
    return [target["key"] for target in json.loads(revision.targets)]


def pointed(session: DocsSession, revision_id: UUID | None) -> DocRevision:
    """The stored revision a page's draft or published pointer names."""
    rows = (row for row in session.stored if isinstance(row, DocRevision))
    (found,) = (row for row in rows if row.id == revision_id)
    return found


def added(session: DocsSession, model: type) -> list[Any]:
    """The rows of *model* the code inserted."""
    return [row for row in session.added if isinstance(row, model)]


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Sets the checked-in guide files an import or update reads."""

    def use(*guides: dict[str, Any]) -> None:
        """Read *guides* as the files."""
        monkeypatch.setattr(
            docs_seed, "load_seed_guides", lambda folders=(): list(guides)
        )

    return use


async def run(session: Any, write: str, principal: Any = OPERATOR) -> Any:
    """Import the guides, or update them with or without publishing."""
    if write == "import":
        return await docs_seed.import_guides(session, principal, STORAGE)
    return await docs_seed.update_guides(
        session, principal, STORAGE, publish=write == "publish"
    )


@pytest.mark.parametrize(
    ("path", "body"),
    [("/docs/seed", None), ("/docs/seed/update", {"publish": False})],
    ids=["import", "update"],
)
async def test_each_route_reads_the_folders_its_app_was_built_with(
    monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, Any] | None
) -> None:
    """A guide only the app's extra folder holds is created by both routes."""
    folder = Path("/guides")
    monkeypatch.setattr(
        docs_seed,
        "load_seed_guides",
        lambda folders=(): [guide(f"in{each}".replace("/", "-")) for each in folders],
    )
    app = create_app(guide_folders=(folder,))
    session = DocsSession()
    app.dependency_overrides |= {
        get_current_user: lambda: OPERATOR,
        get_session: lambda: session,
        get_object_storage: lambda: STORAGE,
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(path, json=body)

    assert response.status_code == 200, response.text
    assert [row.slug for row in added(session, DocRevision)] == ["in-guides"]


async def test_known_slugs_are_each_pages_draft_slug_and_once_published_slugs() -> None:
    """A slug only an abandoned draft had is free, and a retired page keeps its own."""
    draft = stored_revision(slug="now")
    was = stored_revision(EARLIER, slug="was")
    abandoned = stored_revision(UUID(int=23), slug="abandoned")
    gone = stored_revision(OTHER, page_id=OTHER_PAGE, slug="gone")
    session: Any = DocsSession(
        stored_page(revision=draft),
        stored_page(OTHER_PAGE),
        *(draft, was, abandoned, gone),
        *(publication(was), publication(gone)),
    )

    assert await docs_seed._known_slugs(session) == {
        "now": PAGE,
        "was": PAGE,
        "gone": OTHER_PAGE,
    }


async def test_draftless_pages_hold_no_draft_published_or_not() -> None:
    """An unpublished page with a draft is not a retired one."""
    session: Any = DocsSession(
        stored_page(revision=stored_revision()), stored_page(OTHER_PAGE)
    )

    assert await docs_seed._draftless_pages(session) == {OTHER_PAGE}


@pytest.mark.parametrize(
    "changed",
    [
        {"slug": "other"},
        {"title": "Other"},
        {"parent_id": OTHER_PAGE},
        {"position": 1},
        {"blocks": [text_block(text="other")]},
        {"targets": ("other",)},
        {"source_refs": ("other.py",)},
    ],
    ids=lambda changed: next(iter(changed)),
)
def test_a_draft_matches_its_file_only_when_the_whole_snapshot_does(
    changed: dict[str, Any],
) -> None:
    """One differing field of the stored draft is a change."""
    body = PageIn.model_validate(guide("guide", "help"))

    assert docs_seed._matches(stored_revision(targets=("help",)), body)
    assert not docs_seed._matches(
        stored_revision(**({"targets": ("help",)} | changed)), body
    )


@pytest.mark.parametrize("write", ["import", "update", "publish"])
async def test_a_reader_is_refused_before_any_statement(
    files: Callable[..., None], write: str
) -> None:
    """Only an operator reaches the lock."""
    files(guide("guide"))
    session = DocsSession()

    with pytest.raises(HTTPException) as caught:
        await run(session, write, READER)

    assert caught.value.status_code == 403
    assert session.executed == [] and session.added == []


@pytest.mark.parametrize("write", ["import", "update", "publish"])
async def test_a_guide_write_locks_the_documentation_domain_first(
    files: Callable[..., None], write: str
) -> None:
    """Nothing is read before the lock that keeps another writer out."""
    files(guide("guide"))
    session = DocsSession()

    await run(session, write)

    assert "pg_advisory_xact_lock" in session.executed[0].text
    assert session.commits == 1


@pytest.mark.parametrize("write", ["import", "update", "publish"])
async def test_two_guides_on_one_page_are_refused(
    files: Callable[..., None], write: str
) -> None:
    """A page whose draft and published slugs are both guides belongs to neither."""
    draft, was = stored_revision(slug="now"), stored_revision(EARLIER, slug="was")
    files(guide("now"), guide("was"))
    session = DocsSession(stored_page(revision=draft), draft, was, publication(was))

    with pytest.raises(HTTPException) as caught:
        await run(session, write)

    assert caught.value.status_code == 409
    assert session.added == [] and session.commits == 0


@pytest.mark.parametrize("write", ["import", "update", "publish"])
async def test_a_child_listed_before_its_parent_is_refused(
    files: Callable[..., None], write: str
) -> None:
    """A parent slug no page holds yet is a 422, and nothing is committed."""
    files(guide("child", parent_slug="parent"), guide("parent"))
    session = DocsSession()

    with pytest.raises(HTTPException) as caught:
        await run(session, write)

    assert caught.value.status_code == 422
    assert session.commits == 0


@pytest.mark.parametrize("write", ["import", "update", "publish"])
async def test_a_new_child_goes_under_the_parent_made_with_it(
    files: Callable[..., None], write: str
) -> None:
    """A parent the same run created is known to the guides after it."""
    files(guide("parent"), guide("child", parent_slug="parent"))
    session = DocsSession()

    await run(session, write)

    parent, child = added(session, DocRevision)
    assert (child.slug, child.parent_id) == ("child", parent.page_id)


@pytest.mark.parametrize("write", ["import", "update", "publish"])
async def test_an_invalid_guide_commits_none_of_the_batch(
    files: Callable[..., None], write: str
) -> None:
    """A valid guide ahead of the invalid one is written but never committed."""
    files(guide("valid"), guide("invalid", title=""))
    session = DocsSession()

    with pytest.raises(ValidationError):
        await run(session, write)

    assert [row.slug for row in added(session, DocRevision)] == ["valid"]
    assert session.commits == 0


async def test_import_adds_a_missing_guide_as_a_draft_and_keeps_an_existing_one(
    files: Callable[..., None],
) -> None:
    """The operator's draft stands, and the new draft leaves it the key it holds; a key
    only an earlier revision held is free."""
    draft = stored_revision(slug="parent", title="Edited", targets=("taken",))
    earlier = stored_revision(EARLIER, slug="parent", targets=("free",))
    page = stored_page(revision=draft)
    files(guide("parent"), guide("child", "taken", "free", parent_slug="parent"))
    session = DocsSession(page, earlier, draft)

    result = await run(session, "import")

    (child,) = added(session, DocPage)
    (revision,) = added(session, DocRevision)
    assert (result["skipped"], result["existing"]) == (1, [PAGE])
    assert [(made["id"], made["slug"]) for made in result["created"]] == [
        (child.id, "child")
    ]
    assert page.revision_id == REVISION
    assert (revision.slug, revision.parent_id) == ("child", PAGE)
    assert keys(revision) == ["free"]
    assert child.revision_id == revision.id
    assert child.published_revision_id is None
    assert added(session, DocPublication) == []


async def test_import_leaves_a_key_with_the_first_new_guide_that_names_it(
    files: Callable[..., None],
) -> None:
    """Two new guides naming one key do not collide."""
    files(guide("first", "help"), guide("second", "help"))
    session = DocsSession()

    await run(session, "import")

    assert [(row.slug, keys(row)) for row in added(session, DocRevision)] == [
        ("first", ["help"]),
        ("second", []),
    ]


@pytest.mark.parametrize("write", ["import", "update"])
async def test_a_retired_pages_guide_is_drafted_on_that_page(
    files: Callable[..., None], write: str
) -> None:
    """The page that once published the slug gets the draft, not a new page."""
    gone = stored_revision(slug="gone")
    page = stored_page()
    files(guide("gone"))
    session = DocsSession(page, gone, publication(gone))

    result = await run(session, write)

    (revision,) = added(session, DocRevision)
    assert len(result["created"]) == 1
    assert added(session, DocPage) == []
    assert page.revision_id == revision.id != REVISION
    assert revision.page_id == PAGE


async def test_update_brings_each_draft_to_its_file_without_publishing(
    files: Callable[..., None],
) -> None:
    """A draft already on its file is left, a changed one advances, a new one is made,
    and every published copy stays."""
    same = stored_revision(slug="same")
    changed = stored_revision(OTHER, page_id=OTHER_PAGE, slug="changed", title="Old")
    same_page = stored_page(revision=same, published=same)
    changed_page = stored_page(OTHER_PAGE, revision=changed, published=changed)
    files(guide("same"), guide("changed"), guide("child", parent_slug="same"))
    session = DocsSession(same_page, changed_page, same, changed)

    result = await run(session, "update")

    assert result == {
        "created": ["child"],
        "updated": ["changed"],
        "unchanged": ["same"],
        "published": [],
    }
    assert same_page.revision_id == REVISION
    assert pointed(session, changed_page.revision_id).title == "Guide"
    assert changed_page.published_revision_id == OTHER
    (new_page,) = added(session, DocPage)
    assert pointed(session, new_page.revision_id).parent_id == PAGE
    assert new_page.published_revision_id is None
    assert added(session, DocPublication) == []


async def test_publish_publishes_only_the_drafts_ahead_of_their_published_copy(
    files: Callable[..., None],
) -> None:
    """A draft already live is not published again; one ahead and a new child are."""
    live = stored_revision(slug="live")
    old = stored_revision(EARLIER, page_id=OTHER_PAGE, slug="ahead", title="Old")
    ahead = stored_revision(OTHER, page_id=OTHER_PAGE, slug="ahead")
    live_page = stored_page(revision=live, published=live)
    ahead_page = stored_page(OTHER_PAGE, revision=ahead, published=old)
    files(guide("live"), guide("ahead"), guide("child", parent_slug="ahead"))
    session = DocsSession(
        *(live_page, ahead_page, live, old, ahead),
        *(publication(live), publication(old)),
    )

    result = await run(session, "publish")

    (new_page,) = added(session, DocPage)
    assert result == {
        "created": ["child"],
        "updated": [],
        "unchanged": ["live", "ahead"],
        "published": ["ahead", "child"],
    }
    assert live_page.published_revision_id == REVISION
    assert ahead_page.published_revision_id == OTHER
    assert new_page.published_revision_id == new_page.revision_id is not None
    assert [
        (row.revision_id, row.created_by) for row in added(session, DocPublication)
    ] == [(OTHER, "u-1"), (new_page.revision_id, "u-1")]


async def test_publishing_a_moved_key_checks_only_the_finished_set(
    files: Callable[..., None],
) -> None:
    """The guide that gave the key up is published before either is checked."""
    taker = stored_revision(slug="to", targets=("help",))
    live = stored_revision(EARLIER, page_id=OTHER_PAGE, slug="from", targets=("help",))
    giver = stored_revision(OTHER, page_id=OTHER_PAGE, slug="from")
    taker_page = stored_page(revision=taker)
    giver_page = stored_page(OTHER_PAGE, revision=giver, published=live)
    files(guide("to", "help"), guide("from"))
    session = DocsSession(taker_page, giver_page, taker, live, giver)

    result = await run(session, "publish")

    assert result["published"] == ["to", "from"]
    assert taker_page.published_revision_id == REVISION
    assert giver_page.published_revision_id == OTHER


async def test_publish_refuses_a_guide_whose_parent_is_not_published(
    files: Callable[..., None],
) -> None:
    """A parent page outside the files that is only a draft is enough to update, not to
    publish."""
    parent = stored_revision(slug="parent")
    files(guide("child", parent_slug="parent"))
    drafted, refused = (
        DocsSession(stored_page(revision=parent), parent) for _ in range(2)
    )

    assert (await run(drafted, "update"))["created"] == ["child"]
    with pytest.raises(HTTPException) as caught:
        await run(refused, "publish")

    assert caught.value.status_code == 409
    assert (drafted.commits, refused.commits) == (1, 0)


async def test_update_refuses_a_guide_under_a_retired_page(
    files: Callable[..., None],
) -> None:
    """A parent that keeps its slug but holds no draft is a 409, with no commit."""
    gone = stored_revision(slug="gone")
    files(guide("child", parent_slug="gone"))
    session = DocsSession(stored_page(), gone, publication(gone))

    with pytest.raises(HTTPException) as caught:
        await run(session, "update")

    assert caught.value.status_code == 409
    assert session.commits == 0


@pytest.mark.parametrize("order", [("from", "to"), ("to", "from")])
async def test_a_key_moves_between_guides_in_either_file_order(
    files: Callable[..., None], order: tuple[str, str]
) -> None:
    """Both drafts are written before either is checked for a key held twice."""
    giver = stored_revision(slug="from", targets=("help",))
    taker = stored_revision(OTHER, page_id=OTHER_PAGE, slug="to")
    giver_page = stored_page(revision=giver)
    taker_page = stored_page(OTHER_PAGE, revision=taker)
    guides = {"from": guide("from"), "to": guide("to", "help")}
    files(*(guides[slug] for slug in order))
    session = DocsSession(giver_page, taker_page, giver, taker)

    result = await run(session, "update")

    assert result["updated"] == list(order)
    assert keys(pointed(session, giver_page.revision_id)) == []
    assert keys(pointed(session, taker_page.revision_id)) == ["help"]


@pytest.mark.parametrize(
    ("write", "live_keys"), [("update", ["help", "own"]), ("publish", ["own"])]
)
async def test_a_page_outside_the_files_gives_up_a_key_a_guide_now_owns(
    files: Callable[..., None], write: str, live_keys: list[str]
) -> None:
    """Its draft loses the key at once, its published copy only when publishing, and
    the key it alone holds stays."""
    held = stored_revision(slug="outside", targets=("help", "own"))
    outside = stored_page(revision=held, published=held)
    files(guide("guide", "help"))
    session = DocsSession(outside, held, publication(held))

    await run(session, write)

    assert keys(pointed(session, outside.revision_id)) == ["own"]
    assert keys(pointed(session, outside.published_revision_id)) == live_keys
