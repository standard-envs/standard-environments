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

NEW_TASKS_KEYS = {"tasks-create-benchmark", "tasks-build-agent"}


def load_seed_guides() -> list[dict[str, Any]]:
    """Read the starter guide manifest and resolve per-guide JSON records."""
    seed_root = Path(__file__).parents[1]
    paths: list[str] = json.loads((seed_root / "docs_seed.json").read_text())
    return [json.loads((seed_root / path).read_text()) for path in paths]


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
            retired.update(
                split_keys & {t["key"] for t in json.loads(pub_rev.targets)}
            )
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
    claimable = set(retired)
    if "tasks-custom-benchmarks" in draft_keys or (
        block_ids & {"create-custom-benchmark", "build-with-agent"}
    ):
        prior_rows = await session.scalars(
            sa.select(DocRevision.targets).where(DocRevision.page_id == page_id)
        )
        ever_owned = {
            target["key"] for row in prior_rows for target in json.loads(row)
        }
        claimable.update(NEW_TASKS_KEYS - ever_owned)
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


async def import_guides(session: AsyncSession, principal: Principal) -> dict[str, Any]:
    """Create missing guides privately and return stable IDs for existing guides."""
    docs_pages.operator(principal)
    await docs_pages.write_lock(session)
    source = load_seed_guides()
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
    retired = await _retire_legacy_split_targets(session, principal, known, source)
    target_rows = await session.scalars(
        sa.select(DocRevision.targets).join(
            DocPage, DocPage.revision_id == DocRevision.id
        )
    )
    occupied = {target["key"] for row in target_rows for target in json.loads(row)}
    created = []
    existing = []
    for entry in source:
        if entry["slug"] in known:
            await _claim_retired_targets(
                session, principal, known[entry["slug"]], entry, retired, occupied
            )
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
        known[entry["slug"]] = page.id
        created.append(docs_pages.page_out(page, revision, "draft"))
    await session.commit()
    return {"created": created, "skipped": len(existing), "existing": existing}
