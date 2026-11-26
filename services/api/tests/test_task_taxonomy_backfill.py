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


async def test_backfill_matches_publications_flagged_best_guess_and_subscription_route(
    session, users, bundle_storage, tmp_path
) -> None:
    """Low-confidence usable answers persist with the route that supplied the guess."""
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/guess-{uuid4().hex}",
    )
    response = _controlled_response()
    weak = replace(
        response,
        decisions=tuple(
            replace(decision, primary=replace(decision.primary, confidence=0.6))
            if decision.primary is not None
            else decision
            for decision in response.decisions
        ),
    )
    stronger = replace(
        weak,
        decisions=tuple(
            replace(decision, primary=replace(decision.primary, confidence=0.7))
            if decision.primary is not None
            else decision
            for decision in weak.decisions
        ),
        resolved_model="codex/gpt-6-luna:medium",
        usage=ClassifierUsage(cost_usd=Decimal(0)),
    )
    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(weak),
        fallback=_Classifier(stronger),
        apply=True,
        limit=1,
    )
    assert report.classified == 1
    assert report.unresolved == 0
    assert report.tasks[0].fallback_reason == "low_confidence_best_guess"
    assert report.tasks[0].resolved_model == "codex/gpt-6-luna:medium"
    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id
        )
    )
    assert run.fallback_reason == "low_confidence_best_guess"
    assert run.resolved_model == "codex/gpt-6-luna:medium"
    from ge_api.services.controlled_taxonomy_reports import replay_decision_from_report

    replayed = replay_decision_from_report(report.tasks[0])
    assert replayed.resolution.assignments[0].confidence == 0.7
    with pytest.raises(ValueError, match="invalid replayed"):
        replay_decision_from_report(replace(report.tasks[0], fallback_reason=None))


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


async def test_controlled_backfill_reads_only_the_evidence_files(
    session, users, bundle_storage, tmp_path
) -> None:
    from ge_api.testing import WholeBundleGuard
    from ge_core.layer_manifest import decode_layer_manifest

    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/evidence-{uuid4().hex}",
    )
    entries = decode_layer_manifest(await bundle_storage.get_bytes(task.archive_digest))
    evidence = {"task.toml", "instruction.md", "README.md"}
    allowed = {task.archive_digest} | {e.digest for e in entries if e.path in evidence}
    guard = WholeBundleGuard(bundle_storage)

    report = await backfill_controlled_taxonomy(
        session,
        storage=guard,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=10,
    )

    assert report.classified == 1
    assert guard.reads and set(guard.reads) <= allowed
    assert not (tmp_path / "cache").exists()


async def test_a_labelled_fork_is_not_counted_as_published_coverage(
    session, users, bundle_storage, tmp_path
) -> None:
    """A fork keeps benchmark provenance, so only its missing membership excludes it."""
    parent = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/fork-coverage-{uuid4().hex}",
    )
    await label_task(session, parent)
    before = await controlled_taxonomy_status(session)
    assert (before.reachable_total, before.reachable_pending) == (1, 0)

    fork = (
        await fork_task(
            session,
            bundle_storage,
            Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
            parent,
            name="coverage-fork",
        )
    ).task

    assert fork.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert await task_labels(session, fork.task_id)
    assert await controlled_taxonomy_status(session) == before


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
    assert dry.cost_usd == Decimal("0.0000042")
    assert dry.input_tokens == 321
    assert dry.output_tokens == 12
    assert dry.tasks[0].request_ids == ("request-1",)
    assert {
        (assignment.axis, assignment.key, assignment.primary)
        for assignment in dry.tasks[0].assignments
    } >= {
        ("domain", "business_operations", True),
        ("capability", "workflow_execution", True),
    }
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
    assert applied.cost_usd == Decimal("0.0000042")
    assert task.domain == "Business & Operations"
    assert task.category == "Workflow Execution"
    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id,
            TaskTaxonomyClassificationRun.status == "accepted",
        )
    )
    assert run is not None
    assert run.cost_usd == Decimal("0.0000042")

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
    assert reused.cost_usd == 0
    assert reused.model_calls == 0
    assert reused.tasks[0].reused is True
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


@pytest.mark.parametrize(
    "resolved_model", ("typesafe/jev-1.13", "typesafe/jev-1.13-20260917")
)
async def test_budget_replay_during_apply_reports_zero_fresh_usage(
    session, users, bundle_storage, tmp_path, resolved_model
) -> None:
    """A sampled response replayed during apply adds no fresh model usage."""
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/budget-replay-{uuid4().hex}",
    )
    budget = ApplicationTaxonomyBudget(
        tmp_path / "taxonomy-budget.jsonl",
        limit=Decimal("1"),
        identity={"model": "jev"},
    )
    response = _controlled_response()
    assert response.usage is not None
    provider = _Classifier(
        replace(response, usage=replace(response.usage, model=resolved_model))
    )
    primary = BudgetedTaxonomyClassifier(provider, budget, route="jev", paid=True)

    sampled = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=1,
    )
    applied = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
    )

    assert sampled.model_calls == 1
    assert applied.reused == 1
    assert applied.model_calls == 0
    assert applied.input_tokens == 0
    assert applied.output_tokens == 0
    assert applied.cost_usd == 0
    assert applied.tasks[0].reused is True
    assert applied.tasks[0].request_ids == ()
    assert provider.calls == 1
    assert task.domain == "Business & Operations"
    assert sampled.tasks[0].resolved_model == resolved_model
    assert applied.tasks[0].resolved_model == resolved_model
    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id
        )
    )
    assert run.resolved_model == resolved_model


async def test_cached_primary_with_fresh_fallback_counts_only_fallback_usage(
    session, users, bundle_storage, tmp_path
) -> None:
    """A fresh fallback is charged when the primary decision is replayed."""
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/mixed-replay-{uuid4().hex}",
    )
    budget = ApplicationTaxonomyBudget(
        tmp_path / "taxonomy-budget.jsonl",
        limit=Decimal("1"),
        identity={"model": "jev"},
    )
    low_confidence = replace(
        _controlled_response(cost_usd="0.0000042", request_id="primary-request"),
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("business_operations", 0.5),
            ),
        ),
    )
    primary_provider = _Classifier(low_confidence)
    primary = BudgetedTaxonomyClassifier(
        primary_provider, budget, route="jev", paid=True
    )
    fallback_provider = _Classifier(
        replace(
            _controlled_response(cost_usd="0.00001", request_id="fallback-request"),
            usage=ClassifierUsage(
                input_tokens=44,
                output_tokens=9,
                cost_usd=Decimal("0.00001"),
                model="fallback",
                request_id="fallback-request",
            ),
        )
    )
    with pytest.raises(ControlledBackfillRetryableError):
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=primary,
            fallback=_Classifier(
                ClassifierResponse(error=ClassificationError.RATE_LIMIT)
            ),
            apply=False,
            limit=1,
        )
    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback_provider,
        apply=False,
        limit=1,
    )

    assert report.reused == 0
    assert report.model_calls == 1
    assert report.input_tokens == 44
    assert report.output_tokens == 9
    assert report.cost_usd == Decimal("0.00001")
    assert report.tasks[0].request_ids == ("fallback-request",)
    assert report.tasks[0].reused is False
    assert fallback_provider.calls == 1


async def test_controlled_backfill_persists_accepted_tasks_once_per_batch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    for index in range(2):
        await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/batch-persist-{index}-{uuid4().hex}",
        )
    calls: list[tuple[int, int, int]] = []

    async def persist(session, *, tasks, report, cost_usd_by_task, **kwargs):
        del session, kwargs
        calls.append((len(tasks), len(report["tasks"]), len(cost_usd_by_task)))
        return {task.task_id: uuid4() for _, task in tasks}

    monkeypatch.setattr(
        controlled_backfill_module,
        "persist_controlled_taxonomy",
        persist,
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=2,
    )

    assert report.classified == 2
    assert calls == [(2, 2, 2)]


async def test_retryable_completed_decision_replays_without_another_model_call(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/replay-{uuid4().hex}",
    )
    original = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "first-cache",
        primary=_Classifier(_controlled_response(cost_usd="0.02")),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=1,
    )
    replay = replace(original.tasks[0], status="rolled_back")
    forbidden = _Classifier(ClassifierResponse(error=ClassificationError.SCHEMA))

    resumed = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "resume-cache",
        primary=forbidden,
        fallback=forbidden,
        apply=True,
        limit=1,
        resume_tasks=(replay,),
    )
    await session.flush()

    assert forbidden.calls == 0
    assert resumed.classified == 1
    assert resumed.reused == 1
    assert resumed.cost_usd == 0
    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id,
            TaskTaxonomyClassificationRun.status == "accepted",
        )
    )
    assert run is not None
    assert run.cost_usd == Decimal("0.02")


async def test_replayed_shared_evidence_keeps_cost_on_the_charged_task(
    session, users, bundle_storage, tmp_path
) -> None:
    dataset_name = f"example/replay-shared-{uuid4().hex}"
    first = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    assert first.archive_digest is not None
    second = await _publish_task(
        session,
        users["admin"],
        dataset_name=dataset_name,
        archive_digest=first.archive_digest,
    )
    original = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "first-cache",
        primary=_Classifier(_controlled_response(cost_usd="0.02")),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=2,
        task_ids=(first.task_id, second.task_id),
    )
    assert original.tasks[0].evidence_digest == original.tasks[1].evidence_digest
    assert {task.cost_usd for task in original.tasks} == {
        Decimal("0"),
        Decimal("0.02"),
    }
    replay = tuple(replace(task, status="rolled_back") for task in original.tasks)
    forbidden = _Classifier(ClassifierResponse(error=ClassificationError.SCHEMA))

    resumed = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "resume-cache",
        primary=forbidden,
        fallback=forbidden,
        apply=True,
        limit=2,
        task_ids=(first.task_id, second.task_id),
        resume_tasks=replay,
    )
    await session.flush()

    assert forbidden.calls == 0
    assert resumed.cost_usd == 0
    rows = (
        await session.execute(
            sa.select(
                TaskTaxonomyClassificationRun.task_id,
                TaskTaxonomyClassificationRun.cost_usd,
            ).where(
                TaskTaxonomyClassificationRun.task_id.in_(
                    (first.task_id, second.task_id)
                ),
                TaskTaxonomyClassificationRun.status == "accepted",
            )
        )
    ).all()
    assert {task_id: cost for task_id, cost in rows} == {
        UUID(original.tasks[0].task_id): original.tasks[0].cost_usd,
        UUID(original.tasks[1].task_id): original.tasks[1].cost_usd,
    }


async def test_partial_correction_replay_classifies_remaining_task(
    session, users, bundle_storage, tmp_path
) -> None:
    first = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/replay-first-{uuid4().hex}",
    )
    second = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/replay-second-{uuid4().hex}",
    )
    original = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "first-cache",
        primary=_Classifier(_controlled_response(cost_usd="0.02")),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=1,
        task_ids=(first.task_id,),
    )
    replay = replace(original.tasks[0], status="rolled_back")
    primary = _Classifier(_controlled_response(cost_usd="0.03"))

    resumed = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "resume-cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=2,
        task_ids=(first.task_id, second.task_id),
        resume_tasks=(replay,),
    )

    assert resumed.classified == 2
    assert resumed.reused == 1
    assert primary.calls == 1


async def test_reconciliation_reads_assignments_after_backfill_commit(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/reconcile-commit-{uuid4().hex}",
    )
    journal = ControlledTaxonomyJournal(
        tmp_path / "reconcile.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1")},
    )
    rollout_operation_id = uuid4()
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task.task_id)],
            "provider_usage": Decimal("1"),
            "provider_limit_reset": None,
            "rollout_operation_id": str(rollout_operation_id),
        }
    )
    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
        rollout_operation_id=rollout_operation_id,
    )
    assert report.classified == 1
    await session.commit()

    await cli._reconcile_taxonomy_batch(
        session,
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
    )

    assert journal.open_batch is None
    assert journal.processed_tasks == 1
    assert journal.records[-1]["assigned"] == 1
    assert journal.records[-1]["accepted_classifications"] == [
        {
            "task_id": str(task.task_id),
            "classification_id": report.tasks[0].classification_id,
        }
    ]


async def test_reconciliation_does_not_claim_another_operations_assignment(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/reconcile-concurrent-{uuid4().hex}",
    )
    journal_operation_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "reconcile-concurrent.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task.task_id)],
            "provider_usage": Decimal("1"),
            "provider_limit_reset": None,
            "rollout_operation_id": str(journal_operation_id),
        }
    )
    await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
        rollout_operation_id=uuid4(),
    )
    await session.commit()

    await cli._reconcile_taxonomy_batch(
        session,
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
    )

    assert journal.processed_tasks == 0
    assert journal.records[-1]["assigned"] == 1
    assert journal.records[-1]["accepted_task_ids"] == []
    assert journal.records[-1]["accepted_classifications"] == []


async def test_controlled_backfill_prioritizes_current_publications(
    session, users, bundle_storage, tmp_path
) -> None:
    dataset_name = f"example/current-first-{uuid4().hex}"
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    current_task_id = await session.scalar(
        sa.select(CanonicalDatasetTask.task_id).where(
            CanonicalDatasetTask.dataset_id.in_(current_publication_ids())
        )
    )
    assert current_task_id is not None
    primary = _Classifier(_controlled_response())

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=1,
    )

    assert report.selected == 1
    assert primary.requests[0].task_id == str(current_task_id)

    all_task_ids = set(
        await session.scalars(
            sa.select(CanonicalDatasetTask.task_id).where(
                CanonicalDatasetTask.dataset_id.in_(
                    sa.select(CanonicalDatasetPublication.dataset_id).where(
                        CanonicalDatasetPublication.name == dataset_name
                    )
                )
            )
        )
    )
    historical_task_ids = all_task_ids - {current_task_id}
    assert len(historical_task_ids) == 1
    before = await controlled_taxonomy_status(session)
    assert before.current_total == 1
    assert before.current_pending == 1
    assert before.reachable_total == 2
    assert before.reachable_pending == 2
    current_only = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=10,
        scope="current",
    )
    historical_only = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=10,
        scope="historical",
    )

    assert {task.task_id for task in current_only.tasks} == {str(current_task_id)}
    assert {task.task_id for task in historical_only.tasks} == {
        str(next(iter(historical_task_ids)))
    }

    await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=10,
        scope="current",
    )
    current_complete = await controlled_taxonomy_status(session)
    assert current_complete.current_pending == 0
    assert current_complete.reachable_pending == 1
    assert current_complete.complete is False

    await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=10,
        scope="historical",
    )
    all_complete = await controlled_taxonomy_status(session)
    assert all_complete.current_pending == 0
    assert all_complete.reachable_pending == 0
    assert all_complete.complete is True


async def test_frozen_current_worklist_keeps_task_after_publication_moves(
    session, users, bundle_storage, tmp_path
) -> None:
    dataset_name = f"example/frozen-current-{uuid4().hex}"
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    current_task_id = await session.scalar(
        sa.select(CanonicalDatasetTask.task_id).where(
            CanonicalDatasetTask.dataset_id.in_(current_publication_ids()),
            CanonicalDatasetTask.task_id == task.task_id,
        )
    )
    if current_task_id is not None:
        task = await session.scalar(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(
                CanonicalDatasetTask.dataset_id.not_in(current_publication_ids()),
                CanonicalDatasetTask.dataset_id.in_(
                    sa.select(CanonicalDatasetPublication.dataset_id).where(
                        CanonicalDatasetPublication.name == dataset_name
                    )
                ),
            )
        )
        assert task is not None
    assert (
        await session.scalar(
            sa.select(CanonicalDatasetTask.task_id).where(
                CanonicalDatasetTask.dataset_id.in_(current_publication_ids()),
                CanonicalDatasetTask.task_id == task.task_id,
            )
        )
        is None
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
        candidate_task_ids=(task.task_id,),
        scope="current",
    )

    assert report.selected == report.classified == 1
    assert report.tasks[0].task_id == str(task.task_id)
    assert primary.calls == 1


async def test_backfill_persists_versions_with_the_same_harbor_name(
    session, users, bundle_storage, tmp_path
) -> None:
    dataset_name = f"example/versioned-name-{uuid4().hex}"
    first = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
    )
    second = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=dataset_name,
        instruction="Investigate the updated workflow and verify its outcome.",
    )
    first_membership = await session.scalar(
        sa.select(CanonicalDatasetTask).where(
            CanonicalDatasetTask.task_id == first.task_id
        )
    )
    second_membership = await session.scalar(
        sa.select(CanonicalDatasetTask).where(
            CanonicalDatasetTask.task_id == second.task_id
        )
    )
    assert first_membership is not None
    assert second_membership is not None
    second_membership.harbor_name = first_membership.harbor_name
    await session.flush()

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=2,
        candidate_task_ids=(first.task_id, second.task_id),
        scope="all",
    )

    assert report.selected == report.classified == 2
    assert {task.task_id for task in report.tasks} == {
        str(first.task_id),
        str(second.task_id),
    }
    assert all(task.classification_id for task in report.tasks)
    assert len({task.classification_id for task in report.tasks}) == 2
    report_by_task = {UUID(task.task_id): task for task in report.tasks}
    assert len({task.evidence_digest for task in report.tasks}) == 2
    runs = (
        await session.scalars(
            sa.select(TaskTaxonomyClassificationRun).where(
                TaskTaxonomyClassificationRun.task_id.in_(
                    (first.task_id, second.task_id)
                )
            )
        )
    ).all()
    assert len(runs) == 2
    assert all(
        run.evidence_digest == report_by_task[run.task_id].evidence_digest
        and json.loads(run.decision)["evidence_digest"]
        == report_by_task[run.task_id].evidence_digest
        for run in runs
    )


async def test_controlled_backfill_seeded_sample_is_stable_across_current_benchmarks(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(3):
        await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/seeded-{index}-{uuid4().hex}",
        )

    async def sample() -> tuple[str, ...]:
        primary = _Classifier(_controlled_response())
        report = await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=primary,
            fallback=_Classifier(_controlled_response()),
            apply=False,
            limit=2,
            scope="current",
            sample_seed=73,
        )
        assert report.selected == 2
        return tuple(request.task_id for request in primary.requests)

    assert await sample() == await sample()


async def test_controlled_backfill_pages_dry_run_without_reselecting_prior_tasks(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(3):
        await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/dry-page-{index}-{uuid4().hex}",
        )

    first = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=2,
        scope="current",
        sample_seed=73,
    )
    first_ids = tuple(UUID(task.task_id) for task in first.tasks)
    second = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=2,
        exclude_task_ids=first_ids,
        scope="current",
        sample_seed=73,
    )

    assert first.selected == 2
    assert second.selected == 1
    assert {task.task_id for task in first.tasks}.isdisjoint(
        task.task_id for task in second.tasks
    )


async def test_controlled_backfill_records_intent_before_model_calls(
    session, users, bundle_storage, tmp_path
) -> None:
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/intent-{uuid4().hex}",
    )
    recorded: tuple[str, ...] = ()

    class Classifier:
        async def classify(self, request):
            assert recorded == (request.task_id,)
            return _controlled_response()

    async def before_model_calls(task_ids: tuple[str, ...]) -> None:
        nonlocal recorded
        recorded = task_ids

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=Classifier(),
        fallback=Classifier(),
        apply=False,
        limit=1,
        before_model_calls=before_model_calls,
    )

    assert report.selected == 1
    assert recorded == (report.tasks[0].task_id,)


async def test_controlled_backfill_sums_primary_and_fallback_cost(
    session, users, bundle_storage, tmp_path
) -> None:
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/fallback-cost-{uuid4().hex}",
    )
    primary_response = _controlled_response(
        cost_usd="0.0000042", request_id="primary-request"
    )
    primary_response = replace(
        primary_response,
        decisions=tuple(
            replace(decision, primary=replace(decision.primary, confidence=0.5))
            if decision.primary is not None
            else decision
            for decision in primary_response.decisions
        ),
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(primary_response),
        fallback=_Classifier(
            _controlled_response(cost_usd="0.0000108", request_id="fallback-request")
        ),
        apply=False,
        limit=1,
    )

    assert report.classified == report.fallback == 1
    assert report.model_calls == 2
    assert report.cost_usd == Decimal("0.0000150")
    assert report.tasks[0].request_ids == ("primary-request", "fallback-request")


@pytest.mark.parametrize(
    "usage",
    [
        None,
        ClassifierUsage(
            input_tokens=321,
            output_tokens=12,
            model="typesafe/jev-1.13",
            request_id="missing-cost",
        ),
    ],
)
async def test_controlled_backfill_rejects_success_without_cost(
    session, users, bundle_storage, tmp_path, usage
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/missing-cost-{uuid4().hex}",
    )
    response = replace(
        _controlled_response(),
        usage=usage,
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(response),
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
    assert report.cost_complete is False
    assert report.tasks[0].fallback_reason == "accounting_error"
    assert run is not None
    assert run.status == "unresolved"
    assert run.cost_usd is None
    assert task.domain is None


async def test_fallback_with_unknown_primary_cost_stays_unresolved(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/fallback-missing-primary-cost-{uuid4().hex}",
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
        fallback=_Classifier(_controlled_response(cost_usd="0.01")),
        apply=True,
        limit=1,
    )

    assignments = await session.scalars(
        sa.select(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == task.task_id
        )
    )
    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id
        )
    )
    assert report.classified == 0
    assert report.unresolved == 1
    assert report.cost_complete is False
    assert report.tasks[0].fallback_reason == "accounting_error"
    assert list(assignments) == []
    assert run is not None and run.status == "unresolved"
    assert task.domain is None


async def test_controlled_backfill_stops_scheduling_after_cost_limit(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(5):
        task = await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/budget-{index}-{uuid4().hex}",
        )
        task.title = f"Unique budget task {index}"
    await session.flush()
    primary = _Classifier(_controlled_response(cost_usd="0.01"))

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=5,
        concurrency=1,
        max_cost_usd=Decimal("0.015"),
        include_remaining=False,
    )

    assert primary.calls == 2
    assert report.selected == 2
    assert report.cost_usd == Decimal("0.02")


async def test_controlled_backfill_materializes_evidence_concurrently(
    session, users, bundle_storage, tmp_path
) -> None:
    """Controlled backfill materializes evidence concurrently."""
    for index in range(2):
        task = await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/evidence-concurrency-{index}-{uuid4().hex}",
        )
        task.title = f"Evidence concurrency task {index}"
    await session.flush()

    class ConcurrentStorage:
        """A store that holds each task's first read until both have started."""

        def __init__(self) -> None:
            self.calls = 0
            self.both_started = asyncio.Event()

        async def get_prefix(self, digest, max_bytes):
            # Each task's view starts with one 1-byte format check.
            """Read through once both tasks have begun."""
            if max_bytes == 1:
                self.calls += 1
                if self.calls == 2:
                    self.both_started.set()
                await self.both_started.wait()
            return await bundle_storage.get_prefix(digest, max_bytes)

        async def get_bytes(self, digest):
            return await bundle_storage.get_bytes(digest)

    storage = ConcurrentStorage()
    report = await asyncio.wait_for(
        backfill_controlled_taxonomy(
            session,
            storage=storage,
            bundle_root=tmp_path / "cache",
            primary=_Classifier(_controlled_response()),
            fallback=_Classifier(_controlled_response()),
            apply=False,
            limit=2,
            concurrency=2,
            include_remaining=False,
        ),
        timeout=2,
    )

    assert storage.calls == 2
    assert report.selected == 2


async def test_controlled_backfill_limits_budgeted_inflight_requests(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(5):
        task = await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/concurrent-budget-{index}-{uuid4().hex}",
        )
        task.title = f"Unique concurrent budget task {index}"
    await session.flush()
    primary = _Classifier(_controlled_response(cost_usd="0.01"))

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=5,
        concurrency=4,
        max_cost_usd=Decimal("0.005"),
        include_remaining=False,
    )

    assert primary.calls == 1
    assert report.selected == 1
    assert report.cost_usd == Decimal("0.01")


async def test_controlled_backfill_reports_cost_when_assignment_arrives_concurrently(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/concurrent-assignment-{uuid4().hex}",
    )
    original_lock = controlled_backfill_module.lock_task_identities
    assigned = False

    async def assign_during_lock(current_session, identities):
        nonlocal assigned
        await original_lock(current_session, identities)
        if assigned:
            return
        assigned = True
        run = TaskTaxonomyClassificationRun(
            task_id=task.task_id,
            evidence_digest=_digest("concurrent-evidence"),
            taxonomy_version="v1",
            classifier_version="concurrent-classifier",
            provider="test",
            requested_model="test/model",
            resolved_model="test/model",
            status="accepted",
            fallback_reason=None,
            decision="{}",
            cost_usd=Decimal("0.02"),
            report_digest=_digest("concurrent-report"),
        )
        current_session.add(run)
        await current_session.flush()
        current_session.add(
            TaskTaxonomyAssignment(
                task_id=task.task_id,
                taxonomy_version="v1",
                axis="domain",
                term_key="business_operations",
                classification_id=run.classification_id,
                confidence=0.99,
                is_primary=True,
            )
        )
        await current_session.flush()

    monkeypatch.setattr(
        controlled_backfill_module,
        "lock_task_identities",
        assign_during_lock,
    )
    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response(cost_usd="0.01")),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
        include_remaining=False,
    )

    assert report.selected == 1
    assert report.classified == 0
    assert report.cost_usd == Decimal("0.01")
    assert report.model_calls == 1
    assert report.tasks[0].status == "already_assigned"
    assert report.tasks[0].cost_usd == Decimal("0.01")


async def test_controlled_backfill_correction_appends_and_repoints_assignments(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/correction-{uuid4().hex}",
    )
    initial = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
    )
    assert initial.classified == 1
    original_ids = set(
        await session.scalars(
            sa.select(TaskTaxonomyAssignment.classification_id).where(
                TaskTaxonomyAssignment.task_id == task.task_id
            )
        )
    )

    corrected = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(
            _controlled_response(
                capability="analysis_reasoning",
                cost_usd="0.0000050",
                request_id="correction-request",
            )
        ),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
        task_ids=(task.task_id,),
    )
    await session.flush()

    current_ids = set(
        await session.scalars(
            sa.select(TaskTaxonomyAssignment.classification_id).where(
                TaskTaxonomyAssignment.task_id == task.task_id
            )
        )
    )
    run_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TaskTaxonomyClassificationRun)
        .where(TaskTaxonomyClassificationRun.task_id == task.task_id)
    )
    assert corrected.classified == 1
    assert task.category == "Analysis & Reasoning"
    assert current_ids.isdisjoint(original_ids)
    assert run_count == 2


async def test_failed_correction_retains_current_assignments(
    session, users, bundle_storage, tmp_path
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/failed-correction-{uuid4().hex}",
    )
    await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
    )
    assignment_ids = set(
        await session.scalars(
            sa.select(TaskTaxonomyAssignment.classification_id).where(
                TaskTaxonomyAssignment.task_id == task.task_id
            )
        )
    )
    failure = ClassifierResponse(error=ClassificationError.SCHEMA)

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(failure),
        fallback=_Classifier(failure),
        apply=True,
        limit=1,
        task_ids=(task.task_id,),
    )
    await session.flush()

    assert report.unresolved == 1
    assert task.category == "Workflow Execution"
    assert (
        set(
            await session.scalars(
                sa.select(TaskTaxonomyAssignment.classification_id).where(
                    TaskTaxonomyAssignment.task_id == task.task_id
                )
            )
        )
        == assignment_ids
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskTaxonomyClassificationRun)
            .where(TaskTaxonomyClassificationRun.task_id == task.task_id)
        )
        == 2
    )

    unreachable = Task(
        org="example",
        name=f"unreachable-{uuid4().hex}",
        version=1,
        digest=_digest(f"unreachable-{uuid4().hex}"),
        contributor_id=users["admin"],
        title="Unreachable taxonomy task",
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    session.add(unreachable)
    await session.flush()
    session.add(
        TaskTaxonomyClassificationRun(
            task_id=unreachable.task_id,
            evidence_digest=_digest("unreachable-evidence"),
            taxonomy_version="v1",
            classifier_version="openrouter-jev-1.13+structured-fallback-v1",
            provider="openrouter",
            requested_model="typesafe/jev-1.13",
            resolved_model="typesafe/jev-1.13",
            status="unresolved",
            fallback_reason="schema_error",
            decision="{}",
            cost_usd=Decimal("0.01"),
            report_digest=_digest("unreachable-report"),
        )
    )
    await session.flush()

    failed_status = await controlled_taxonomy_status(session)
    assert failed_status.reachable_pending == 0
    assert failed_status.latest_unresolved == 1
    assert failed_status.unresolved_runs == 1
    assert failed_status.unknown_cost_runs == 1
    assert failed_status.complete is False

    accepted_retry = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=1,
        task_ids=(task.task_id,),
    )
    assert accepted_retry.classified == 1
    accepted_status = await controlled_taxonomy_status(session)
    assert accepted_status.latest_unresolved == 0
    assert accepted_status.unknown_cost_runs == 1
    assert accepted_status.complete is True


async def test_correction_refuses_unknown_task_before_model_work(
    session, bundle_storage, tmp_path
) -> None:
    primary = _Classifier(_controlled_response())

    with pytest.raises(
        ValueError, match="correction tasks must be reachable benchmark references"
    ):
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=primary,
            fallback=_Classifier(_controlled_response()),
            apply=True,
            limit=1,
            task_ids=(uuid4(),),
        )

    assert primary.calls == 0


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


@pytest.mark.parametrize(
    "storage_error",
    [TimeoutError("object store timeout"), ServiceUnavailable("GCS unavailable")],
)
async def test_controlled_backfill_propagates_transient_storage_failures(
    session, users, tmp_path, storage_error
) -> None:
    task = await _publish_task(
        session,
        users["admin"],
        dataset_name=f"example/transient-evidence-{uuid4().hex}",
        archive_digest=_digest("transient-archive"),
    )

    class TransientStorage:
        async def get_prefix(self, digest, max_bytes):
            del digest, max_bytes
            raise storage_error

        def is_transient(self, error: BaseException) -> bool:
            """Answers as the GCS adapter does: a provider 5xx is transient."""
            return isinstance(error, ServiceUnavailable)

    with pytest.raises(
        ControlledBackfillRetryableError,
        match="evidence storage is unavailable",
    ):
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


async def test_controlled_backfill_uses_fallback_after_zero_cost_route_rejection(
    session, users, bundle_storage, tmp_path
) -> None:
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/schema-fallback-{uuid4().hex}",
    )
    primary = _Classifier(
        ClassifierResponse(
            error=ClassificationError.SCHEMA,
            usage=ClassifierUsage(cost_usd=Decimal(0), model="typesafe/jev-1.13"),
        )
    )
    fallback_response = _controlled_response(cost_usd="0.01")
    assert fallback_response.usage is not None
    fallback = _Classifier(
        replace(
            fallback_response,
            usage=replace(
                fallback_response.usage,
                model="openai/gpt-5.4-mini",
            ),
        )
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=fallback,
        apply=True,
        limit=1,
    )

    assert report.classified == 1
    assert report.fallback == 1
    assert report.cost_complete is True
    assert report.cost_usd == Decimal("0.01")
    assert primary.calls == fallback.calls == 1


async def test_without_a_fallback_jev_commits_its_own_low_confidence_answer(
    session, users, bundle_storage, tmp_path
) -> None:
    """With no fallback, a low-confidence Jev answer is committed as its best guess."""
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/jev-decides-{uuid4().hex}",
    )
    confident = _controlled_response()
    weak = replace(
        confident,
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("business_operations", 0.55),
            ),
            *confident.decisions[1:],
        ),
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=_Classifier(weak),
        fallback=None,
        apply=True,
        limit=1,
    )

    assert (report.classified, report.unresolved) == (1, 0)
    assert report.tasks[0].fallback_reason == "low_confidence_best_guess"
    assert report.tasks[0].resolved_model == "typesafe/jev-1.13"


async def test_without_a_fallback_an_outright_jev_failure_stays_unresolved(
    session, users, bundle_storage, tmp_path
) -> None:
    """With no fallback, an unusable Jev answer leaves the task unresolved."""
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/jev-unusable-{uuid4().hex}",
    )
    primary = _Classifier(
        ClassifierResponse(
            error=ClassificationError.SCHEMA,
            usage=ClassifierUsage(cost_usd=Decimal(0), model="typesafe/jev-1.13"),
        )
    )

    report = await backfill_controlled_taxonomy(
        session,
        storage=bundle_storage,
        bundle_root=tmp_path / "cache",
        primary=primary,
        fallback=None,
        apply=True,
        limit=1,
    )

    assert (report.classified, report.unresolved) == (0, 1)
    assert report.tasks[0].fallback_reason == "schema_error"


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
    schema = _Classifier(
        ClassifierResponse(
            error=ClassificationError.SCHEMA,
            usage=ClassifierUsage(
                input_tokens=20,
                output_tokens=2,
                cost_usd=Decimal("0.01"),
                model="typesafe/jev-1.13",
                request_id="schema-response",
            ),
        )
    )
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


@pytest.mark.parametrize("exhausted_route", ["primary", "fallback"])
async def test_controlled_backfill_aborts_when_provider_credits_are_exhausted(
    session, users, bundle_storage, tmp_path, exhausted_route
) -> None:
    task = await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/credits-{exhausted_route}-{uuid4().hex}",
    )
    exhausted = _Classifier(
        ClassifierResponse(
            error=ClassificationError.PERMANENT,
            usage=ClassifierUsage(cost_usd=Decimal(0), model="typesafe/jev-1.13"),
            credits_exhausted=True,
        )
    )
    schema = _Classifier(
        ClassifierResponse(
            error=ClassificationError.SCHEMA,
            usage=ClassifierUsage(
                input_tokens=20,
                output_tokens=2,
                cost_usd=Decimal("0.01"),
                model="typesafe/jev-1.13",
                request_id="schema-response",
            ),
        )
    )
    primary, fallback = (
        (exhausted, schema) if exhausted_route == "primary" else (schema, exhausted)
    )

    with pytest.raises(ControlledBackfillRetryableError, match="credits exhausted"):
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


async def test_retryable_batch_reports_completed_request_cost(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(2):
        await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/retry-cost-{index}-{uuid4().hex}",
        )
    primary = _SuccessThenRateLimitClassifier()

    with pytest.raises(ControlledBackfillRetryableError) as raised:
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=primary,
            fallback=_Classifier(_controlled_response()),
            apply=True,
            limit=2,
            concurrency=2,
        )

    assert primary.calls == 2
    assert raised.value.cost_usd == Decimal("0.0000042")
    assert raised.value.cost_complete is True
    assert len(raised.value.tasks) == 1
    assert raised.value.tasks[0].status == "rolled_back"
    assert raised.value.tasks[0].request_ids == ("completed-before-limit",)


async def test_retryable_batch_keeps_every_concurrent_rate_limit_audit_entry(
    session, users, bundle_storage, tmp_path
) -> None:
    for index in range(2):
        await _publish_controlled_task(
            session,
            users["admin"],
            bundle_storage,
            tmp_path,
            dataset_name=f"example/concurrent-rate-{index}-{uuid4().hex}",
        )
    primary_response = _controlled_response(cost_usd="0.01")
    primary_response = replace(
        primary_response,
        decisions=tuple(
            replace(decision, primary=replace(decision.primary, confidence=0.5))
            if decision.primary is not None
            else decision
            for decision in primary_response.decisions
        ),
    )
    fallback = _ConcurrentFallbackRateLimitClassifier()

    with pytest.raises(ControlledBackfillRetryableError) as raised:
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=_Classifier(primary_response),
            fallback=fallback,
            apply=True,
            limit=2,
            concurrency=2,
        )

    assert fallback.calls == 2
    assert len(raised.value.tasks) == 2
    assert len({task.task_id for task in raised.value.tasks}) == 2
    assert raised.value.cost_usd == Decimal("0.02")


async def test_fallback_rate_limit_preserves_primary_cost_and_retry_hint(
    session, users, bundle_storage, tmp_path
) -> None:
    await _publish_controlled_task(
        session,
        users["admin"],
        bundle_storage,
        tmp_path,
        dataset_name=f"example/fallback-rate-cost-{uuid4().hex}",
    )
    primary_response = _controlled_response(cost_usd="0.01")
    primary_response = replace(
        primary_response,
        decisions=tuple(
            replace(decision, primary=replace(decision.primary, confidence=0.5))
            if decision.primary is not None
            else decision
            for decision in primary_response.decisions
        ),
    )
    limited = ClassifierResponse(
        error=ClassificationError.RATE_LIMIT,
        retry_after_seconds=7,
    )

    with pytest.raises(ControlledBackfillRetryableError) as raised:
        await backfill_controlled_taxonomy(
            session,
            storage=bundle_storage,
            bundle_root=tmp_path / "cache",
            primary=_Classifier(primary_response),
            fallback=_Classifier(limited),
            apply=True,
            limit=1,
        )

    assert raised.value.retry_after_seconds == 7
    assert raised.value.cost_usd == Decimal("0.01")
    assert raised.value.tasks[0].status == "rolled_back"
    assert raised.value.tasks[0].model_calls == 2


async def test_controlled_backfill_blocks_unknown_primary_cost_before_fallback(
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

    primary = _Classifier(unavailable)
    fallback = _Classifier(unavailable)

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
    assert report.cost_complete is False
    assert primary.calls == 1
    assert fallback.calls == 0
    run = await session.scalar(
        sa.select(TaskTaxonomyClassificationRun).where(
            TaskTaxonomyClassificationRun.task_id == task.task_id
        )
    )
    assert run is not None
    assert run.cost_usd is None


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
