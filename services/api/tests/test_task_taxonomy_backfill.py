"""Local-catalog taxonomy audit is conservative, repeatable, and Git-free."""

from __future__ import annotations

import json
from uuid import uuid4

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
)
from ge_api.services.task_taxonomy_backfill import backfill_task_taxonomy
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance


def _digest(seed: str) -> str:
    return "sha256:" + (seed.encode().hex() + "0" * 64)[:64]


async def _publish_task(session, admin: str, *, dataset_name: str) -> Task:
    marker = uuid4().hex
    dataset = Dataset(
        name=dataset_name,
        org=dataset_name.partition("/")[0],
        version=f"1-{marker}",
        content_hash=_digest(f"dataset-{marker}"),
        task_count=1,
        harbor_payload={},
    )
    task = Task(
        org="example",
        name=f"task-{marker}",
        version=1,
        digest=_digest(f"task-{marker}"),
        contributor_id=admin,
        title="Taxonomy backfill task",
        domain=None,
        category=None,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    session.add_all([dataset, task])
    await session.flush()
    publication = CanonicalDatasetPublication(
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
        created_by=admin,
    )
    session.add(publication)
    await session.flush()
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id="source-1",
            harbor_name=f"example/task-{marker}",
            bundle_path="tasks/source-1",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(f"bundle-{marker}"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=0,
            dimensions=[],
            app_identities=[],
        )
    )
    await session.flush()
    return task


def _write_catalog(root, *, dataset_name: str, taxonomy: bool = True) -> None:
    task_root = write_bundle(root / "bench/tasks/source-1", name="example/source-1")
    task_toml = task_root / "task.toml"
    content = task_toml.read_text().replace('category = "accounting"\n', "")
    if taxonomy:
        content = content.replace(
            "[metadata]\n", '[metadata]\ndomain = "Sports"\ncategory = "Research"\n'
        )
    task_toml.write_text(content)
    (root / "bench/tasks/dataset.toml").write_text(
        f'[dataset]\nname = "{dataset_name}"\nversion = "1"\n\n'
        '[[tasks]]\nname = "example/source-1"\n'
    )
    (root / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "datasets": [
                    {
                        "apps": [],
                        "family": "bench",
                        "id": dataset_name,
                        "images": [],
                        "manifest_path": "bench/tasks/dataset.toml",
                        "path": "bench",
                        "readiness": "runnable",
                        "source": {"id": "example/source", "revision": "1"},
                        "task_count": 1,
                        "task_index": "bench/tasks/dataset.toml",
                        "tasks_path": "bench/tasks",
                    }
                ],
            }
        )
    )


async def test_backfill_dry_run_and_apply_make_the_same_decisions(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/backfill-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name)

    dry = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=False)
    assert dry.changed == 2
    assert task.domain is None

    applied = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)
    assert applied.decisions == dry.decisions
    assert task.domain == "Sports"
    assert task.category == "Research"

    repeated = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)
    assert repeated.changed == 0


async def test_missing_taxonomy_reports_every_allowed_evidence_path(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/missing-{uuid4().hex}"
    await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name, taxonomy=False)

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=False)

    assert report.changed == 0
    assert {item.kind for item in report.missing} == {"domain", "category"}
    assert {
        "bench/tasks/source-1/task.toml",
        "bench/tasks/dataset.toml",
        "bench/tasks/source-1/README.md",
        "bench/README.md",
        "bench/tasks/README.md",
    }.issubset(set(report.missing[0].checked_paths))
