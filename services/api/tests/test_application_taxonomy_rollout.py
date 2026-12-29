"""Application-budget rollout stages share costs and reuse sampled answers."""

import json
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import SecretStr

import ge_api.services.application_taxonomy_rollout as rollout
from ge_api import cli
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillInvalidSelection,
)
from ge_api.services.controlled_taxonomy_reports import (
    ControlledBackfillReport,
    ControlledBackfillTaskReport,
    ControlledTaxonomyStatus,
)
from ge_api.settings import ApiSettings
from ge_core.task_taxonomy import ClassifierResponse, ClassifierUsage, TaxonomyEvidence


@pytest.mark.parametrize(
    "failure,expected",
    [
        (None, 3),
        ("budget", 5),
        ("budget_empty", 5),
        ("accounting", 7),
        ("unresolved", 4),
        ("retryable", 75),
        ("skip", 3),
        ("recover", 3),
        ("reconcile", 3),
    ],
)
async def test_application_stages_reuse_sampled_calls_without_provider_cap(
    monkeypatch, tmp_path, failure, expected
):
    """A sample and apply stage share a budget without fetching shared-key usage."""
    task_id = uuid4()
    calls = []

    class Provider:
        """A counted paid provider response."""

        async def classify(self, request):
            """Return an exact cost for the one paid request."""
            calls.append(request)
            return ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.2")))

    class Session:
        """An empty assignment read for the apply-stage boundary."""

        async def scalars(self, statement):
            """Leave the sample task eligible for application."""
            if failure == "skip":
                return [task_id]
            if failure == "recover" and "task_taxonomy_classification_runs" in str(
                statement
            ):
                assert "accepted" in statement.compile().params.values()
                return [task_id]
            return []

    class Lease:
        """An owned taxonomy lease with direct await semantics."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Supply the same fake database boundary to each stage."""
        yield Session()

    async def candidates(session, **kwargs):
        """Select the same task before and after the sample."""
        return (task_id,)

    async def backfill(session, *, primary, apply, **kwargs):
        """Exercise the real budget wrapper inside the stage runner."""
        response = await primary.classify(
            TaxonomyEvidence(str(task_id), "sample", instructions="same evidence")
        )
        if failure == "budget":
            raise rollout.TaxonomyBudgetExhausted()
        if failure == "budget_empty":
            return ControlledBackfillReport(apply, 0, 0, 0, 0, 0, 0)
        if failure == "retryable":
            raise rollout.ControlledBackfillRetryableError(
                "retry", retry_after_seconds=1
            )
        task = ControlledBackfillTaskReport(
            str(task_id),
            "sha256:" + "0" * 64,
            "unresolved" if failure == "unresolved" else "accepted",
            "jev",
            None,
            False,
            1,
            0,
            0,
            response.usage.cost_usd,
            failure != "accounting",
            (),
            (),
        )
        return ControlledBackfillReport(
            apply,
            1,
            0 if failure == "unresolved" else 1,
            0,
            0,
            int(failure == "unresolved"),
            0,
            cost_usd=response.usage.cost_usd,
            cost_complete=failure != "accounting",
            tasks=(task,),
        )

    async def status(session):
        """Leave historical tasks pending so stage completion remains distinct."""
        return ControlledTaxonomyStatus(
            2,
            1,
            1,
            2,
            1,
            1,
            1,
            0,
            int(failure in {"accounting", "unresolved", "budget"}),
            0,
            0,
            Decimal(0),
        )

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout, "OpenRouterJevTaxonomyClassifier", lambda *args, **kwargs: Provider()
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: Provider())
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
        taxonomy_subscription_max_concurrency=2,
        taxonomy_subscription_timeout_seconds=180,
    )
    for apply, name in [(False, "sample"), (True, "canary")]:
        args = cli.build_parser().parse_args(
            [
                "controlled-taxonomy-backfill",
                "--report-json",
                str(tmp_path / f"{name}.jsonl"),
                "--budget-mode",
                "application",
                "--budget-ledger",
                str(tmp_path / "budget.jsonl"),
                "--total-cost-usd",
                "0.1" if failure == "budget_empty" else "10",
                "--max-cost-usd",
                "1",
                "--max-tasks",
                "1",
                "--current-only",
                *(["--apply"] if apply else []),
            ]
        )
        if failure == "recover" and apply:
            header = rollout.read_records(tmp_path / "sample.jsonl")[0]
            header["identity"]["apply"] = True
            rollout.append_record(args.report_json, header)
            rollout.append_record(
                args.report_json,
                {
                    "type": "started",
                    "operation_id": str(uuid4()),
                    "task_ids": [str(task_id)],
                },
            )
        if failure == "reconcile" and apply:
            header = rollout.read_records(args.budget_ledger)[0]
            budget = rollout.ApplicationTaxonomyBudget(
                args.budget_ledger, limit=Decimal(10), identity=header["identity"]
            )
            pending = budget.start("unknown-digest", "jev", paid=True)
            args.reconcile_request = pending["id"]
            args.reconciled_cost_usd = Decimal("0.01")
            args.reconciliation_evidence = "receipt-reference"
        result = await rollout.run_application_taxonomy_rollout(
            args,
            settings=settings,
            core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
            secret="shared-test-key",
            commit_sha="a" * 40,
            lease=Lease(),
            storage=object(),
        )
        if not apply and failure is None:
            assert rollout.read_records(args.report_json)[-1]["processed_tasks"] == 1
        assert result == expected
    assert len(calls) == 1
    budget = rollout.read_records(tmp_path / "budget.jsonl")
    assert [
        record["cost_usd"] for record in budget if record["type"] == "completed"
    ] == (["0.2", "0.01"] if failure == "reconcile" else ["0.2"])


def test_application_budget_is_explicit_and_provider_mode_remains_default(tmp_path):
    """Existing callers retain the capped-provider protocol."""
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--max-tasks",
            "1",
            "--max-cost-usd",
            "1",
        ]
    )
    assert args.budget_mode == "provider"
    assert args.budget_ledger is None


def test_sampling_scope_is_shared_between_budget_modes(tmp_path):
    """A bare dry run samples current publications in either budget mode."""
    for mode in ["provider", "application"]:
        args = cli.build_parser().parse_args(
            [
                "controlled-taxonomy-backfill",
                "--report-json",
                str(tmp_path / "sample.jsonl"),
                "--max-tasks",
                "1",
                "--max-cost-usd",
                "1",
                "--budget-mode",
                mode,
            ]
        )
        assert rollout.taxonomy_scope(args) == "current"


async def test_resumes_count_distinct_finished_tasks_not_attempts(
    monkeypatch, tmp_path
):
    """Repeated unresolved attempts leave quota for distinct frozen tasks."""
    task_ids = [uuid4() for _ in range(4)]
    batches = []
    outcomes = [
        ["accepted", "unresolved"],
        ["accepted", "accepted"],
        ["unresolved"],
        ["accepted"],
    ]

    class Session:
        """Return no pre-existing assignments or recovered classifications."""

        async def scalars(self, statement):
            """Keep the frozen tasks eligible in each attempt."""
            return []

    class Lease:
        """Allow the runner to execute guarded work directly."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Freeze all four tasks once for this apply stage."""
        return tuple(task_ids)

    async def backfill(session, *, candidate_task_ids, apply, **kwargs):
        """Return the planned mix of accepted and unresolved task outcomes."""
        selected = tuple(candidate_task_ids)
        batches.append(selected)
        statuses = outcomes[len(batches) - 1]
        tasks = tuple(
            ControlledBackfillTaskReport(
                str(task_id),
                "sha256:" + "0" * 64,
                status,
                "jev",
                None,
                False,
                1,
                0,
                0,
                Decimal(0),
                True,
                (),
                (),
            )
            for task_id, status in zip(selected, statuses, strict=True)
        )
        return ControlledBackfillReport(
            apply,
            len(selected),
            sum(task.status == "accepted" for task in tasks),
            0,
            0,
            sum(task.status == "unresolved" for task in tasks),
            0,
            cost_usd=Decimal(0),
            cost_complete=True,
            tasks=tasks,
        )

    async def status(session):
        """Keep global completion separate from stage progress."""
        return ControlledTaxonomyStatus(4, 0, 4, 4, 0, 4, 4, 0, 1, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout,
        "OpenRouterJevTaxonomyClassifier",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: SimpleNamespace())
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
        taxonomy_subscription_max_concurrency=2,
        taxonomy_subscription_timeout_seconds=180,
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "10",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "4",
            "--batch-size",
            "2",
            "--retry-unresolved",
            "--apply",
            "--current-only",
        ]
    )
    for _ in range(4):
        await rollout.run_application_taxonomy_rollout(
            args,
            settings=settings,
            core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
            secret="shared-test-key",
            commit_sha="a" * 40,
            lease=Lease(),
            storage=object(),
        )

    assert batches == [
        tuple(task_ids[:2]),
        tuple(task_ids[2:4]),
        tuple(task_ids[1:2]),
        tuple(task_ids[1:2]),
    ]
    records = rollout.read_records(args.report_json)
    batch_records = [record for record in records if record.get("type") == "batch"]
    assert [record["attempted"] for record in batch_records] == [2, 2, 1, 1]
    assert [record["processed"] for record in batch_records] == [1, 2, 0, 1]
    assert records[-1]["processed_tasks"] == 4
    assert set(
        task_id
        for record in records
        for task_id in record.get("completed_task_ids", [])
    ) == {str(task_id) for task_id in task_ids}


async def test_application_stage_identity_includes_concurrency(monkeypatch, tmp_path):
    """A resume cannot change the stage's documented concurrency setting."""
    task_id = uuid4()

    class Session:
        """Return no assignments for the sample task."""

        async def scalars(self, statement):
            """Keep the task available."""
            return []

    class Lease:
        """Allow direct execution of guarded work."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Return the one frozen task."""
        return (task_id,)

    async def backfill(session, *, apply, **kwargs):
        """Finish the one task without provider calls."""
        task = ControlledBackfillTaskReport(
            str(task_id),
            "sha256:" + "0" * 64,
            "accepted",
            "jev",
            None,
            False,
            1,
            0,
            0,
            Decimal(0),
            True,
            (),
            (),
        )
        return ControlledBackfillReport(
            apply,
            1,
            1,
            0,
            0,
            0,
            0,
            cost_usd=Decimal(0),
            cost_complete=True,
            tasks=(task,),
        )

    async def status(session):
        """Keep global completion separate from stage progress."""
        return ControlledTaxonomyStatus(1, 0, 1, 1, 0, 1, 1, 0, 0, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout,
        "OpenRouterJevTaxonomyClassifier",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: SimpleNamespace())
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
        taxonomy_subscription_max_concurrency=2,
        taxonomy_subscription_timeout_seconds=180,
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "10",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
            "--apply",
            "--current-only",
        ]
    )
    call = dict(
        args=args,
        settings=settings,
        core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
        secret="shared-test-key",
        commit_sha="a" * 40,
        lease=Lease(),
        storage=object(),
    )
    await rollout.run_application_taxonomy_rollout(**call)
    args.concurrency += 1

    with pytest.raises(rollout.ControlledTaxonomyAccountingBlocked, match="identity"):
        await rollout.run_application_taxonomy_rollout(**call)


@pytest.mark.parametrize(
    "invalid", ["mode", "missing_budget", "same_path", "partial_reconciliation"]
)
async def test_application_preflight_errors_are_invalid_selection(invalid, tmp_path):
    """Reject bad invocation settings as user errors before opening the ledger."""
    report_path = tmp_path / "stage.jsonl"
    ledger_path = tmp_path / "budget.jsonl"
    args = SimpleNamespace(
        task_id=None,
        budget_ledger=ledger_path,
        total_cost_usd=Decimal("10"),
        report_json=report_path,
        reconcile_request=None,
        reconciled_cost_usd=None,
        reconciliation_evidence=None,
    )
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
    )
    if invalid == "mode":
        settings.taxonomy_fallback_transport = "provider"
    elif invalid == "missing_budget":
        args.budget_ledger = None
    elif invalid == "same_path":
        args.budget_ledger = report_path
    else:
        args.reconcile_request = "request-id"

    with pytest.raises(ControlledBackfillInvalidSelection):
        await rollout.run_application_taxonomy_rollout(
            args,
            settings=settings,
            core=SimpleNamespace(),
            secret="shared-test-key",
            commit_sha="a" * 40,
            lease=SimpleNamespace(),
            storage=object(),
        )


async def test_fresh_tasks_precede_persisted_unresolved_retries(monkeypatch, tmp_path):
    """Normal resumes exhaust fresh work before an explicit unresolved retry."""
    unresolved_ids = [uuid4(), uuid4()]
    fresh_ids = [uuid4(), uuid4()]
    batches = []
    outcomes = [
        ["unresolved", "unresolved"],
        ["accepted", "accepted"],
        ["accepted", "accepted"],
    ]

    class Session:
        """Return no assignments or recovered classifications."""

        async def scalars(self, statement):
            """Keep all frozen tasks available."""
            return []

    class Lease:
        """Allow the runner to execute guarded operations directly."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Freeze the unresolved front tasks and fresh backlog once."""
        return tuple(unresolved_ids + fresh_ids)

    async def backfill(session, *, candidate_task_ids, apply, **kwargs):
        """Return permanent unresolved tasks, then accepted tasks."""
        selected = tuple(candidate_task_ids)
        batches.append(selected)
        outcomes_for_batch = outcomes[len(batches) - 1]
        tasks = tuple(
            ControlledBackfillTaskReport(
                str(task_id),
                "sha256:" + "0" * 64,
                outcome,
                "jev",
                None,
                False,
                1,
                0,
                0,
                Decimal(0),
                True,
                (),
                (),
            )
            for task_id, outcome in zip(selected, outcomes_for_batch, strict=True)
        )
        return ControlledBackfillReport(
            apply,
            len(selected),
            sum(task.status == "accepted" for task in tasks),
            0,
            0,
            sum(task.status == "unresolved" for task in tasks),
            0,
            cost_usd=Decimal(0),
            cost_complete=True,
            tasks=tasks,
        )

    async def status(session):
        """Leave unresolved state absent from global dry-run status."""
        return ControlledTaxonomyStatus(4, 4, 0, 4, 4, 0, 4, 0, 0, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout,
        "OpenRouterJevTaxonomyClassifier",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: SimpleNamespace())
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
        taxonomy_subscription_max_concurrency=2,
        taxonomy_subscription_timeout_seconds=180,
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "10",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "4",
            "--batch-size",
            "2",
            "--apply",
            "--current-only",
        ]
    )
    call = dict(
        args=args,
        settings=settings,
        core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
        secret="shared-test-key",
        commit_sha="a" * 40,
        lease=Lease(),
        storage=object(),
    )
    assert await rollout.run_application_taxonomy_rollout(**call) == 4
    assert await rollout.run_application_taxonomy_rollout(**call) == 4
    assert batches == [tuple(unresolved_ids), tuple(fresh_ids)]

    args.retry_unresolved = True
    assert await rollout.run_application_taxonomy_rollout(**call) == 0
    assert batches == [tuple(unresolved_ids), tuple(fresh_ids), tuple(unresolved_ids)]
    records = rollout.read_records(args.report_json)
    assert records[-1]["processed_tasks"] == 4
    assert [
        record["processed"] for record in records if record.get("type") == "batch"
    ] == [0, 2, 2]


@pytest.mark.parametrize(
    "global_exhausted,expected_calls,expected_replays,expected_processed,total_cost",
    [
        (False, 1, [False, True], 2, "0.4"),
        (True, 0, [True], 1, "0.2"),
    ],
)
async def test_cached_decision_completes_after_budget_exhaustion(
    monkeypatch,
    tmp_path,
    global_exhausted,
    expected_calls,
    expected_replays,
    expected_processed,
    total_cost,
):
    """Cached decisions replay after either stage or cumulative budget exhaustion."""
    cached_id, fresh_id = uuid4(), uuid4()
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
        taxonomy_subscription_max_concurrency=2,
        taxonomy_subscription_timeout_seconds=180,
    )
    secret = "shared-test-key"
    identity = {
        "taxonomy_version": rollout.TAXONOMY_REGISTRY.version,
        "classifier_version": rollout.TAXONOMY_CLASSIFIER_VERSION,
        "primary_model": rollout.OPENROUTER_JEV_MODEL,
        "confidence_bar": rollout.TAXONOMY_CONFIDENCE_BAR,
        "fallback_routes": settings.taxonomy_subscription_fallback_routes,
        "key_digest": rollout.hashlib.sha256(secret.encode()).hexdigest(),
    }
    ledger_path = tmp_path / "budget.jsonl"

    class SeedProvider:
        """Create one durable response before the stage starts."""

        async def classify(self, request):
            """Return a paid response with measurable usage."""
            return ClassifierResponse(
                usage=ClassifierUsage(
                    input_tokens=5,
                    output_tokens=2,
                    cost_usd=Decimal("0.2"),
                )
            )

    budget = rollout.ApplicationTaxonomyBudget(
        ledger_path, limit=Decimal(total_cost), identity=identity
    )
    seed = rollout.BudgetedTaxonomyClassifier(
        SeedProvider(), budget, route=rollout.OPENROUTER_JEV_MODEL, paid=True
    )
    await seed.classify(
        TaxonomyEvidence(
            str(cached_id), "benchmark", title="cached evidence", instructions="same"
        )
    )
    paid_calls = []
    seen_replays = []

    class Session:
        """Return no existing assignment or recoverable classification."""

        async def scalars(self, statement):
            """Keep each selected task eligible."""
            return []

    class Lease:
        """Allow the runner to execute guarded operations directly."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(session_settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Freeze optional fresh work ahead of the cached task."""
        return (cached_id,) if global_exhausted else (fresh_id, cached_id)

    class FreshProvider:
        """Count only genuinely new paid requests."""

        async def classify(self, request):
            """Return a fresh response for the first task only."""
            paid_calls.append(request)
            return ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.2")))

    async def backfill(session, *, primary, candidate_task_ids, apply, **kwargs):
        """Classify one task and record its accepted report."""
        task_id = candidate_task_ids[0]
        evidence = TaxonomyEvidence(
            str(task_id),
            "benchmark",
            title="cached evidence" if task_id == cached_id else "fresh evidence",
            instructions="same",
        )
        response = await primary.classify(evidence)
        seen_replays.append(response.replayed)
        task = ControlledBackfillTaskReport(
            str(task_id),
            "sha256:" + "0" * 64,
            "accepted",
            "jev",
            None,
            False,
            1,
            0,
            0,
            response.usage.cost_usd,
            True,
            (),
            (),
        )
        return ControlledBackfillReport(
            apply,
            1,
            1,
            0,
            0,
            0,
            0,
            cost_usd=response.usage.cost_usd,
            cost_complete=True,
            tasks=(task,),
        )

    async def status(session):
        """Report full completion after both task decisions commit."""
        return ControlledTaxonomyStatus(2, 2, 0, 2, 2, 0, 2, 0, 0, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout,
        "OpenRouterJevTaxonomyClassifier",
        lambda *args, **kwargs: FreshProvider(),
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: SimpleNamespace())
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(ledger_path),
            "--total-cost-usd",
            total_cost,
            "--max-cost-usd",
            "0.2",
            "--max-tasks",
            str(expected_processed),
            "--batch-size",
            "1",
            "--apply",
            "--current-only",
        ]
    )

    result = await rollout.run_application_taxonomy_rollout(
        args,
        settings=settings,
        core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
        secret=secret,
        commit_sha="a" * 40,
        lease=Lease(),
        storage=object(),
    )

    assert result == 0
    assert len(paid_calls) == expected_calls
    assert seen_replays == expected_replays
    assert (
        rollout.read_records(args.report_json)[-1]["processed_tasks"]
        == expected_processed
    )


async def test_retryable_journal_keeps_task_audit_and_primary_cache(
    monkeypatch, tmp_path
):
    """A fallback retry journals task metrics while primary answers replay free."""
    task_id = uuid4()
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
        taxonomy_subscription_max_concurrency=2,
        taxonomy_subscription_timeout_seconds=180,
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "10",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
            "--apply",
            "--current-only",
        ]
    )
    evidence = TaxonomyEvidence(str(task_id), "same evidence", instructions="same")
    primary_calls = []
    replayed = []
    backfill_calls = []

    class Session:
        """Return no existing assignments or recoverable classifications."""

        async def scalars(self, statement):
            """Keep the task eligible after a retryable fallback failure."""
            return []

    class Lease:
        """Allow the runner to execute guarded operations directly."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(session_settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Freeze the one task that fallback will retry."""
        return (task_id,)

    class PrimaryProvider:
        """Return one paid primary answer with token metrics."""

        async def classify(self, request):
            """Record the uncached primary call."""
            primary_calls.append(request)
            return ClassifierResponse(
                usage=ClassifierUsage(
                    input_tokens=12,
                    output_tokens=4,
                    cost_usd=Decimal("0.03"),
                )
            )

    class FallbackProvider:
        """Fail once so the runner writes a retryable audit record."""

        async def classify(self, request):
            """Raise the temporary provider failure."""
            raise RuntimeError("fallback unavailable")

    async def backfill(session, *, primary, fallback, apply, **kwargs):
        """Persist primary metrics on retryable error and replay them next time."""
        backfill_calls.append(True)
        response = await primary.classify(evidence)
        replayed.append(response.replayed)
        if len(backfill_calls) == 1:
            task = ControlledBackfillTaskReport(
                str(task_id),
                "sha256:" + "0" * 64,
                "unresolved",
                "jev",
                "provider_rejected",
                False,
                2,
                12,
                4,
                Decimal("0.03"),
                True,
                ("primary-request", "fallback-request"),
                (),
            )
            with pytest.raises(RuntimeError):
                await fallback.classify(evidence)
            raise rollout.ControlledBackfillRetryableError(
                "retry fallback", tasks=(task,), retry_after_seconds=1
            )
        task = ControlledBackfillTaskReport(
            str(task_id),
            "sha256:" + "0" * 64,
            "accepted",
            "jev",
            None,
            False,
            1,
            response.usage.input_tokens,
            response.usage.output_tokens,
            response.usage.cost_usd,
            True,
            (),
            (),
        )
        return ControlledBackfillReport(
            apply,
            1,
            1,
            0,
            0,
            0,
            0,
            cost_usd=response.usage.cost_usd,
            cost_complete=True,
            tasks=(task,),
        )

    async def status(session):
        """Report completion after the cached primary answer is accepted."""
        return ControlledTaxonomyStatus(1, 1, 0, 1, 1, 0, 1, 0, 0, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout,
        "OpenRouterJevTaxonomyClassifier",
        lambda *args, **kwargs: PrimaryProvider(),
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: FallbackProvider())
    call = dict(
        args=args,
        settings=settings,
        core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
        secret="shared-test-key",
        commit_sha="a" * 40,
        lease=Lease(),
        storage=object(),
    )

    assert await rollout.run_application_taxonomy_rollout(**call) == 75
    retry_record = next(
        record
        for record in rollout.read_records(args.report_json)
        if record.get("type") == "retryable"
    )
    assert retry_record["tasks"][0]["request_ids"] == [
        "primary-request",
        "fallback-request",
    ]
    assert retry_record["tasks"][0]["input_tokens"] == 12
    assert retry_record["tasks"][0]["output_tokens"] == 4
    assert retry_record["tasks"][0]["cost_usd"] == "0.03"

    assert await rollout.run_application_taxonomy_rollout(**call) == 0
    assert len(primary_calls) == 1
    assert replayed == [False, True]


async def test_application_mode_with_no_fallback_gives_the_backfill_none(
    monkeypatch, tmp_path
):
    """Jev decides, at the address the stage was given: the stage names no fallback
    route and the backfill gets none."""
    task_id = uuid4()
    seen = {}

    class Lease:
        """An owned taxonomy lease with direct await semantics."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    class Session:
        """No task is assigned yet."""

        async def scalars(self, statement):
            """Leave the task eligible."""
            return []

    @asynccontextmanager
    async def sessions(settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Select one task."""
        return (task_id,)

    async def backfill(session, *, fallback, apply, **kwargs):
        """Record the fallback the stage built."""
        seen["fallback"] = fallback
        return ControlledBackfillReport(apply, 0, 0, 0, 0, 0, 0)

    async def status(session):
        """Leave the backlog pending."""
        return ControlledTaxonomyStatus(1, 0, 1, 1, 0, 1, 0, 0, 0, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout,
        "OpenRouterJevTaxonomyClassifier",
        lambda client, **kwargs: seen.update(jev=kwargs),
    )
    settings = SimpleNamespace(
        taxonomy_fallback_transport="none",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "10",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
            "--current-only",
            "--apply",
        ]
    )

    await rollout.run_application_taxonomy_rollout(
        args,
        settings=settings,
        core=SimpleNamespace(bundle_root=tmp_path / "bundles"),
        secret="shared-test-key",
        gateway_url="https://gateway.example/k/main_open_router",
        commit_sha="a" * 40,
        lease=Lease(),
        storage=object(),
    )

    header = json.loads((tmp_path / "stage.jsonl").read_text().splitlines()[0])
    assert header["identity"]["fallback_routes"] == "none"
    assert seen["fallback"] is None
    assert seen["jev"] == {
        "api_key": "shared-test-key",
        "gateway_url": "https://gateway.example/k/main_open_router",
    }


GATEWAY_URL = "https://gateway.example/k/main_open_router"
RAW, SE = SecretStr("raw-openrouter-key"), SecretStr("ge-sk-id.secret")


def _cli_settings(raw, url, key):
    """The classifier settings one command reads, and nothing else."""
    return SimpleNamespace(
        taxonomy_openrouter_api_key=raw,
        taxonomy_gateway_url=url,
        taxonomy_gateway_key=key,
    )


async def _backfill(monkeypatch, tmp_path, settings, mode):
    """Run the backfill command up to its budget mode; returns its exit and calls."""
    calls = {}

    @asynccontextmanager
    async def scope(settings):
        """Supply the fake database and lock boundary."""
        yield True

    async def user(session, user_id):
        """An admin row."""
        return SimpleNamespace(is_admin=True)

    async def application(args, *, secret, gateway_url, **kwargs):
        """Record what the application stage would call with."""
        calls["application"] = (secret, gateway_url)
        return 0

    async def metadata(client, *, api_key):
        """Record whose balance was asked, then stop the command."""
        calls["balance"] = api_key
        raise cli.ControlledTaxonomyRolloutRefused("stop here")

    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_taxonomy_rollout_lock", scope)
    monkeypatch.setattr(cli, "_ensure_user", user)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "a" * 40)
    monkeypatch.setattr(cli, "build_object_storage", lambda core: object())
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(rollout, "run_application_taxonomy_rollout", application)
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "stage.jsonl"),
            "--budget-mode",
            mode,
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
        ]
    )
    return await cli._run_controlled_taxonomy_backfill(args), calls


@pytest.mark.parametrize(
    ("settings", "sent"),
    [
        ((RAW, None, None), ("raw-openrouter-key", None)),
        ((RAW, GATEWAY_URL, SE), ("ge-sk-id.secret", GATEWAY_URL)),
        ((None, GATEWAY_URL, SE), ("ge-sk-id.secret", GATEWAY_URL)),
    ],
)
async def test_application_mode_classifies_through_the_gateway_when_it_is_set(
    monkeypatch, tmp_path, settings, sent
):
    """Its budget is counted from each answer's cost, so either address will do."""
    result, calls = await _backfill(
        monkeypatch, tmp_path, _cli_settings(*settings), "application"
    )

    assert result == 0
    assert calls == {"application": sent}


async def test_provider_mode_keeps_the_raw_key_whose_balance_is_its_budget(
    monkeypatch, tmp_path
):
    """OpenRouter answers that balance, so the SE key must never be sent to it."""
    result, calls = await _backfill(
        monkeypatch, tmp_path, _cli_settings(RAW, GATEWAY_URL, SE), "provider"
    )

    assert result == cli._TAXONOMY_ACCOUNTING_BLOCKED
    assert calls == {"balance": "raw-openrouter-key"}


@pytest.mark.parametrize(
    ("settings", "mode", "missing"),
    [
        ((RAW, GATEWAY_URL, None), "application", "GE_API_TAXONOMY_GATEWAY_KEY"),
        ((RAW, None, SE), "application", "GE_API_TAXONOMY_GATEWAY_URL"),
        ((RAW, GATEWAY_URL, SecretStr("")), "application", "TAXONOMY_GATEWAY_KEY"),
        ((None, None, None), "application", "GE_API_TAXONOMY_OPENROUTER_API_KEY"),
        ((None, GATEWAY_URL, SE), "provider", "GE_API_TAXONOMY_OPENROUTER_API_KEY"),
    ],
)
async def test_a_backfill_with_a_setting_missing_names_it_and_calls_nobody(
    monkeypatch, tmp_path, capsys, settings, mode, missing
):
    """Half a gateway pair is refused too, never run on the raw key instead."""
    result, calls = await _backfill(
        monkeypatch, tmp_path, _cli_settings(*settings), mode
    )

    assert result == 2
    assert calls == {}
    assert f"{missing} is required" in capsys.readouterr().err


def test_the_gateway_pair_is_unset_by_default_and_never_serialized():
    """Both are read by name from the environment and left out of a settings dump."""
    fields = ApiSettings.model_fields
    settings = ApiSettings(taxonomy_gateway_url=GATEWAY_URL, taxonomy_gateway_key=SE)

    assert fields["taxonomy_gateway_url"].default is None
    assert fields["taxonomy_gateway_key"].default is None
    assert "ge-sk-id.secret" not in repr(settings)
    assert not {"taxonomy_gateway_url", "taxonomy_gateway_key"} & set(
        settings.model_dump()
    )


async def test_application_mode_supports_explicit_task_id_correction(
    monkeypatch, tmp_path
):
    """Explicit correction freezes named tasks and never skips assigned ones."""
    task_id = uuid4()
    seen = {}

    class Provider:
        """A counted paid provider response."""

        async def classify(self, request):
            """Return an exact cost for the correction request."""
            return ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.01")))

    class Session:
        """Fail if correction checks already-assigned rows to skip them."""

        async def scalars(self, statement):
            """Raise if correction queries assignments or recovered runs."""
            raise AssertionError(f"unexpected query: {statement}")

    class Lease:
        """An owned taxonomy lease with direct await semantics."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Supply the fake database boundary."""
        yield Session()

    async def candidates(session, **kwargs):
        """Fail if explicit correction calls the backlog candidate query."""
        raise AssertionError("controlled_taxonomy_candidate_task_ids called")

    async def backfill(session, *, primary, apply, **kwargs):
        """Record the explicit correction kwargs and return one accepted task."""
        seen["apply"] = apply
        seen["task_ids"] = kwargs["task_ids"]
        seen["candidate_task_ids"] = kwargs["candidate_task_ids"]
        seen["scope"] = kwargs["scope"]
        response = await primary.classify(
            TaxonomyEvidence(str(task_id), "correction", instructions="robot task")
        )
        task = ControlledBackfillTaskReport(
            str(task_id),
            "sha256:" + "0" * 64,
            "accepted",
            "jev",
            None,
            False,
            1,
            0,
            0,
            response.usage.cost_usd,
            True,
            (),
            (),
        )
        return ControlledBackfillReport(
            apply,
            1,
            1,
            0,
            0,
            0,
            0,
            cost_usd=response.usage.cost_usd,
            cost_complete=True,
            tasks=(task,),
        )

    async def status(session):
        """Report complete coverage so correction exits zero."""
        return ControlledTaxonomyStatus(
            1, 1, 0, 1, 1, 0, 1, 0, 0, 0, 0, Decimal("0.01")
        )

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout, "OpenRouterJevTaxonomyClassifier", lambda *args, **kwargs: Provider()
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: None)
    settings = SimpleNamespace(
        taxonomy_fallback_transport="none",
        taxonomy_subscription_fallback_routes="",
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "correction.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "5",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
            "--batch-size",
            "1",
            "--task-id",
            str(task_id),
            "--apply",
        ]
    )

    result = await rollout.run_application_taxonomy_rollout(
        args,
        settings=cast(Any, settings),
        core=cast(Any, SimpleNamespace(bundle_root=tmp_path / "bundles")),
        secret="gateway-test-key",
        gateway_url=GATEWAY_URL,
        commit_sha="a" * 40,
        lease=cast(Any, Lease()),
        storage=cast(Any, object()),
    )

    assert result == 0
    assert seen == {
        "apply": True,
        "task_ids": (task_id,),
        "candidate_task_ids": None,
        "scope": "all",
    }
    header = json.loads((tmp_path / "correction.jsonl").read_text().splitlines()[0])
    assert header["identity"]["mode"] == "correction"
    assert header["identity"]["task_ids"] == [str(task_id)]
    assert header["task_ids"] == [str(task_id)]


@pytest.mark.parametrize("invalid", ["dry_run", "current_only", "historical_only"])
async def test_application_correction_rejects_invalid_flags(invalid, tmp_path):
    """Explicit task IDs require apply mode and no backlog scope filter."""
    args = SimpleNamespace(
        task_id=[uuid4()],
        apply=invalid != "dry_run",
        current_only=invalid == "current_only",
        historical_only=invalid == "historical_only",
        budget_ledger=tmp_path / "budget.jsonl",
        total_cost_usd=Decimal("5"),
        report_json=tmp_path / "correction.jsonl",
        reconcile_request=None,
        reconciled_cost_usd=None,
        reconciliation_evidence=None,
    )
    settings = SimpleNamespace(
        taxonomy_fallback_transport="none",
        taxonomy_subscription_fallback_routes="",
    )

    with pytest.raises(ControlledBackfillInvalidSelection):
        await rollout.run_application_taxonomy_rollout(
            cast(Any, args),
            settings=cast(Any, settings),
            core=cast(Any, SimpleNamespace()),
            secret="gateway-test-key",
            commit_sha="a" * 40,
            lease=cast(Any, SimpleNamespace()),
            storage=cast(Any, object()),
        )


async def test_application_correction_does_not_leak_mode_into_backlog_header(
    monkeypatch, tmp_path
):
    """Backlog stage headers keep their existing identity keys."""
    task_id = uuid4()

    class Lease:
        """An owned taxonomy lease with direct await semantics."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Return no assigned rows."""
        yield SimpleNamespace(scalars=lambda *args, **kwargs: _empty_async())

    async def _empty_async():
        """Return an empty list asynchronously."""
        return []

    async def candidates(session, **kwargs):
        """Return one backlog candidate."""
        return (task_id,)

    async def backfill(session, **kwargs):
        """Verify backlog mode passes candidate_task_ids, not task_ids."""
        assert kwargs["task_ids"] is None
        assert kwargs["candidate_task_ids"] == (task_id,)
        return ControlledBackfillReport(False, 0, 0, 0, 0, 0, 0)

    async def status(session):
        """Leave the backlog pending."""
        return ControlledTaxonomyStatus(1, 0, 1, 1, 0, 1, 0, 0, 0, 0, 0, Decimal(0))

    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: None)
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "backlog.jsonl"),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(tmp_path / "budget.jsonl"),
            "--total-cost-usd",
            "5",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
            "--current-only",
        ]
    )

    await rollout.run_application_taxonomy_rollout(
        args,
        settings=cast(
            Any,
            SimpleNamespace(
                taxonomy_fallback_transport="none",
                taxonomy_subscription_fallback_routes="",
            ),
        ),
        core=cast(Any, SimpleNamespace(bundle_root=tmp_path / "bundles")),
        secret="gateway-test-key",
        gateway_url=GATEWAY_URL,
        commit_sha="a" * 40,
        lease=cast(Any, Lease()),
        storage=cast(Any, object()),
    )

    header = json.loads((tmp_path / "backlog.jsonl").read_text().splitlines()[0])
    assert "mode" not in header["identity"]
    assert "task_ids" not in header["identity"]
    assert "cache_namespace" not in header


async def test_application_correction_isolates_cache_per_stage_and_resumes_itself(
    monkeypatch, tmp_path
):
    """Correction skips earlier cached answers but reuses its own on resume."""
    task_id = uuid4()
    evidence = TaxonomyEvidence(str(task_id), "correction", instructions="robot task")
    calls = 0

    class Provider:
        """Count provider calls across backlog and correction stages."""

        async def classify(self, request):
            """Return a distinct paid cost per live provider call."""
            nonlocal calls
            calls += 1
            return ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.01")))

    class Fallback:
        """Count unpaid fallback calls across correction stages."""

        calls = 0

        async def classify(self, request):
            """Return a fresh zero-cost fallback response."""
            self.calls += 1
            return ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal(0)))

    class Session:
        """Fail if correction queries assignments or backlog rows."""

        async def scalars(self, statement):
            """Raise on unexpected query."""
            raise AssertionError(f"unexpected query: {statement}")

    class Lease:
        """Direct-await lease fake."""

        async def run(self, operation):
            """Await the guarded operation."""
            return await operation

        def raise_if_lost(self):
            """Keep the test lease active."""

    @asynccontextmanager
    async def sessions(settings):
        """Supply the fake database boundary."""
        yield Session()

    replayed: list[bool] = []
    fallback_replayed: list[bool] = []

    async def backfill(session, *, primary, fallback, apply, **kwargs):
        """Call primary and fallback directly and record replay flags."""
        response = await primary.classify(evidence)
        replayed.append(response.replayed)
        if fallback is not None:
            fallback_replayed.append((await fallback.classify(evidence)).replayed)
        task = ControlledBackfillTaskReport(
            str(task_id),
            "sha256:" + "0" * 64,
            "accepted",
            "jev",
            None,
            response.replayed,
            1,
            0,
            0,
            response.usage.cost_usd,
            True,
            (),
            (),
        )
        return ControlledBackfillReport(
            apply,
            1,
            1,
            0,
            0,
            0,
            0,
            cost_usd=response.usage.cost_usd,
            cost_complete=True,
            tasks=(task,),
        )

    async def status(session):
        """Keep stage status complete."""
        return ControlledTaxonomyStatus(
            1, 1, 0, 1, 1, 0, 1, 0, 0, 0, 0, Decimal("0.01")
        )

    ledger = tmp_path / "budget.jsonl"
    prior_fallback = Fallback()
    monkeypatch.setattr(rollout, "session_scope", sessions)
    monkeypatch.setattr(rollout, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(rollout, "controlled_taxonomy_status", status)
    monkeypatch.setattr(
        rollout, "OpenRouterJevTaxonomyClassifier", lambda *args, **kwargs: Provider()
    )
    monkeypatch.setattr(rollout, "taxonomy_fallback", lambda *args: prior_fallback)
    settings = SimpleNamespace(
        taxonomy_fallback_transport="subscription",
        taxonomy_subscription_fallback_routes="codex/gpt-6-luna:medium",
    )
    identity = {
        "taxonomy_version": rollout.TAXONOMY_REGISTRY.version,
        "classifier_version": rollout.TAXONOMY_CLASSIFIER_VERSION,
        "primary_model": rollout.OPENROUTER_JEV_MODEL,
        "confidence_bar": rollout.TAXONOMY_CONFIDENCE_BAR,
        "fallback_routes": rollout.taxonomy_fallback_route(cast(Any, settings)),
        "key_digest": rollout.hashlib.sha256(b"gateway-test-key").hexdigest(),
    }
    seeded = rollout.ApplicationTaxonomyBudget(
        ledger, limit=Decimal("5"), identity=identity
    )
    await rollout.BudgetedTaxonomyClassifier(
        Provider(), seeded, route=rollout.OPENROUTER_JEV_MODEL, paid=True
    ).classify(evidence)
    await rollout.BudgetedTaxonomyClassifier(
        prior_fallback,
        seeded,
        route=rollout.taxonomy_fallback_route(cast(Any, settings)),
        paid=False,
    ).classify(evidence)
    assert calls == 1
    assert prior_fallback.calls == 1
    assert seeded.spent == Decimal("0.01")

    def correction_args(name: str):
        """Parse CLI arguments for a named correction stage report."""
        return cli.build_parser().parse_args(
            [
                "controlled-taxonomy-backfill",
                "--report-json",
                str(tmp_path / name),
                "--budget-mode",
                "application",
                "--budget-ledger",
                str(ledger),
                "--total-cost-usd",
                "5",
                "--max-cost-usd",
                "1",
                "--max-tasks",
                "1",
                "--batch-size",
                "1",
                "--task-id",
                str(task_id),
                "--apply",
            ]
        )

    await rollout.run_application_taxonomy_rollout(
        correction_args("corr-1.jsonl"),
        settings=cast(Any, settings),
        core=cast(Any, SimpleNamespace(bundle_root=tmp_path / "bundles")),
        secret="gateway-test-key",
        gateway_url=GATEWAY_URL,
        commit_sha="a" * 40,
        lease=cast(Any, Lease()),
        storage=cast(Any, object()),
    )
    assert calls == 2
    assert prior_fallback.calls == 2
    assert replayed == [False]
    assert fallback_replayed == [False]

    # Drop the batch record from corr-1 so reopening simulates crash recovery.
    corr1_path = tmp_path / "corr-1.jsonl"
    corr1_lines = corr1_path.read_text().splitlines()
    corr1_header = json.loads(corr1_lines[0])
    assert corr1_header["cache_namespace"]
    corr1_path.write_text(corr1_lines[0] + "\n")
    await rollout.run_application_taxonomy_rollout(
        correction_args("corr-1.jsonl"),
        settings=cast(Any, settings),
        core=cast(Any, SimpleNamespace(bundle_root=tmp_path / "bundles")),
        secret="gateway-test-key",
        gateway_url=GATEWAY_URL,
        commit_sha="a" * 40,
        lease=cast(Any, Lease()),
        storage=cast(Any, object()),
    )
    assert calls == 2
    assert prior_fallback.calls == 2
    assert replayed == [False, True]
    assert fallback_replayed == [False, True]

    await rollout.run_application_taxonomy_rollout(
        correction_args("corr-2.jsonl"),
        settings=cast(Any, settings),
        core=cast(Any, SimpleNamespace(bundle_root=tmp_path / "bundles")),
        secret="gateway-test-key",
        gateway_url=GATEWAY_URL,
        commit_sha="a" * 40,
        lease=cast(Any, Lease()),
        storage=cast(Any, object()),
    )
    corr2_header = json.loads((tmp_path / "corr-2.jsonl").read_text().splitlines()[0])
    assert corr2_header["cache_namespace"] != corr1_header["cache_namespace"]
    assert calls == 3
    assert prior_fallback.calls == 3
    assert replayed == [False, True, False]
    assert fallback_replayed == [False, True, False]
    reopened = rollout.ApplicationTaxonomyBudget(
        ledger, limit=Decimal("5"), identity=identity
    )
    assert reopened.spent == Decimal("0.03")


async def test_application_correction_rejects_header_without_cache_namespace(tmp_path):
    """A correction header lacking cache_namespace refuses to share backlog cache."""
    task_id = uuid4()
    report = tmp_path / "corr-missing-ns.jsonl"
    ledger = tmp_path / "budget.jsonl"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report),
            "--budget-mode",
            "application",
            "--budget-ledger",
            str(ledger),
            "--total-cost-usd",
            "5",
            "--max-cost-usd",
            "1",
            "--max-tasks",
            "1",
            "--batch-size",
            "1",
            "--task-id",
            str(task_id),
            "--apply",
        ]
    )
    settings = SimpleNamespace(
        taxonomy_fallback_transport="none",
        taxonomy_subscription_fallback_routes="",
    )
    identity = {
        "taxonomy_version": rollout.TAXONOMY_REGISTRY.version,
        "classifier_version": rollout.TAXONOMY_CLASSIFIER_VERSION,
        "primary_model": rollout.OPENROUTER_JEV_MODEL,
        "confidence_bar": rollout.TAXONOMY_CONFIDENCE_BAR,
        "fallback_routes": rollout.taxonomy_fallback_route(cast(Any, settings)),
        "key_digest": rollout.hashlib.sha256(b"gateway-test-key").hexdigest(),
        "mode": "correction",
        "task_ids": [str(task_id)],
        "commit_sha": "a" * 40,
        "apply": True,
        "scope": "all",
        "max_tasks": 1,
        "batch_size": 1,
        "concurrency": 4,
        "max_cost_usd": "1",
        "seed": 0,
        "budget_ledger": str(ledger.resolve()),
    }
    report.write_text(
        json.dumps(
            {
                "type": "header",
                "identity": identity,
                "starting_cost_usd": "0",
                "task_ids": [str(task_id)],
            }
        )
        + "\n"
    )
    with pytest.raises(
        rollout.ControlledTaxonomyAccountingBlocked, match="cache namespace"
    ):
        await rollout.run_application_taxonomy_rollout(
            args,
            settings=cast(Any, settings),
            core=cast(Any, SimpleNamespace(bundle_root=tmp_path / "bundles")),
            secret="gateway-test-key",
            gateway_url=GATEWAY_URL,
            commit_sha="a" * 40,
            lease=cast(Any, SimpleNamespace()),
            storage=cast(Any, object()),
        )
