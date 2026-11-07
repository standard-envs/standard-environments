"""Import checked-in documentation guides without replacing operator drafts."""

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.docs import DocPage, DocPublication, DocRevision
from ge_api.services import docs_content, docs_pages
from ge_core.ports.identity import Principal

_SPLIT_KEYS = {"tasks", "harnesses"}


def _stripped_snapshot(
    revision: DocRevision, split_keys: set[str]
) -> docs_content.PageIn | None:
    """Return a snapshot without retired split keys when present."""
    targets = json.loads(revision.targets)
    remaining = [t for t in targets if t["key"] not in split_keys]
    if len(remaining) == len(targets):
        return None
    return docs_content.PageIn(
        slug=revision.slug,
        title=revision.title,
        parent_id=revision.parent_id,
        position=revision.position,
        blocks=json.loads(revision.blocks),
        targets=remaining,
        source_refs=json.loads(revision.source_refs),
    )


async def _retire_combined_guide_targets(
    session: AsyncSession, principal: Principal, known: dict[str, UUID]
) -> set[str]:
    """Retire split tasks/harnesses targets from a legacy combined guide."""
    legacy_id = known.get("tasks-and-harnesses")
    split_keys = {key for key in _SPLIT_KEYS if known.get(key) != legacy_id}
    if legacy_id is None or not split_keys:
        return set()
    retired_published: set[str] = set()
    page, draft_rev = await docs_pages.page_revision(session, legacy_id, "draft")
    if page.published_revision_id is not None:
        _, pub_rev = await docs_pages.page_revision(session, legacy_id, "published")
        pub_snapshot = _stripped_snapshot(pub_rev, split_keys)
        if pub_snapshot is not None:
            retired_published = {
                t["key"] for t in json.loads(pub_rev.targets) if t["key"] in split_keys
            }
            new_pub = await docs_pages.append_revision(
                session, page, pub_snapshot, principal
            )
            page.published_revision_id = new_pub.id
            session.add(
                DocPublication(revision_id=new_pub.id, created_by=principal.user_id)
            )
            if pub_rev.id == draft_rev.id:
                await session.flush()
                return retired_published
            page.revision_id = draft_rev.id
            await session.flush()
    draft_snapshot = _stripped_snapshot(draft_rev, split_keys)
    if draft_snapshot is not None:
        await docs_pages.append_revision(session, page, draft_snapshot, principal)
    return retired_published


async def import_guides(session: AsyncSession, principal: Principal) -> dict[str, Any]:
    """Create missing guides privately and return stable IDs for existing guides."""
    docs_pages.operator(principal)
    await docs_pages.write_lock(session)
    source = json.loads((Path(__file__).parents[1] / "docs_seed.json").read_text())
    current = sa.select(DocRevision.slug, DocRevision.page_id).join(
        DocPage, DocRevision.id == DocPage.revision_id
    )
    published = sa.select(DocRevision.slug, DocRevision.page_id).join(
        DocPublication, DocPublication.revision_id == DocRevision.id
    )
    known: dict[str, UUID] = {
        slug: page_id
        for slug, page_id in await session.execute(current.union(published))
    }
    owners = [known[entry["slug"]] for entry in source if entry["slug"] in known]
    if len(owners) != len(set(owners)):
        raise HTTPException(409, "one page matches multiple starter guide slugs")
    retired_published = await _retire_combined_guide_targets(session, principal, known)
    target_rows = await session.scalars(
        sa.select(DocRevision.targets).join(
            DocPage,
            sa.or_(
                DocPage.revision_id == DocRevision.id,
                DocPage.published_revision_id == DocRevision.id,
            ),
        )
    )
    occupied = {target["key"] for row in target_rows for target in json.loads(row)}
    created = []
    existing = []
    for entry in source:
        if entry["slug"] in known:
            existing.append(known[entry["slug"]])
            continue
        values = {key: value for key, value in entry.items() if key != "parent_slug"}
        if entry.get("parent_slug"):
            if entry["parent_slug"] not in known:
                raise HTTPException(422, "seed parents must precede child guides")
            values["parent_id"] = known[entry["parent_slug"]]
        values["targets"] = [
            target
            for target in values.get("targets", [])
            if target["key"] not in occupied
        ]
        occupied.update(target["key"] for target in values["targets"])
        body = docs_content.PageIn.model_validate(values)
        page = DocPage()
        session.add(page)
        await session.flush()
        revision = await docs_pages.append_revision(session, page, body, principal)
        if retired_published.intersection(
            target["key"] for target in values["targets"]
        ):
            page.published_revision_id = revision.id
            session.add(
                DocPublication(revision_id=revision.id, created_by=principal.user_id)
            )
            await session.flush()
        known[entry["slug"]] = page.id
        created.append(docs_pages.page_out(page, revision, "draft"))
    await session.commit()
    return {"created": created, "skipped": len(existing), "existing": existing}
