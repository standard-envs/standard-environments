"""Importing generated task metadata documents into `task_metadata_documents`."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Delete, Insert

from ge_api.db.tables import (
    Task,
    TaskMetadataDocument,
)
from ge_api.db.tables.task_metadata import SEARCH_TEXT
from ge_api.services import task_metadata_import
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
    identity = sa.inspect(task).identity
    assert identity is not None
    session.expire_all()
    return await session.get(TaskMetadataDocument, identity[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("servers", "apply", "existing_servers", "outcome", "expected_names"),
    [
        (
            [{"name": " Example "}, {"name": "Example"}],
            True,
            None,
            "written",
            ["Example"],
        ),
        ([], True, [{"name": "Example"}], "replaced", []),
        ([{"name": "Example"}], True, [{"name": "Example"}], "unchanged", None),
        ([{"name": "Example"}], False, None, "written", None),
    ],
)
async def test_import_projects_named_mcps_in_the_document_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: list[dict[str, str]],
    apply: bool,
    existing_servers: list[dict[str, str]] | None,
    outcome: str,
    expected_names: list[str] | None,
) -> None:
    """Commit the exact task's named MCPs with the source document."""
    task_id = UUID(int=1)
    digest = _digest("bundle")
    instruction = hashlib.sha256(b"instruction").hexdigest()
    record = _record("sample", "example", instruction, mcp={"servers": servers})
    target = task_metadata_import._Target(task_id, digest, digest)
    monkeypatch.setattr(
        task_metadata_import,
        "_resolve",
        AsyncMock(return_value=({"sample"}, {("sample", "example"): [target]})),
    )
    monkeypatch.setattr(
        task_metadata_import, "_instruction_sha256", AsyncMock(return_value=instruction)
    )
    session = AsyncMock()
    session.scalars.return_value = []
    if existing_servers is not None:
        stored = dict(record, mcp={"servers": existing_servers})
        generator = stored.pop("generator")
        session.scalars.return_value = [
            TaskMetadataDocument(
                task_id=task_id,
                digest=digest,
                instruction_sha256=instruction,
                document=stored,
                generator=generator,
            )
        ]
    writes: list[Insert | Delete] = []
    commits: list[tuple[Insert | Delete, ...]] = []

    async def execute(statement: Insert | Delete) -> None:
        """Capture the mutation sent to the database."""
        writes.append(statement)

    async def commit() -> None:
        """Record the transaction's mutations at its commit boundary."""
        commits.append(tuple(writes))
        writes.clear()

    session.execute.side_effect = execute
    session.commit.side_effect = commit
    report = await import_task_metadata(
        session, MagicMock(), _write(tmp_path / "metadata.jsonl", record), apply=apply
    )

    assert report.counts == {outcome: 1}
    assert not writes
    if expected_names is None:
        assert commits == []
        return
    assert len(commits) == 1
    documents, *projections = commits[0]
    assert isinstance(documents.table, sa.Table)
    assert documents.table.name == "task_metadata_documents"
    assert len(projections) == 1
    projection = projections[0]
    assert isinstance(projection.table, sa.Table)
    assert projection.table.name == "task_search_mcps"
    params = projection.compile(dialect=postgresql.dialect()).params
    assert params is not None
    bound = tuple(params.values())
    if expected_names:
        assert projection.is_insert
        assert bound == (task_id, digest, expected_names)
    else:
        assert projection.is_delete
        assert bound == ([task_id],)
