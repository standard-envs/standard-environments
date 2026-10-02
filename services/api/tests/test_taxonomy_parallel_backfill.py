"""Classification overlaps with budget accounting and mocked database selection."""

import asyncio
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

import ge_api.services.controlled_taxonomy_backfill as backfill
from ge_api.db.tables import CanonicalDatasetTask, Task
from ge_api.services.application_taxonomy_budget import (
    ApplicationTaxonomyBudget,
    BudgetedTaxonomyClassifier,
    TaxonomyBudgetExhausted,
)
from ge_core.task_taxonomy import (
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    ClassifierUsage,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
    TaxonomyEvidence,
)


def response():
    """Supply a valid Jev classification with a known per-call charge."""
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN, primary=PrimaryChoice("business_operations", 0.98)
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice("workflow_execution", 0.97),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT, secondary=(SecondaryScore("text_only", 0.96),)
            ),
        ),
        usage=ClassifierUsage(cost_usd=Decimal("0.01")),
    )


def selected_session(monkeypatch, count):
    """Mock selection and storage while running the real classification scheduler."""
    rows = [
        (
            Task(task_id=uuid4(), org="sample", name=str(index)),
            CanonicalDatasetTask(),
            "sample",
        )
        for index in range(count)
    ]

    async def evidence(task, membership, dataset_name, *, storage):
        """Return distinct evidence without an external storage read."""
        return TaxonomyEvidence(
            task_id=str(task.task_id), benchmark_id=dataset_name, instructions=task.name
        )

    monkeypatch.setattr(backfill, "_evidence", evidence)
    return Mock(
        execute=AsyncMock(return_value=Mock(all=lambda: rows)),
        scalars=AsyncMock(return_value=Mock(all=lambda: [])),
    )


@pytest.mark.parametrize("shared_budget", [False, True])
async def test_budgeted_backfill_honors_100_concurrent_requests(
    monkeypatch, tmp_path, shared_budget
):
    """A cost threshold still allows 100 overlapping classifications."""
    entered = asyncio.Event()
    release = asyncio.Event()

    class Provider:
        """Return answers only after 100 provider calls actually overlap."""

        def __init__(self):
            """Initialize the number of started calls."""
            self.calls = 0

        async def classify(self, request):
            """Hold every request until the caller observes full concurrency."""
            self.calls += 1
            if self.calls == 100:
                entered.set()
            await release.wait()
            return response()

    session = selected_session(monkeypatch, 100)
    provider = Provider()
    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal("0.005"), identity={}
    )
    primary = (
        BudgetedTaxonomyClassifier(provider, budget, route="jev", paid=True)
        if shared_budget
        else provider
    )
    run = asyncio.create_task(
        backfill.backfill_controlled_taxonomy(
            session,
            storage=object(),
            bundle_root=tmp_path,
            primary=primary,
            fallback=provider,
            apply=False,
            limit=100,
            concurrency=100,
            max_cost_usd=Decimal("0.005"),
            include_remaining=False,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        release.set()
        report = await run

    assert provider.calls == 100
    assert report.selected == report.classified == 100
    assert report.unresolved == 0
    assert report.cost_usd == Decimal(1)
    if shared_budget:
        assert budget.spent == report.cost_usd
        assert not budget.pending


async def test_exhaustion_drains_inflight_fallback_and_keeps_completed_results(
    monkeypatch, tmp_path
):
    """Queued paid calls stop at the cap while already-paid fallbacks finish."""
    entered = asyncio.Event()
    first_release = asyncio.Event()
    second_release = asyncio.Event()
    exhausted = asyncio.Event()

    class Primary:
        """Return paid answers requiring subscription fallback."""

        def __init__(self):
            """Initialize the paid invocation count."""
            self.calls = 0

        async def classify(self, request):
            """Keep the known charge while lowering primary confidence."""
            self.calls += 1
            answer = response()
            return replace(
                answer,
                decisions=tuple(
                    replace(axis, primary=replace(axis.primary, confidence=0.6))
                    if axis.primary is not None
                    else axis
                    for axis in answer.decisions
                ),
            )

    class Subscription:
        """Release the first fallback while retaining the second in flight."""

        def __init__(self):
            """Initialize the subscription invocation count."""
            self.calls = 0

        async def classify(self, request):
            """Expose separate completion points for the two free calls."""
            self.calls += 1
            release = first_release if self.calls == 1 else second_release
            if self.calls == 2:
                entered.set()
            await release.wait()
            return replace(response(), resolved_model="codex/gpt-6-luna:medium")

    class Paid(BudgetedTaxonomyClassifier):
        """Expose the real budget refusal so the test can await queued work."""

        async def classify(self, request):
            """Signal refusal without replacing the actual accounting behavior."""
            try:
                return await super().classify(request)
            except TaxonomyBudgetExhausted:
                exhausted.set()
                raise

    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal("0.015"), identity={}
    )
    primary = Primary()
    subscription = Subscription()
    run = asyncio.create_task(
        backfill.backfill_controlled_taxonomy(
            selected_session(monkeypatch, 3),
            storage=object(),
            bundle_root=tmp_path,
            primary=Paid(primary, budget, route="jev", paid=True),
            fallback=BudgetedTaxonomyClassifier(
                subscription, budget, route="codex/gpt-6-luna:medium", paid=False
            ),
            apply=False,
            limit=3,
            concurrency=2,
            max_cost_usd=Decimal("0.015"),
            include_remaining=False,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        first_release.set()
        await asyncio.wait_for(exhausted.wait(), timeout=2)
        assert not run.done()
    finally:
        first_release.set()
        second_release.set()
        report = await run
    assert primary.calls == subscription.calls == 2
    assert report.selected == report.classified == 2
    assert report.cost_usd == budget.spent == Decimal("0.02")
    assert not budget.pending


@pytest.mark.parametrize("credits_exhausted", [False, True])
async def test_retryable_provider_error_drains_paid_siblings(
    monkeypatch, tmp_path, credits_exhausted
):
    """Provider limits stop queued calls and retain the charges of in-flight calls."""
    entered = asyncio.Event()
    limit_seen = asyncio.Event()
    release = asyncio.Event()

    class Provider:
        """Reject one call after its paid sibling has entered the provider."""

        def __init__(self):
            """Initialize the provider invocation count."""
            self.calls = 0

        async def classify(self, request):
            """Keep the sibling in flight after a rate limit or exhausted credit."""
            self.calls += 1
            if self.calls == 1:
                await entered.wait()
                limit_seen.set()
                return ClassifierResponse(
                    error=None if credits_exhausted else ClassificationError.RATE_LIMIT,
                    credits_exhausted=credits_exhausted,
                )
            entered.set()
            await release.wait()
            return response()

    provider = Provider()
    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    primary = BudgetedTaxonomyClassifier(provider, budget, route="jev", paid=True)
    run = asyncio.create_task(
        backfill.backfill_controlled_taxonomy(
            selected_session(monkeypatch, 3),
            storage=object(),
            bundle_root=tmp_path,
            primary=primary,
            fallback=provider,
            apply=False,
            limit=3,
            concurrency=2,
            max_cost_usd=Decimal(1),
            include_remaining=False,
        )
    )
    try:
        await asyncio.wait_for(limit_seen.wait(), timeout=2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(run), timeout=0.05)
    finally:
        release.set()
        outcomes = await asyncio.gather(run, return_exceptions=True)
    assert provider.calls == 2
    error = outcomes[0]
    assert isinstance(error, backfill.ControlledBackfillRetryableError)
    assert any(task.cost_usd == Decimal("0.01") for task in error.tasks)
    assert budget.spent == Decimal("0.01")
    assert not budget.pending
    assert (
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={}).spent
        == budget.spent
    )
