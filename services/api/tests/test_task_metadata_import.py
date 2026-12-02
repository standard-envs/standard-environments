"""Importing generated task metadata documents into `task_metadata_documents`."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import sqlalchemy as sa

from ge_api.db.tables import (
    Task,
    TaskMetadataDocument,
)
from ge_api.db.tables.task_metadata import SEARCH_TEXT
from ge_api.services.task_metadata_import import import_task_metadata

GENERATOR = {"plugin": "0.1.6", "model": "claude-haiku-5-5", "prompt_sha256": "ab12"}
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261106_task_metadata_documents.py"
)


def test_the_migration_follows_its_parent_and_cascades_from_tasks() -> None:
    """The documents migration follows its parent and ties rows to task versions."""
    spec = importlib.util.spec_from_file_location("task_metadata_documents", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = MIGRATION.read_text(encoding="utf-8")

    # Its parent is the durable claim: which revision is the head moves with every
    # migration, and test_exactly_one_alembic_head owns that (test_migrations.py).
    assert module.down_revision == "9f3d7a2c4e61"
    assert '"task_metadata_documents"' in source and 'ondelete="CASCADE"' in source


def test_the_search_text_migration_holds_the_models_expression() -> None:
    """The migration keeps its own copy, which must be what the model says is stored."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261108_task_metadata_search_text.py"
    )
    spec = importlib.util.spec_from_file_location("task_metadata_search_text", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.SEARCH_TEXT == SEARCH_TEXT


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _record(root: str, task: str, sha: str, **extra) -> dict:
    """One plugin record for *root*/*task* whose instruction hashes to *sha*."""
    return {
        "schema": 1,
        "extractor": "0.1.0",
        "dataset": root,
        "task": task,
        "instruction_sha256": sha,
        "mcp": {},
        "judgment": {"summary": "Fix the bug.", "keywords": ["python"]},
        "generator": GENERATOR,
        **extra,
    }


def _write(path: Path, *records: dict | str) -> Path:
    """The JSONL file holding *records*, one per line."""
    path.write_text(
        "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records)
    )
    return path


async def _run(session, storage, path: Path, **kwargs):
    """One import of *path*, after committing the fixtures as a publisher would."""
    await session.commit()
    return await import_task_metadata(session, storage, path, **kwargs)


async def _document(session, task: Task) -> TaskMetadataDocument | None:
    """The stored document for *task*, read fresh from the database."""
    task_id = sa.inspect(task).identity[0]  # the import expired the loaded objects
    session.expire_all()
    return await session.get(TaskMetadataDocument, task_id)
