"""Detached prompt discovery and verified bases shared by runtime and approval."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import repo_blobs
from ge_api.services import task_qa_prompt_discovery as discovery_service
from ge_api.services.prompt_discovery import PROMPT_TOO_LARGE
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
    await db.commit()
    prepared = await discovery_service.fetch_prompt_sources(source, github)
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
    if prepared is not None:
        # Discovery's writes are discarded; the tree it fetched is kept on its own.
        await workspace.keep_import_tree(db, prepared, prepared.prepared.manifest_path)
        await db.commit()
    blobs: dict[str, StoredObject] = {}
    if prepared is not None:
        assert github is not None
        source_id = prepared.prepared.source.source_id
        blobs = await repo_blobs.kept_blobs(db, source_id, (sha for _, sha in remote))
        await db.rollback()
        for path, sha in remote:
            if sha in blobs:
                continue
            try:
                data = await repo_blobs.fetch_verified_blob(
                    github, prepared.token, prepared.full_name, sha
                )
            except repo_blobs.BlobTooLarge as exc:
                raise HTTPException(413, PROMPT_TOO_LARGE) from exc
            except workspace.WorkspaceRefused as exc:
                raise workspace.WorkspaceRefused(
                    f"Prepared prompt base changed: {path}"
                ) from exc
            blobs[sha] = await repo_blobs.keep_blob(db, storage, source_id, sha, data)
            # Commit each copy so the next GitHub read starts outside a transaction.
            await db.commit()
    return PromptInputs(discovery, prepared, blobs)
