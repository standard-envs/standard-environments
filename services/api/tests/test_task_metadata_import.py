"""Importing generated task metadata documents into `task_metadata_documents`."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api import cli
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    DatasetPipelineDefinition,
    Task,
    TaskMetadataDocument,
)
from ge_api.db.tables.task_metadata import SEARCH_TEXT
from ge_api.services import task_metadata_import
from ge_api.services.task_metadata_import import import_task_metadata
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance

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


async def _published_tasks(
    session,
    bundle_storage,
    tmp_path: Path,
    *,
    root: str,
    source_task_ids: tuple[str, ...],
    catalog_name: str | None = None,
    reuse: list[tuple[Task, str]] | None = None,
    retired_root: str | None = None,
) -> list[tuple[Task, str]]:
    """Benchmark tasks in one current publication, as the publisher writes them, each
    with its instruction hash; *reuse* republishes, *retired_root* adds a dead root."""
    marker = uuid4().hex
    dataset = Dataset(
        name=catalog_name or f"example/{root}",
        org="example",
        version=f"1-{marker}",
        content_hash=_digest(f"dataset-{marker}"),
        task_count=len(source_task_ids),
        harbor_payload={},
    )
    made: list[tuple[Task, str]] = list(reuse or [])
    for source_task_id in source_task_ids if reuse is None else ():
        bundle = write_bundle(
            tmp_path / f"{marker}-{source_task_id}",
            name=f"example/{source_task_id}-{marker}",
        )
        # The plugin hashes task-index text, which keeps CRLF, so hash the raw bytes.
        instruction = (bundle / "instruction.md").read_bytes().decode("utf-8")
        stored = await bundle_storage.put_dir_layered(bundle)
        task = Task(
            org="example",
            name=f"{source_task_id}-{marker}",
            version=1,
            digest=_digest(f"task-{source_task_id}-{marker}"),
            archive_digest=stored.digest,
            contributor_id="dev-admin",
            title="Metadata task",
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
        made.append((task, hashlib.sha256(instruction.encode("utf-8")).hexdigest()))
    session.add_all([dataset, *(task for task, _ in made if reuse is None)])
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="opaque",
            source_revision_value=f"source-{marker}",
            manifest_digest=_digest(f"manifest-{marker}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="test",
            converter_version="1",
            converter_mapping_digest=_digest(f"mapping-{marker}"),
            harbor_version="test",
            source_upstream=f"urn:test:{marker}",
            license_expression="UNKNOWN",
            notices=[],
            created_by="dev-admin",
        )
    )
    await session.flush()
    for ordinal, (source_task_id, (task, _)) in enumerate(
        zip(source_task_ids, made, strict=True)
    ):
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=source_task_id,
                harbor_name=f"example/{source_task_id}",
                bundle_path=f"tasks/{source_task_id}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{source_task_id}-{marker}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=0,
                dimensions=[],
                app_identities=[],
            )
        )
    roots = [(root, True), *([(retired_root, False)] if retired_root else [])]
    for folder, active in roots:
        session.add(
            DatasetPipelineDefinition(
                definition_id=uuid4(),
                catalog_dataset_id=dataset.name,
                dataset_root=folder,
                tasks_path=f"{folder}/tasks",
                manifest_path=f"{folder}/tasks/dataset.toml",
                task_index_path=f"{folder}/task-index.json",
                source_id="example/source",
                source_revision="release-1",
                family="example",
                readiness="runnable",
                task_count=len(source_task_ids),
                adapter_name="test",
                adapter_version="1",
                mapping_digest=_digest(f"mapping-{folder}-{marker}"),
                catalog_digest=_digest(f"catalog-{folder}-{marker}"),
                blocked_reasons=[],
                active=active,
            )
        )
    await session.flush()
    return made


async def _published_task(
    session, bundle_storage, tmp_path: Path, *, root: str, source_task_id: str
) -> tuple[Task, str]:
    """A benchmark task alone in a current publication, with its instruction's hash."""
    (made,) = await _published_tasks(
        session, bundle_storage, tmp_path, root=root, source_task_ids=(source_task_id,)
    )
    return made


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




def _plain_scope(session):
    """Like production's `session_scope`: a plain session the import may end."""

    @asynccontextmanager
    async def scope(*_args, **_kwargs):
        """Yield the test session with no savepoint around it."""
        yield session

    return scope


async def _document(session, task: Task) -> TaskMetadataDocument | None:
    """The stored document for *task*, read fresh from the database."""
    task_id = sa.inspect(task).identity[0]  # the import expired the loaded objects
    session.expire_all()
    return await session.get(TaskMetadataDocument, task_id)






































