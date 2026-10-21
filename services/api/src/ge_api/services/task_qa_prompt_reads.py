"""Detached prompt discovery and verified bases shared by runtime and approval."""

from __future__ import annotations

import hashlib
from contextlib import aclosing, nullcontext
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import task_qa_prompt_discovery as discovery_service
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.task_qa_prompt_types import PromptInputs
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage, StoredObject


async def prepare_prompt_inputs(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
    paths: set[str],
    *,
    source_identity: workspace.PromptSourceIdentity | None = None,
) -> PromptInputs:
    """Discard discovery writes and fetch immutable bases without caller locks."""
    candidate = TaskQaSession(benchmark_id=row.benchmark_id)
    source = await discovery_service.prepare_prompt_sources(db, principal, row)
    with (
        prompt_listing_limits.listing_slot(principal.user_id)
        if source is not None
        else nullcontext()
    ):
        await db.commit()
        prepared = await discovery_service.fetch_prompt_sources(
            source, github, admitted=True
        )
        remote: list[tuple[str, str]] = []
        try:
            discovery = await discovery_service.discover_prompt_files(
                db,
                storage,
                principal,
                github,
                candidate,
                context,
                prepared=prepared,
                admitted=True,
            )
            if source_identity is not None and discovery.source != source_identity:
                raise HTTPException(409, "Repository prompt source changed; retry")
            if prepared is not None:
                files = {
                    entry.path: entry
                    for report in prepared.reports
                    for entry in report.tree or []
                }
                remote = [
                    (item["path"], files[item["path"]].sha)
                    for item in discovery.files
                    if item["kind"] == "skill"
                    and item["path"] in paths
                    and item["path"] not in discovery.edited_paths
                ]
        finally:
            await db.rollback()
        blobs: dict[str, StoredObject] = {}
        if prepared is not None:
            assert github is not None
            for path, sha in remote:
                if sha in blobs:
                    continue
                data = bytearray()
                async with aclosing(
                    github.blob(prepared.token, prepared.full_name, sha)
                ) as chunks:
                    async for chunk in chunks:
                        if len(data) + len(chunk) > MAX_FILE_BYTES:
                            raise HTTPException(413, "Prompt exceeds 2 MiB")
                        data.extend(chunk)
                actual = hashlib.sha1(b"blob %d\0" % len(data), usedforsecurity=False)
                actual.update(data)
                if actual.hexdigest() != sha:
                    raise workspace.WorkspaceRefused(
                        f"Prepared prompt base changed: {path}"
                    )
                blobs[sha] = await storage.put_bytes(bytes(data))
        return PromptInputs(discovery, prepared, blobs)
