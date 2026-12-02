"""Local-catalog taxonomy audit is conservative, repeatable, and Git-free."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from google.api_core.exceptions import ServiceUnavailable
from sqlalchemy.dialects import postgresql
from taxonomy_support import label_task, task_labels

import ge_api.services.controlled_taxonomy_backfill as controlled_backfill_module
from ge_api import cli
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    TaskTaxonomyTerm,
)
from ge_api.services.application_taxonomy_budget import (
    ApplicationTaxonomyBudget,
    BudgetedTaxonomyClassifier,
)
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillRetryableError,
    backfill_controlled_taxonomy,
    controlled_taxonomy_status,
)
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyJournal,
    OpenRouterKeyMetadata,
)
from ge_api.services.dataset_filters import current_publication_ids
from ge_api.services.forks import fork_task
from ge_api.services.task_taxonomy_backfill import backfill_task_taxonomy
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import (
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    ClassifierUsage,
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


class _SuccessThenRateLimitClassifier:
    def __init__(self) -> None:
        self.calls = 0
        self.completed = asyncio.Event()

    async def classify(self, request):
        del request
        self.calls += 1
        if self.calls == 1:
            self.completed.set()
            return _controlled_response(request_id="completed-before-limit")
        await self.completed.wait()
        await asyncio.sleep(0)
        return ClassifierResponse(error=ClassificationError.RATE_LIMIT)


class _ConcurrentFallbackRateLimitClassifier:
    def __init__(self) -> None:
        self.calls = 0
        self.two_started = asyncio.Event()

    async def classify(self, request):
        del request
        self.calls += 1
        if self.calls == 2:
            self.two_started.set()
        await self.two_started.wait()
        return ClassifierResponse(
            error=ClassificationError.RATE_LIMIT,
            retry_after_seconds=float(self.calls),
        )


def _controlled_response(
    *,
    capability: str = "workflow_execution",
    cost_usd: str = "0.0000042",
    request_id: str = "request-1",
) -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("business_operations", 0.98),
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice(capability, 0.97),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("text_only", 0.96),),
            ),
        ),
        usage=ClassifierUsage(
            input_tokens=321,
            output_tokens=12,
            cost_usd=Decimal(cost_usd),
            model="typesafe/jev-1.13",
            request_id=request_id,
        ),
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
    instruction: str = (
        "Investigate the business workflow and complete the requested operation."
    ),
) -> Task:
    bundle = write_bundle(
        bundle_parent / f"bundle-{uuid4().hex}",
        name=f"example/task-{uuid4().hex}",
    )
    (bundle / "instruction.md").write_text(instruction)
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


async def test_large_resume_exclusion_uses_one_postgres_array_bind(
    tmp_path,
) -> None:
    statements = []

    class Rows:
        def all(self):
            return []

    class Session:
        async def execute(self, statement):
            statements.append(statement)
            return Rows()

        async def scalars(self, statement):
            statements.append(statement)
            return Rows()

    excluded = tuple(uuid4() for _ in range(40_000))

    report = await backfill_controlled_taxonomy(
        Session(),
        storage=object(),
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=1,
        exclude_task_ids=excluded,
        include_remaining=False,
    )

    compiled = statements[0].compile(dialect=postgresql.dialect())
    assert report.selected == 0
    assert "!= ALL" in str(compiled)
    assert compiled.params["controlled_taxonomy_excluded_task_ids"] == list(excluded)














































































































