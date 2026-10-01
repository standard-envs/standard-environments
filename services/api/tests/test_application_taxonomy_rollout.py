"""Application-budget rollout stages share costs and reuse sampled answers."""

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

import ge_api.services.application_taxonomy_rollout as rollout
from ge_api import cli
from ge_api.services.controlled_taxonomy_reports import (
    ControlledBackfillReport,
    ControlledBackfillTaskReport,
    ControlledTaxonomyStatus,
)
from ge_core.task_taxonomy import ClassifierResponse, ClassifierUsage, TaxonomyEvidence


@pytest.mark.parametrize(
    "failure,expected",
    [
        (None, 3),
        ("budget", 5),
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
                "10",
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
