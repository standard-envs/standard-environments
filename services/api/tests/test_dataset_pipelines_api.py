"""Catalog-backed, admin-controlled dataset publication pipelines."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Literal

from ge_api.db.tables.dataset_pipelines import DATASET_PIPELINE_STAGES
from ge_api.services.dataset_catalog import (
    CatalogPipelineEntry,
    ParsedCatalogSnapshot,
)
from ge_core.dataset_pipeline import (
    DatasetPipelineDefinition as PipelineContract,
)


def _entry(
    catalog_id: str,
    *,
    manifest: str,
    blockers: tuple[str, ...] = (),
    readiness: str = "runnable",
    admission_path: str | None = None,
    admission_digest: str | None = None,
    admission_decision: Literal["pass", "blocked"] | None = None,
    task_index: str | None = None,
    task_count: int = 2,
) -> CatalogPipelineEntry:
    manifest_path = PurePosixPath(manifest)
    return CatalogPipelineEntry(
        definition=PipelineContract(
            catalog_dataset_id=catalog_id,
            dataset_root=PurePosixPath(manifest_path.parts[0]),
            tasks_path=manifest_path.parent,
            manifest_path=manifest_path,
            task_index_path=PurePosixPath(
                task_index or f"{manifest_path.parts[0]}/task-index.json"
            ),
            source_id="example/source",
            source_revision="a" * 40,
            family="test-family",
            readiness=readiness,
            task_count=task_count,
            adapter_name="catalog-adoption",
            adapter_version="1",
            mapping_digest="sha256:" + "c" * 64,
            admission_path=(
                None if admission_path is None else PurePosixPath(admission_path)
            ),
            admission_digest=admission_digest,
            admission_decision=admission_decision,
        ),
        blockers=blockers,
    )


def _snapshot(*entries: CatalogPipelineEntry) -> ParsedCatalogSnapshot:
    return ParsedCatalogSnapshot(
        catalog_digest="sha256:" + "f" * 64,
        entries=entries,
    )


def test_the_web_parses_every_stage_the_server_stores() -> None:
    """Recent runs parses each run's stage with `runStageSchema`, and one stage it lacks
    fails the whole page, so its list is `DATASET_PIPELINE_STAGES`."""
    root = Path(__file__).resolve().parents[3]
    client = (root / "web/src/data/dataset-pipeline-client.ts").read_text()
    block = re.search(r"const runStageSchema = z\.enum\(\[(.*?)\]\);", client, re.S)
    assert block is not None, "runStageSchema moved"
    assert tuple(re.findall(r'"(\w+)"', block.group(1))) == DATASET_PIPELINE_STAGES
