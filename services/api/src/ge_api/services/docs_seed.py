"""Import checked-in documentation guides without replacing operator drafts."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.docs import DocImage, DocPage, DocPublication, DocRevision
from ge_api.services import docs_content, docs_pages
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

NEW_TASKS_KEYS = {"tasks-create-benchmark", "tasks-build-agent", "tasks-refinements"}
#: Checked-in files that guides' media blocks name, saved as `<sha256>.<ext>`.
SEED_MEDIA = Path(__file__).parents[1] / "docs_seed" / "media"
SEED_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


def load_seed_guides(folders: Sequence[Path] = ()) -> list[dict[str, Any]]:
    """Read the starter guides, then each folder's `docs_seed.json` and its files.
    A folder's guide takes the slug and help keys it names from the guides before it."""
    guides: dict[str, dict[str, Any]] = {}
    # Review (invalid): a folder with no manifest needs no startup check, because the
    # build that passes the folder owns it and tests that it loads. The order needs no
    # sort, because `_guide_values` refuses a child listed before its parent.
    for root in (Path(__file__).parents[1], *folders):
        paths: list[str] = json.loads((root / "docs_seed.json").read_text())
        added = [json.loads((root / path).read_text()) for path in paths]
        keys = {t["key"] for entry in added for t in entry.get("targets", [])}
        for entry in guides.values():
            entry["targets"] = [
                t for t in entry.get("targets", []) if t["key"] not in keys
            ]
        guides |= {entry["slug"]: entry for entry in added}
    return list(guides.values())


async def store_seed_media(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    source: list[dict[str, Any]],
) -> None:
    """Store each checked-in file the guides' media blocks name, with its DocImage row,
    so guides validate anywhere; media with no row and no file is refused by digest."""
    digests = {
        sha
        for entry in source
        for block in docs_content.walk_blocks(entry["blocks"])
        if (sha := docs_content.media_digest(block))
    }
    if not digests:
        return
    present = set(
        await session.scalars(
            sa.select(DocImage.sha256).where(DocImage.sha256.in_(digests))
        )
    )
    for sha in sorted(digests - present):
        path = next(iter(SEED_MEDIA.glob(f"{sha}.*")), None)
        if path is None or path.suffix not in SEED_MEDIA_TYPES:
            raise HTTPException(
                422, f"guide media {sha} has no checked-in file in docs_seed/media"
            )
        content_type = SEED_MEDIA_TYPES[path.suffix]
        await storage.put_file(
            path, expected_digest=f"sha256:{sha}", content_type=content_type
        )
        session.add(
            DocImage(
                sha256=sha,
                content_type=content_type,
                size_bytes=path.stat().st_size,
                created_by=principal.user_id,
            )
        )
    await session.flush()


async def _known_slugs(session: AsyncSession) -> dict[str, UUID]:
    """Map every current and historically published slug to its page."""
    current = sa.select(DocRevision.slug, DocRevision.page_id).join(
        DocPage, DocRevision.id == DocPage.revision_id
    )
    published = sa.select(DocRevision.slug, DocRevision.page_id).join(
        DocPublication, DocPublication.revision_id == DocRevision.id
    )
    return {
        slug: page_id
        for slug, page_id in await session.execute(current.union(published))
    }


async def _draftless_pages(session: AsyncSession) -> set[UUID]:
    """List retired pages, which keep their slug history but hold no draft."""
    return set(
        await session.scalars(
            sa.select(DocPage.id).where(DocPage.revision_id.is_(None))
        )
    )


async def _guide_page(session: AsyncSession, page_id: UUID | None) -> DocPage:
    """Reuse the retired page holding a guide's slug, or add a new page."""
    if page_id is not None:
        return await session.get_one(DocPage, page_id)
    page = DocPage()
    session.add(page)
    await session.flush()
    return page


def _guide_values(entry: dict[str, Any], known: dict[str, UUID]) -> dict[str, Any]:
    """Resolve a guide file's parent slug into the page snapshot's parent ID."""
    values = {key: value for key, value in entry.items() if key != "parent_slug"}
    if entry.get("parent_slug"):
        if entry["parent_slug"] not in known:
            raise HTTPException(422, "seed parents must precede child guides")
        values["parent_id"] = known[entry["parent_slug"]]
    return values


async def _retire_legacy_split_targets(
    session: AsyncSession,
    principal: Principal,
    known: dict[str, UUID],
    source: list[dict[str, Any]],
) -> set[str]:
    """Retire split targets from legacy starter guide drafts when reassigned."""
    new_owners = {
        target["key"]: entry["slug"]
        for entry in source
        for target in entry.get("targets", [])
    }
    retired: set[str] = set()
    for legacy_slug, keys in docs_pages.LEGACY_SPLIT_SLUGS.items():
        legacy_id = known.get(legacy_slug)
        split_keys = {
            key for key in keys if known.get(new_owners.get(key, key)) != legacy_id
        }
        if legacy_id is None or not split_keys:
            continue
        page, draft_rev = await docs_pages.page_revision(session, legacy_id, "draft")
        draft_snapshot = docs_pages.stripped_snapshot(draft_rev, split_keys)
        if draft_snapshot is not None:
            await docs_pages.append_revision(session, page, draft_snapshot, principal)
            retired.update(split_keys)
        elif page.published_revision_id is not None:
            _, pub_rev = await docs_pages.page_revision(session, legacy_id, "published")
            retired.update(split_keys & {t["key"] for t in json.loads(pub_rev.targets)})
    return retired


async def _claim_retired_targets(
    session: AsyncSession,
    principal: Principal,
    page_id: UUID,
    entry: dict[str, Any],
    retired: set[str],
    occupied: set[str],
) -> None:
    """Attach split or newly added keys onto an existing owner draft."""
    page, draft_rev = await docs_pages.page_revision(session, page_id, "draft")
    blocks = json.loads(draft_rev.blocks)
    block_ids = set(docs_content.block_map(blocks))
    draft_targets = json.loads(draft_rev.targets)
    draft_keys = {target["key"] for target in draft_targets}
    prior_rows = await session.scalars(
        sa.select(DocRevision.targets).where(DocRevision.page_id == page_id)
    )
    ever_owned = {target["key"] for row in prior_rows for target in json.loads(row)}
    claimable = set(retired)
    if "tasks-custom-benchmarks" in draft_keys or (
        block_ids & {"create-custom-benchmark", "build-with-agent"}
    ):
        claimable.update(NEW_TASKS_KEYS)
    claimable -= ever_owned
    transferred = [
        target
        for target in entry.get("targets", [])
        if target["key"] in claimable and target["key"] not in occupied
    ]
    if not transferred:
        return
    targets = draft_targets + [
        {
            "key": target["key"],
            "block_id": target["block_id"] if target["block_id"] in block_ids else None,
        }
        for target in transferred
    ]
    snapshot = docs_content.PageIn(
        slug=draft_rev.slug,
        title=draft_rev.title,
        parent_id=draft_rev.parent_id,
        position=draft_rev.position,
        blocks=blocks,
        targets=targets,
        source_refs=json.loads(draft_rev.source_refs),
    )
    await docs_pages.append_revision(session, page, snapshot, principal)
    occupied.update(target["key"] for target in transferred)


def _guide_owners(source: list[dict[str, Any]], known: dict[str, UUID]) -> list[UUID]:
    """List the pages holding checked-in guides, refusing a page that matches two."""
    owners = [known[entry["slug"]] for entry in source if entry["slug"] in known]
    if len(owners) != len(set(owners)):
        raise HTTPException(409, "one page matches multiple starter guide slugs")
    return owners


async def import_guides(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    folders: Sequence[Path] = (),
) -> dict[str, Any]:
    """Create missing guides privately and return stable IDs for existing guides."""
    docs_pages.operator(principal)
    await docs_pages.write_lock(session)
    source = load_seed_guides(folders)
    await store_seed_media(session, storage, principal, source)
    known = await _known_slugs(session)
    _guide_owners(source, known)
    draftless = await _draftless_pages(session)
    live = {slug: page for slug, page in known.items() if page not in draftless}
    retired = await _retire_legacy_split_targets(session, principal, live, source)
    target_rows = await session.scalars(
        sa.select(DocRevision.targets).join(
            DocPage, DocPage.revision_id == DocRevision.id
        )
    )
    occupied = {target["key"] for row in target_rows for target in json.loads(row)}
    created = []
    existing = []
    for entry in source:
        if entry["slug"] in live:
            await _claim_retired_targets(
                session, principal, live[entry["slug"]], entry, retired, occupied
            )
            existing.append(live[entry["slug"]])
            continue
        values = _guide_values(entry, known)
        # A key an existing guide holds stays there, so its help link keeps working.
        # This import only adds private drafts; Update from repo moves keys.
        values["targets"] = [
            target
            for target in values.get("targets", [])
            if target["key"] not in occupied
        ]
        occupied.update(target["key"] for target in values["targets"])
        body = docs_content.PageIn.model_validate(values)
        page = await _guide_page(session, known.get(entry["slug"]))
        revision = await docs_pages.append_revision(session, page, body, principal)
        known[entry["slug"]] = page.id
        created.append(docs_pages.page_out(page, revision, "draft"))
    await session.commit()
    return {"created": created, "skipped": len(existing), "existing": existing}


def _matches(revision: DocRevision, body: docs_content.PageIn) -> bool:
    """Tell whether a stored revision already holds exactly this guide."""
    return (
        (revision.slug, revision.title, revision.parent_id, revision.position)
        == (body.slug, body.title, body.parent_id, body.position)
        and json.loads(revision.blocks) == body.blocks
        and json.loads(revision.targets) == [t.model_dump() for t in body.targets]
        and json.loads(revision.source_refs) == body.source_refs
    )


async def _release_targets_outside_files(
    session: AsyncSession,
    principal: Principal,
    managed_keys: set[str],
    guide_pages: set[UUID],
    publish: bool,
) -> None:
    """Take keys the guide files now own away from pages the files do not manage."""
    pages = await session.scalars(
        sa.select(DocPage).where(
            DocPage.revision_id.is_not(None), DocPage.id.not_in(guide_pages)
        )
    )
    for page in list(pages):
        _, draft = await docs_pages.page_revision(session, page.id, "draft")
        snapshot = docs_pages.stripped_snapshot(draft, managed_keys)
        if snapshot is not None:
            await docs_pages.append_revision(session, page, snapshot, principal)
        if publish and page.published_revision_id is not None:
            await docs_pages.retire_published_targets(
                session, principal, page, managed_keys
            )


async def update_guides(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    folders: Sequence[Path] = (),
    *,
    publish: bool,
) -> dict[str, list[str]]:
    """Bring every checked-in guide's draft to its file, all or nothing."""
    docs_pages.operator(principal)
    await docs_pages.write_lock(session)
    source = load_seed_guides(folders)
    await store_seed_media(session, storage, principal, source)
    known = await _known_slugs(session)
    draftless = await _draftless_pages(session)
    managed_keys = {
        target["key"] for entry in source for target in entry.get("targets", [])
    }
    guide_pages = set(_guide_owners(source, known))
    await _release_targets_outside_files(
        session, principal, managed_keys, guide_pages, publish
    )
    result: dict[str, list[str]] = {
        "created": [],
        "updated": [],
        "unchanged": [],
        "published": [],
    }
    pages: list[tuple[str, DocPage]] = []
    written: list[tuple[DocPage, docs_content.PageIn]] = []
    # Pointers all move before validation, so a key can change guides in either order.
    for entry in source:
        slug = entry["slug"]
        body = docs_content.PageIn.model_validate(_guide_values(entry, known))
        if slug in known and known[slug] not in draftless:
            page, draft = await docs_pages.page_revision(session, known[slug], "draft")
            status = "unchanged" if _matches(draft, body) else "updated"
        else:
            page, status = await _guide_page(session, known.get(slug)), "created"
            known[slug] = page.id
        result[status].append(slug)
        pages.append((slug, page))
        if status != "unchanged":
            await docs_pages.write_revision(session, page, body, principal)
            written.append((page, body))
    for page, body in written:
        await docs_pages.validate_snapshot(session, page.id, body)
    if publish:
        await _publish_guides(session, principal, pages, result)
    await session.commit()
    return result


async def _publish_guides(
    session: AsyncSession,
    principal: Principal,
    pages: list[tuple[str, DocPage]],
    result: dict[str, list[str]],
) -> None:
    """Publish each guide whose draft is ahead, then validate the finished set."""
    moved: list[tuple[DocPage, DocRevision]] = []
    for slug, page in pages:
        if page.published_revision_id == page.revision_id:
            continue
        revision = await session.get_one(DocRevision, page.revision_id)
        await docs_pages.mark_published(session, principal, page, revision)
        moved.append((page, revision))
        result["published"].append(slug)
    await session.flush()
    for page, revision in moved:
        await docs_pages.validate_snapshot(
            session, page.id, docs_pages.revision_snapshot(revision), "published"
        )
