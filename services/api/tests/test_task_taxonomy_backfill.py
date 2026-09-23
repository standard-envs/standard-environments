"""Local-catalog taxonomy audit is conservative, repeatable, and Git-free."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    TaskTaxonomyTerm,
)
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillRetryableError,
    backfill_controlled_taxonomy,
)
from ge_api.services.task_taxonomy_backfill import backfill_task_taxonomy
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance
from ge_core.task_taxonomy import (
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
)


class _Classifier:
    def __init__(self, response: ClassifierResponse) -> None:
        self.response = response
        self.calls = 0
        self.requests = []

    async def classify(self, request):
        self.calls += 1
        self.requests.append(request)
        return self.response


class _FailingConcurrentClassifier:
    def __init__(self, expected_calls: int) -> None:
        self.expected_calls = expected_calls
        self.calls = 0
        self.cancelled = 0

    async def classify(self, request):
        del request
        self.calls += 1
        call = self.calls
        if call == 1:
            while self.calls < self.expected_calls:
                await asyncio.sleep(0)
            raise RuntimeError("unexpected classifier failure")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


def _controlled_response() -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("business_operations", 0.98),
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice("workflow_execution", 0.97),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("text_only", 0.96),),
            ),
        )
    )


def _digest(seed: str) -> str:
    return "sha256:" + (seed.encode().hex() + "0" * 64)[:64]


async def _publish_task(
    session,
    admin: str,
    *,
    dataset_name: str,
    source_task_id: str = "source-1",
    archive_digest: str | None = None,
) -> Task:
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
        archive_digest=archive_digest,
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
            source_task_id=source_task_id,
            harbor_name=f"example/task-{marker}",
            bundle_path=f"tasks/{source_task_id}",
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


async def _publish_controlled_task(
    session,
    admin: str,
    bundle_storage,
    bundle_parent,
    *,
    dataset_name: str,
) -> Task:
    bundle = write_bundle(
        bundle_parent / f"bundle-{uuid4().hex}",
        name=f"example/task-{uuid4().hex}",
    )
    (bundle / "instruction.md").write_text(
        "Investigate the business workflow and complete the requested operation."
    )
    (bundle / "README.md").write_text(
        "Use the retained application environment and verify the result."
    )
    stored = await bundle_storage.put_dir_layered(bundle)
    return await _publish_task(
        session,
        admin,
        dataset_name=dataset_name,
        archive_digest=stored.digest,
    )


def _write_catalog(
    root, *, dataset_name: str, taxonomy: bool = True, readiness: str = "runnable"
) -> None:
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
                        "readiness": readiness,
                        "source": {"id": "example/source", "revision": "1"},
                        "task_count": 1,
                        "task_index": "bench/tasks/dataset.toml",
                        "tasks_path": "bench/tasks",
                    }
                ],
            }
        )
    )


def _write_cosmetic_variant_catalog(root, *, dataset_name: str) -> None:
    tasks: list[str] = []
    for source_task_id, domain in (
        ("source-1", "Machine Learning"),
        ("source-2", "machine-learning"),
    ):
        task_root = write_bundle(
            root / "bench/tasks" / source_task_id,
            name=f"example/{source_task_id}",
        )
        task_toml = task_root / "task.toml"
        content = task_toml.read_text().replace('category = "accounting"\n', "")
        task_toml.write_text(
            content.replace("[metadata]\n", f'[metadata]\ndomain = "{domain}"\n')
        )
        tasks.append(f'[[tasks]]\nname = "example/{source_task_id}"\n')

    (root / "bench/tasks/dataset.toml").write_text(
        f'[dataset]\nname = "{dataset_name}"\nversion = "1"\n\n' + "\n".join(tasks)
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
                        "task_count": 2,
                        "task_index": "bench/tasks/dataset.toml",
                        "tasks_path": "bench/tasks",
                    }
                ],
            }
        )
    )


def _update_catalog(
    root,
    *,
    schema_version: str | None = None,
    task_count: int | None = None,
    admission: dict[str, str] | None = None,
) -> None:
    path = root / "catalog.json"
    catalog = json.loads(path.read_text())
    if schema_version is not None:
        catalog["schema_version"] = schema_version
    dataset = catalog["datasets"][0]
    if task_count is not None:
        dataset["task_count"] = task_count
    if admission is not None:
        dataset["admission"] = admission
    path.write_text(json.dumps(catalog))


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


async def test_controlled_backfill_dry_run_apply_and_resume(
    session, users, bundle_storage, tmp_path
) -> None:
    dataset_name = f"example/controlled-{uuid4().hex}"
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    primary = _Classifier(_controlled_response())
    fallback = _Classifier(_controlled_response())

    dry = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=False,
        limit=10,
        concurrency=2,
    )
    assert dry.selected == 1
    assert dry.classified == 1
    assert task.domain is None
    assert "business workflow" in primary.requests[0].instructions
    assert "retained application environment" in primary.requests[0].readme

    applied = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=True,
        limit=10,
        concurrency=2,
    )
    assert applied.classified == 1
    assert task.domain == "Business & Operations"
    assert task.category == "Workflow Execution"

    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == task.task_id
        )
    )
    await session.flush()
    failed = _Classifier(ClassifierResponse(error=ClassificationError.SCHEMA))
    reused = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=failed,
        fallback=failed,
        apply=True,
        limit=10,
        concurrency=2,
    )
    assert reused.reused == 1
    assert failed.calls == 0

    resumed = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=True,
        limit=10,
        concurrency=2,
    )
    assert resumed.selected == 0


async def test_controlled_backfill_leaves_missing_retained_evidence_unresolved(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_task(
        session,
        users["admin"],
        dataset_name=f"example/missing-evidence-{uuid4().hex}",
    )
    primary = _Classifier(_controlled_response())

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
    )
    await session.flush()

    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id
        )
    )
    assert report.unresolved == 1
    assert primary.calls == 0
    assert run is not None
    assert run.fallback_reason == "evidence_unavailable"


async def test_controlled_backfill_propagates_transient_storage_failures(
    session, users, tmp_path
) -> None:
    task = await _publish_task(
        session,
        users["admin"],
        dataset_name=f"example/transient-evidence-{uuid4().hex}",
        archive_digest=_digest("transient-archive"),
    )

    class TransientStorage:
        async def materialise_dir(self, digest, target):
            del digest, target
            raise TimeoutError("object store timeout")

    with pytest.raises(TimeoutError, match="object store timeout"):
        await backfill_controlled_taxonomy(
            session,
            storage=TransientStorage(),
            bundle_root=tmp_path / "cache",
            primary=_Classifier(_controlled_response()),
            fallback=_Classifier(_controlled_response()),
            apply=True,
            limit=1,
        )

    assert (
        await session.scalar(
            sa.select(TaskTaxonomyClassificationRun).where(
                TaskTaxonomyClassificationRun.task_id == task.task_id
            )
        )
        is None
    )


async def test_controlled_backfill_moves_past_unresolved_tasks(
    session, users, bundle_storage, tmp_path
) -> None:
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/unresolved-a-{uuid4().hex}",
    )
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/unresolved-b-{uuid4().hex}",
    )
    failed = ClassifierResponse(error=ClassificationError.SCHEMA)
    primary = _Classifier(failed)
    fallback = _Classifier(failed)

    first = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=True,
        limit=1,
    )
    await session.flush()
    second = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=True,
        limit=1,
    )
    await session.flush()

    unresolved_task_ids = set(
        await session.scalars(
            sa.select(TaskTaxonomyClassificationRun.task_id).where(
                TaskTaxonomyClassificationRun.status == "unresolved"
            )
        )
    )
    assert first.unresolved == second.unresolved == 1
    assert len(unresolved_task_ids) == 2


async def test_controlled_backfill_does_not_fallback_on_permanent_provider_error(
    session, users, bundle_storage, tmp_path
) -> None:
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/permanent-{uuid4().hex}",
    )
    primary = _Classifier(ClassifierResponse(error=ClassificationError.PERMANENT))
    fallback = _Classifier(_controlled_response())

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=True,
        limit=1,
    )

    assert report.unresolved == 1
    assert fallback.calls == 0


@pytest.mark.parametrize("limited_route", ["primary", "fallback"])
async def test_controlled_backfill_aborts_on_rate_limit_without_writing_attempt(
    session, users, bundle_storage, tmp_path, limited_route
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/rate-limit-{limited_route}-{uuid4().hex}",
    )
    limited = _Classifier(ClassifierResponse(error=ClassificationError.RATE_LIMIT))
    schema = _Classifier(ClassifierResponse(error=ClassificationError.SCHEMA))
    primary, fallback = (
        (limited, schema) if limited_route == "primary" else (schema, limited)
    )

    with pytest.raises(ControlledBackfillRetryableError, match="rate limited"):
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=primary,
            fallback=fallback,
            apply=True,
            limit=1,
        )

    assert (
        await session.scalar(
            sa.select(TaskTaxonomyClassificationRun).where(
                TaskTaxonomyClassificationRun.task_id == task.task_id
            )
        )
        is None
    )


async def test_controlled_backfill_aborts_when_both_routes_are_unavailable(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/transport-outage-{uuid4().hex}",
    )
    unavailable = ClassifierResponse(error=ClassificationError.TRANSPORT)

    with pytest.raises(ControlledBackfillRetryableError, match="unavailable"):
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=_Classifier(unavailable),
            fallback=_Classifier(unavailable),
            apply=True,
            limit=1,
        )

    assert (
        await session.scalar(
            sa.select(TaskTaxonomyClassificationRun).where(
                TaskTaxonomyClassificationRun.task_id == task.task_id
            )
        )
        is None
    )


async def test_controlled_backfill_cancels_siblings_on_unexpected_failure(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(3):
        await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/unexpected-{index}-{uuid4().hex}",
        )
    primary = _FailingConcurrentClassifier(expected_calls=3)
    fallback = _Classifier(_controlled_response())

    with pytest.raises(RuntimeError, match="unexpected classifier failure"):
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=primary,
            fallback=fallback,
            apply=True,
            limit=3,
        )

    assert primary.calls == 3
    assert primary.cancelled == 2
    assert fallback.calls == 0


async def test_controlled_backfill_classifies_a_shared_task_once(
    session, users, bundle_storage, tmp_path
) -> None:
    marker = uuid4().hex
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/shared-a-{marker}",
    )
    first_membership = await session.scalar(
        sa.select(CanonicalDatasetTask).where(
            CanonicalDatasetTask.task_id == task.task_id
        )
    )
    assert first_membership is not None
    dataset = Dataset(
        name=f"example/shared-b-{marker}",
        org="example",
        version="1",
        content_hash=_digest(f"shared-dataset-{marker}"),
        task_count=1,
        harbor_payload={},
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="opaque",
            source_revision_value=f"shared-{marker}",
            manifest_digest=_digest(f"shared-manifest-{marker}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="test",
            converter_version="1",
            converter_mapping_digest=_digest(f"shared-mapping-{marker}"),
            harbor_version="test",
            source_upstream=f"urn:test:shared:{marker}",
            license_expression="UNKNOWN",
            notices=[],
            created_by=users["admin"],
        )
    )
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id=first_membership.source_task_id,
            harbor_name=first_membership.harbor_name,
            bundle_path=first_membership.bundle_path,
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=first_membership.bundle_manifest_digest,
            step_count=first_membership.step_count,
            verifier_environment_mode=first_membership.verifier_environment_mode,
            environment_type=first_membership.environment_type,
            criterion_count=first_membership.criterion_count,
            dimensions=first_membership.dimensions,
            app_identities=first_membership.app_identities,
        )
    )
    await session.flush()
    primary = _Classifier(_controlled_response())

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=10,
    )

    assert report.selected == report.classified == 1
    assert primary.calls == 1
    assert (
        len(
            (
                await session.scalars(
                    sa.select(TaskTaxonomyAssignment).where(
                        TaskTaxonomyAssignment.task_id == task.task_id
                    )
                )
            ).all()
        )
        == 3
    )


async def test_legacy_schema_1_0_missing_receipt_remains_backfill_eligible(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/legacy-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name)

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert report.changed == 2
    assert task.domain == "Sports"
    assert task.category == "Research"


async def test_schema_1_1_missing_receipt_is_not_backfill_eligible(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/schema11-missing-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name)
    _update_catalog(tmp_path, schema_version="1.1")

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert report.datasets == ()
    assert report.decisions == ()
    assert task.domain is None
    assert task.category is None


async def test_digest_mismatched_receipt_is_not_backfill_eligible(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/digest-mismatch-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name)
    (tmp_path / "bench/admission.json").write_text("{}")
    _update_catalog(
        tmp_path,
        schema_version="1.1",
        admission={
            "path": "bench/admission.json",
            "digest": "sha256:" + "0" * 64,
        },
    )

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert report.datasets == ()
    assert report.decisions == ()
    assert task.domain is None
    assert task.category is None


async def test_large_legacy_dataset_remains_backfill_eligible(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/large-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name)
    _update_catalog(tmp_path, task_count=25_001)

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert [
        (audit.catalog_dataset_id, audit.task_count) for audit in report.datasets
    ] == [(dataset_name, 1)]
    assert report.changed == 2
    assert task.domain == "Sports"
    assert task.category == "Research"


async def test_dry_run_evolves_the_same_first_seen_vocabulary_as_apply(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/cosmetic-variants-{uuid4().hex}"
    first = await _publish_task(
        session,
        users["admin"],
        dataset_name=dataset_name,
        source_task_id="source-1",
    )
    second = await _publish_task(
        session,
        users["admin"],
        dataset_name=dataset_name,
        source_task_id="source-2",
    )
    _write_cosmetic_variant_catalog(tmp_path, dataset_name=dataset_name)

    dry = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=False)

    assert [decision.proposed_value for decision in dry.decisions] == [
        "Machine Learning",
        "Machine Learning",
    ]
    assert first.domain is None
    assert second.domain is None
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TaskTaxonomyTerm))
        == 0
    )

    applied = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert applied.decisions == dry.decisions
    assert first.domain == "Machine Learning"
    assert second.domain == "Machine Learning"
    assert (
        await session.scalar(
            sa.select(TaskTaxonomyTerm.canonical_label).where(
                TaskTaxonomyTerm.kind == "domain",
                TaskTaxonomyTerm.normalized_key == "machine learning",
            )
        )
        == "Machine Learning"
    )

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


async def test_complete_task_does_not_require_catalog_file_reread(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/complete-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    task.domain = "Sports"
    task.category = "Research"
    await session.flush()
    _write_catalog(tmp_path, dataset_name=dataset_name)
    (tmp_path / "bench/tasks/source-1/task.toml").unlink()

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=False)

    assert report.errors == ()
    assert report.changed == 0
    assert report.unchanged == 2


async def test_all_complete_tasks_do_not_require_dataset_descriptor_reread(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/complete-dataset-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    task.domain = "Sports"
    task.category = "Research"
    await session.flush()
    _write_catalog(tmp_path, dataset_name=dataset_name)
    (tmp_path / "bench/tasks/dataset.toml").write_text("[dataset\n")

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=False)

    assert report.errors == ()
    assert report.changed == 0
    assert report.unchanged == 2


async def test_missing_task_file_can_use_explicit_dataset_readme_fallback(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/missing-member-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name, taxonomy=False)
    (tmp_path / "bench/README.md").write_text(
        "# Benchmark\n\n## Domain: Finance\n\n## Category: Question Answering\n"
    )
    (tmp_path / "bench/tasks/source-1/task.toml").unlink()

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert task.domain == "Finance"
    assert task.category == "Question Answering"
    assert report.changed == 2
    assert [item.code for item in report.errors] == ["catalog_member_unreadable"]


async def test_malformed_task_file_does_not_use_dataset_readme_fallback(
    session, users, tmp_path
) -> None:
    dataset_name = f"example/malformed-member-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name, taxonomy=False)
    (tmp_path / "bench/README.md").write_text(
        "# Benchmark\n\n## Domain: Finance\n\n## Category: Question Answering\n"
    )
    (tmp_path / "bench/tasks/source-1/task.toml").write_text("[task\n")

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert task.domain is None
    assert task.category is None
    assert report.changed == 0
    assert [item.code for item in report.errors] == ["catalog_member_unreadable"]


@pytest.mark.parametrize("readiness", ["blocked", "generated"])
async def test_nonpublishable_catalog_entry_is_not_backfilled(
    session, users, tmp_path, readiness
) -> None:
    dataset_name = f"example/nonpublishable-{uuid4().hex}"
    task = await _publish_task(session, users["admin"], dataset_name=dataset_name)
    _write_catalog(tmp_path, dataset_name=dataset_name, readiness=readiness)

    report = await backfill_task_taxonomy(session, catalog_root=tmp_path, apply=True)

    assert report.datasets == ()
    assert report.decisions == ()
    assert task.domain is None
    assert task.category is None
