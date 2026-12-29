"""Shared-key taxonomy accounting survives interruption and stage changes."""

import asyncio
import json
from dataclasses import replace
from decimal import Decimal

import pytest

from ge_api.services.application_taxonomy_budget import (
    ApplicationTaxonomyBudget,
    BudgetedTaxonomyClassifier,
    TaxonomyBudgetExhausted,
)
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyAccountingBlocked,
)
from ge_core.task_taxonomy import (
    ClassificationError,
    ClassifierResponse,
    ClassifierUsage,
    TaxonomyEvidence,
)


class Answer:
    """A counted provider response without network access."""

    def __init__(self, response: ClassifierResponse) -> None:
        """Retain the response and initialize the call count."""
        self.response = response
        self.calls = 0

    async def classify(self, request: TaxonomyEvidence) -> ClassifierResponse:
        """Count the request and return the configured response."""
        self.calls += 1
        return self.response


def evidence(name: str = "one") -> TaxonomyEvidence:
    """Build distinct deterministic evidence for accounting tests."""
    return TaxonomyEvidence(task_id=name, benchmark_id="sample", instructions=name)


async def test_budget_allows_100_inflight_calls_and_records_overshoot(tmp_path):
    """Started calls finish after the threshold; new paid calls stop afterward."""
    entered = asyncio.Event()
    release = asyncio.Event()

    class ConcurrentAnswer(Answer):
        """Hold responses until all 100 provider calls have started."""

        async def classify(self, request):
            """Signal actual overlap before returning a known charge."""
            self.calls += 1
            if self.calls == 100:
                entered.set()
            await release.wait()
            return self.response

    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    answer = ConcurrentAnswer(
        ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.02")))
    )
    wrapper = BudgetedTaxonomyClassifier(answer, budget, route="jev", paid=True)
    tasks = [
        asyncio.create_task(wrapper.classify(evidence(str(index))))
        for index in range(100)
    ]
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert len(budget.pending) == 100
        assert budget.spent == 0
    finally:
        release.set()
        responses = await asyncio.gather(*tasks, return_exceptions=True)

    assert all(isinstance(response, ClassifierResponse) for response in responses)
    assert budget.spent == Decimal(2)
    assert not budget.pending
    with pytest.raises(TaxonomyBudgetExhausted):
        await wrapper.classify(evidence("after-cap"))
    assert answer.calls == 100
    restored = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    assert restored.spent == Decimal(2)
    assert not restored.pending
    assert (await wrapper.classify(evidence("0"))).replayed


async def test_parallel_duplicate_evidence_uses_one_paid_call(tmp_path):
    """Concurrent requests for the same evidence reuse the first durable answer."""
    entered = asyncio.Event()
    release = asyncio.Event()

    class DelayedAnswer(Answer):
        """Keep the first answer in flight while a duplicate is submitted."""

        async def classify(self, request):
            """Wait for release after recording the provider invocation."""
            self.calls += 1
            entered.set()
            await release.wait()
            return self.response

    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal(1), identity={}
    )
    answer = DelayedAnswer(
        ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.1")))
    )
    wrapper = BudgetedTaxonomyClassifier(answer, budget, route="jev", paid=True)
    first = asyncio.create_task(wrapper.classify(evidence()))
    await asyncio.wait_for(entered.wait(), timeout=2)
    second = asyncio.create_task(wrapper.classify(evidence()))
    release.set()
    responses = await asyncio.gather(first, second)
    assert answer.calls == 1
    assert budget.spent == Decimal("0.1")
    assert [response.replayed for response in responses] == [False, True]


async def test_subscription_can_finish_while_paid_request_is_inflight(tmp_path):
    """An awaiting Jev call does not hold the shared ledger lock over fallback."""
    entered = asyncio.Event()
    release = asyncio.Event()

    class DelayedAnswer(Answer):
        """Hold a paid response while the subscription route completes."""

        async def classify(self, request):
            """Expose the provider wait separately from ledger updates."""
            entered.set()
            await release.wait()
            return self.response

    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal(1), identity={}
    )
    paid = BudgetedTaxonomyClassifier(
        DelayedAnswer(
            ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.1")))
        ),
        budget,
        route="jev",
        paid=True,
    )
    subscription = BudgetedTaxonomyClassifier(
        Answer(ClassifierResponse()),
        budget,
        route="codex/gpt-6-luna:medium",
        paid=False,
    )
    pending = asyncio.create_task(paid.classify(evidence("paid")))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        response = await asyncio.wait_for(
            subscription.classify(evidence("free")), timeout=2
        )
        assert response.usage.cost_usd == 0
        assert len(budget.pending) == 1
    finally:
        release.set()
        await pending
    assert budget.spent == Decimal("0.1")


async def test_shared_budget_survives_stages_and_replays_completed_requests(tmp_path):
    """A second stage pays only for new evidence and retains cumulative spend."""
    path = tmp_path / "budget.jsonl"
    answer = Answer(
        ClassifierResponse(
            usage=ClassifierUsage(
                input_tokens=127,
                output_tokens=4,
                cost_usd=Decimal("0.6"),
                model="jev",
                request_id="r1",
            )
        )
    )
    first = ApplicationTaxonomyBudget(
        path, limit=Decimal("1"), identity={"model": "jev"}
    )
    await BudgetedTaxonomyClassifier(answer, first, route="jev", paid=True).classify(
        evidence()
    )
    second = ApplicationTaxonomyBudget(
        path, limit=Decimal("1"), identity={"model": "jev"}
    )
    wrapper = BudgetedTaxonomyClassifier(answer, second, route="jev", paid=True)
    replay = await wrapper.classify(evidence())
    assert replay.usage.cost_usd == 0
    assert replay.usage.input_tokens == 0
    assert replay.usage.output_tokens == 0
    assert replay.usage.request_id is None
    assert replay.usage.model == "jev"
    assert replay.replayed is True
    assert answer.calls == 1
    assert second.spent == Decimal("0.6")
    await wrapper.classify(evidence("two"))
    assert second.spent == Decimal("1.2")
    with pytest.raises(TaxonomyBudgetExhausted):
        await wrapper.classify(evidence("three"))
    assert answer.calls == 2


@pytest.mark.parametrize(
    ("routes", "calls"), [("none", 2), ("codex/gpt-6-luna:medium", 1)]
)
async def test_a_schema_failure_is_asked_again_only_without_a_fallback(
    tmp_path, routes, calls
):
    """Jev alone gets a fresh attempt; with a fallback its failure is replayed."""
    path = tmp_path / "budget.jsonl"
    identity = {"model": "jev", "classifier_version": "v1", "fallback_routes": routes}
    failed = ClassifierResponse(
        error=ClassificationError.SCHEMA,
        usage=ClassifierUsage(cost_usd=Decimal("0.1")),
    )
    answer = Answer(failed)
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    await BudgetedTaxonomyClassifier(answer, budget, route="jev", paid=True).classify(
        evidence()
    )

    reopened = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    retried = await BudgetedTaxonomyClassifier(
        answer, reopened, route="jev", paid=True
    ).classify(evidence())

    assert answer.calls == calls
    assert retried.replayed is (calls == 1)
    assert reopened.spent == Decimal("0.1") * calls


async def test_dropping_the_fallback_keeps_the_ledger_and_its_spend(tmp_path):
    """Jev decides: a ledger opened under a fallback route reopens with none."""
    path = tmp_path / "budget.jsonl"
    identity = {
        "model": "jev",
        "classifier_version": "v1",
        "fallback_routes": "codex/gpt-6-luna:medium",
    }
    jev_only = {**identity, "fallback_routes": "none"}
    first = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    answer = Answer(ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.4"))))
    await BudgetedTaxonomyClassifier(answer, first, route="jev", paid=True).classify(
        evidence()
    )

    reopened = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=jev_only)

    assert reopened.spent == Decimal("0.4")
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="identity"):
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    again = ApplicationTaxonomyBudget(
        path, limit=Decimal(1), identity={**jev_only, "classifier_version": "v2"}
    )
    assert again.spent == Decimal("0.4")
    kinds = [json.loads(line)["type"] for line in path.read_text().splitlines()]
    assert kinds.count("fallback_dropped") == 1
    assert (
        await BudgetedTaxonomyClassifier(
            answer, reopened, route="jev", paid=True
        ).classify(evidence())
    ).replayed
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="identity"):
        ApplicationTaxonomyBudget(
            path,
            limit=Decimal(1),
            identity={**identity, "fallback_routes": "agy/gemini-3.8-flash:low"},
        )
    without = tmp_path / "jev-only.jsonl"
    ApplicationTaxonomyBudget(without, limit=Decimal(1), identity=jev_only)
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="identity"):
        ApplicationTaxonomyBudget(without, limit=Decimal(1), identity=identity)


async def test_legacy_requests_keep_the_original_revision_and_unknown_charges_block(
    tmp_path,
):
    """Unversioned old intents retain their policy; revisions cannot hide spend."""
    path = tmp_path / "budget.jsonl"
    identity = {"model": "jev", "classifier_version": "v1"}
    first = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    answer = Answer(ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.4"))))
    await BudgetedTaxonomyClassifier(answer, first, route="jev", paid=True).classify(
        evidence()
    )
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records[1].pop("classifier_version")
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    old = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    assert (
        await BudgetedTaxonomyClassifier(answer, old, route="jev", paid=True).classify(
            evidence()
        )
    ).replayed
    changed = {**identity, "classifier_version": "v2"}
    new = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=changed)
    assert new.spent == Decimal("0.4")
    assert not new.cached
    for field in ("model", "key_digest", "confidence_bar"):
        with pytest.raises(ControlledTaxonomyAccountingBlocked, match="identity"):
            ApplicationTaxonomyBudget(
                path, limit=Decimal(1), identity={**changed, field: "changed"}
            )
    new.start("unanswered", "jev", paid=True)
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)


async def test_subscription_fallback_does_not_consume_paid_budget(tmp_path):
    """A logged-in subscription may finish the last paid decision at the cap."""
    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal("0.1"), identity={}
    )
    paid = Answer(ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.1"))))
    await BudgetedTaxonomyClassifier(paid, budget, route="jev", paid=True).classify(
        evidence()
    )
    subscription = Answer(
        ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal(0)))
    )
    await BudgetedTaxonomyClassifier(
        subscription, budget, route="codex/gpt-6-luna:medium", paid=False
    ).classify(evidence())
    assert budget.spent == Decimal("0.1")
    assert subscription.calls == 1


async def test_cache_namespace_isolates_correction_stages_and_reopens_cleanly(tmp_path):
    """Distinct namespaces do not replay prior answers while preserving spend."""
    path = tmp_path / "budget.jsonl"
    identity = {"model": "jev", "classifier_version": "v1"}
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    answer = Answer(ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.1"))))
    backlog = await BudgetedTaxonomyClassifier(
        answer, budget, route="jev", paid=True
    ).classify(evidence())
    first_ns = await BudgetedTaxonomyClassifier(
        answer, budget, route="jev", paid=True, cache_namespace="corr-1"
    ).classify(evidence())
    second_ns = await BudgetedTaxonomyClassifier(
        answer, budget, route="jev", paid=True, cache_namespace="corr-2"
    ).classify(evidence())
    assert (backlog.replayed, first_ns.replayed, second_ns.replayed) == (
        False,
        False,
        False,
    )
    assert answer.calls == 3
    assert budget.spent == Decimal("0.3")
    reopened = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    assert reopened.spent == Decimal("0.3")
    resumed_backlog = await BudgetedTaxonomyClassifier(
        answer, reopened, route="jev", paid=True
    ).classify(evidence())
    resumed_first = await BudgetedTaxonomyClassifier(
        answer, reopened, route="jev", paid=True, cache_namespace="corr-1"
    ).classify(evidence())
    fresh_third = await BudgetedTaxonomyClassifier(
        answer, reopened, route="jev", paid=True, cache_namespace="corr-3"
    ).classify(evidence())
    assert (resumed_backlog.replayed, resumed_first.replayed, fresh_third.replayed) == (
        True,
        True,
        False,
    )
    assert answer.calls == 4
    assert reopened.spent == Decimal("0.4")


async def test_missing_charge_blocks_new_requests_and_resume(tmp_path):
    """An unknown paid charge is never cleared by reopening the ledger."""
    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    wrapper = BudgetedTaxonomyClassifier(
        Answer(ClassifierResponse()), budget, route="jev", paid=True
    )
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        await wrapper.classify(evidence())
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})


async def test_crash_after_intent_blocks_and_crash_after_response_recovers(tmp_path):
    """A durable response repairs its pending intent without another paid call."""
    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    request = budget.start("digest", "jev", paid=True)
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    budget.write_response(
        request, ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.2")))
    )
    recovered = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    assert recovered.spent == Decimal("0.2")


async def test_rate_limit_can_retry_without_debit_or_cached_error(tmp_path):
    """A rejected request costs zero and is attempted again on resume."""
    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal(1), identity={}
    )
    answer = Answer(ClassifierResponse(error=ClassificationError.RATE_LIMIT))
    wrapper = BudgetedTaxonomyClassifier(answer, budget, route="jev", paid=True)
    await wrapper.classify(evidence())
    answer.response = replace(
        answer.response, error=None, usage=ClassifierUsage(cost_usd=Decimal("0.1"))
    )
    await wrapper.classify(evidence())
    assert answer.calls == 2
    assert budget.spent == Decimal("0.1")


async def test_free_schema_error_is_retried_and_known_paid_schema_is_reused(tmp_path):
    """A malformed subscription answer can recover without repaying the primary."""
    budget = ApplicationTaxonomyBudget(
        tmp_path / "budget.jsonl", limit=Decimal(1), identity={}
    )
    for paid, expected in [(True, 1), (False, 2)]:
        answer = Answer(
            ClassifierResponse(
                error=ClassificationError.SCHEMA,
                usage=ClassifierUsage(cost_usd=Decimal("0.01")),
            )
        )
        wrapper = BudgetedTaxonomyClassifier(answer, budget, route=str(paid), paid=paid)
        await wrapper.classify(evidence())
        await wrapper.classify(evidence())
        assert answer.calls == expected


async def test_unknown_charge_can_only_resume_with_explicit_cost_and_evidence(tmp_path):
    """Reconciliation retains the unknown request's charge without repeating it."""
    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    wrapper = BudgetedTaxonomyClassifier(
        Answer(ClassifierResponse(error=ClassificationError.TRANSPORT)),
        budget,
        route="jev",
        paid=True,
    )
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        await wrapper.classify(evidence())
    request_id = next(iter(budget.pending))
    reconciled = ApplicationTaxonomyBudget(
        path,
        limit=Decimal(1),
        identity={},
        reconciliation=(request_id, Decimal("0.05"), "provider request receipt"),
    )
    assert reconciled.spent == Decimal("0.05")
    assert not reconciled.pending
    reopened = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    assert reopened.spent == Decimal("0.05")


async def test_reconciliation_flags_resume_after_durable_reconciliation(tmp_path):
    """The exact reconciliation command resumes after a crash before finish."""
    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    request = budget.start("digest", "jev", paid=True)
    cost = Decimal("0.05")
    evidence_text = "provider request receipt"
    budget.reconcile(request, cost, evidence_text)

    resumed = ApplicationTaxonomyBudget(
        path,
        limit=Decimal(1),
        identity={},
        reconciliation=(request["id"], cost, evidence_text),
    )

    assert resumed.spent == cost
    assert not resumed.pending
    completed = ApplicationTaxonomyBudget(
        path,
        limit=Decimal(1),
        identity={},
        reconciliation=(request["id"], cost, evidence_text),
    )
    assert completed.spent == cost


async def test_reconciliation_replay_rejects_changed_receipt_or_cost(tmp_path):
    """A request cannot be reconciled with a different receipt or amount."""
    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    request = budget.start("digest", "jev", paid=True)
    budget.reconcile(request, Decimal("0.05"), "provider request receipt")

    for cost, evidence_text in [
        (Decimal("0.06"), "provider request receipt"),
        (Decimal("0.05"), "different receipt"),
    ]:
        with pytest.raises(ControlledTaxonomyAccountingBlocked, match="reconcil"):
            ApplicationTaxonomyBudget(
                path,
                limit=Decimal(1),
                identity={},
                reconciliation=(request["id"], cost, evidence_text),
            )


async def test_stage_ceiling_allows_cached_replay_and_blocks_new_paid_call(tmp_path):
    """A stage ceiling permits replay before rejecting another paid request."""
    path = tmp_path / "budget.jsonl"
    answer = Answer(ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.1"))))
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    await BudgetedTaxonomyClassifier(answer, budget, route="jev", paid=True).classify(
        evidence()
    )
    stage = BudgetedTaxonomyClassifier(
        answer,
        budget,
        route="jev",
        paid=True,
        max_spend_usd=Decimal("0.1"),
    )

    replay = await stage.classify(evidence())
    assert replay.replayed is True
    with pytest.raises(TaxonomyBudgetExhausted, match="stage"):
        await stage.classify(evidence("fresh"))
    assert answer.calls == 1


async def test_provider_exception_and_partial_or_tampered_ledger_block(tmp_path):
    """Neither a process exception nor incomplete records can reset paid spend."""

    class Failure:
        """A provider interruption after intent storage."""

        async def classify(self, request):
            """Raise before a response can be retained."""
            raise RuntimeError("connection lost")

    path = tmp_path / "budget.jsonl"
    budget = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    wrapper = BudgetedTaxonomyClassifier(Failure(), budget, route="jev", paid=True)
    with pytest.raises(RuntimeError):
        await wrapper.classify(evidence())
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        await wrapper.classify(evidence())
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unknown"):
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ControlledTaxonomyAccountingBlocked, match="unreadable"):
        ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={})


def test_budget_cannot_be_reset_or_change_classifier_identity(tmp_path):
    """Changing the budget or classifier does not reset a ledger's spend."""
    path = tmp_path / "budget.jsonl"
    ApplicationTaxonomyBudget(path, limit=Decimal(1), identity={"model": "jev"})
    for limit, identity in [
        (Decimal(2), {"model": "jev"}),
        (Decimal(1), {"model": "other"}),
    ]:
        with pytest.raises(ControlledTaxonomyAccountingBlocked, match="identity"):
            ApplicationTaxonomyBudget(path, limit=limit, identity=identity)


async def test_classifier_revision_preserves_spend_without_replaying_old_decisions(
    tmp_path,
):
    """Prompt revisions share the budget while caching only their own answers."""
    path = tmp_path / "budget.jsonl"
    identity = {"model": "jev", "classifier_version": "v1"}
    first = ApplicationTaxonomyBudget(path, limit=Decimal(1), identity=identity)
    answer = Answer(ClassifierResponse(usage=ClassifierUsage(cost_usd=Decimal("0.4"))))
    await BudgetedTaxonomyClassifier(answer, first, route="jev", paid=True).classify(
        evidence()
    )
    second = ApplicationTaxonomyBudget(
        path, limit=Decimal(1), identity={**identity, "classifier_version": "v2"}
    )
    wrapper = BudgetedTaxonomyClassifier(answer, second, route="jev", paid=True)
    fresh = await wrapper.classify(evidence())
    assert fresh.replayed is False
    assert second.spent == Decimal("0.8")
    replay = await wrapper.classify(evidence())
    assert replay.replayed is True
    assert answer.calls == 2
    reopened = ApplicationTaxonomyBudget(
        path, limit=Decimal(1), identity={**identity, "classifier_version": "v2"}
    )
    assert reopened.spent == Decimal("0.8")
    assert (
        await BudgetedTaxonomyClassifier(
            answer, reopened, route="jev", paid=True
        ).classify(evidence())
    ).replayed
    assert answer.calls == 2
    with pytest.raises(TaxonomyBudgetExhausted):
        await wrapper.classify(evidence("extra"))
        await wrapper.classify(evidence("over-limit"))
    assert second.spent == Decimal("1.2")
