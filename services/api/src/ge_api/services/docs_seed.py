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
