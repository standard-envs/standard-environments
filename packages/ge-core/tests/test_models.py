"""Domain model invariants.

Mostly this asserts the SPEC §7.1 category split holds in the code: category A
keeps Harbor's payload whole, category B has real typed fields and no dict
catch-alls, category C carries a digest instead of content.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_core.models import (
    LedgerEntry,
    LedgerEntryKind,
    ReviewState,
    Submission,
    SubmissionTarget,
    TaskRecord,
    TrialRecord,
    ValidityGateResult,
    can_transition,
)
from ge_core.models.market import CredentialSource


def _task(**overrides) -> TaskRecord:
    base = {
        "task_id": uuid4(),
        "org": "ge",
        "name": "spreadsheet-reconciliation",
        "version": 1,
        "digest": f"sha256:{'a' * 64}",
        "contributor_id": "u1",
        "title": "Reconcile two ledgers",
        "domain": "finance",
    }
    return TaskRecord(**(base | overrides))


# -- category C: the task index ------------------------------------------


def test_task_digest_matches_harbors_format() -> None:
    """A digest we accept and Harbor rejects is a task we cannot run."""
    with pytest.raises(ValidationError):
        _task(digest="sha256:not-hex")
    with pytest.raises(ValidationError):
        _task(digest="a" * 64)  # no algorithm prefix
    assert _task().digest.startswith("sha256:")


def test_task_qualified_name_is_harbors_org_slash_name() -> None:
    assert _task().qualified_name == "ge/spreadsheet-reconciliation"


def test_task_state_is_the_review_pipeline() -> None:
    """One lifecycle, one enum -- two would drift (SPEC 7)."""
    assert _task().state is ReviewState.DRAFT
    assert _task(state=ReviewState.ACCEPTED).state.is_terminal


# -- the validity gate ---------------------------------------------------


def _gate(**overrides) -> ValidityGateResult:
    base = {
        "task_id": uuid4(),
        "digest": f"sha256:{'b' * 64}",
        "nop_reward": 0.0,
        "oracle_reward": 1.0,
        "canary_present": True,
        "schema_valid": True,
        "quality_check_passed": True,
        "checked_at": datetime.now(UTC),
    }
    return ValidityGateResult(**(base | overrides))


def test_the_gate_passes_only_when_every_check_passes() -> None:
    """Canary is provenance, not a check (principal ruling, 2026-08-27):
    counting it made PASSING unreachable for the imported corpus, whose
    tasks legitimately carry no canary of ours. A missing canary therefore
    no longer fails the gate; the remaining checks all still do."""
    assert _gate().passed
    assert not _gate(
        nop_reward=0.2
    ).passed  # a do-nothing agent scored: measures nothing
    assert not _gate(oracle_reward=0.9).passed  # unsolvable
    assert _gate(canary_present=False).passed  # provenance only, by ruling
    assert not _gate(schema_valid=False).passed
    assert not _gate(quality_check_passed=False).passed


def test_an_unrun_gate_does_not_pass_by_default() -> None:
    """Absence of evidence must not read as a pass."""
    assert not ValidityGateResult(task_id=uuid4(), digest=f"sha256:{'c' * 64}").passed


# -- the review pipeline -------------------------------------------------


def test_the_transition_table_is_a_fixed_pipeline() -> None:
    assert can_transition(ReviewState.DRAFT, ReviewState.VALIDATED)
    assert can_transition(ReviewState.IN_REVIEW, ReviewState.ACCEPTED)
    assert can_transition(ReviewState.CHANGES_REQUESTED, ReviewState.DRAFT)

    # No skipping the machine gate, and no resurrecting a decision.
    assert not can_transition(ReviewState.DRAFT, ReviewState.SUBMITTED)
    assert not can_transition(ReviewState.ACCEPTED, ReviewState.IN_REVIEW)
    assert not can_transition(ReviewState.REJECTED, ReviewState.DRAFT)


def test_every_state_has_a_transition_entry() -> None:
    """A state with no entry would raise a KeyError at the worst moment."""
    for state in ReviewState:
        assert can_transition(state, state) is False


def _submission_model(**overrides) -> Submission:
    values = {
        "submission_id": uuid4(),
        "task_id": uuid4(),
        "contributor_id": "u1",
    }
    return Submission(**(values | overrides))


def test_submission_target_defaults_to_review_only() -> None:
    assert _submission_model().target is SubmissionTarget.REVIEW_ONLY


@pytest.mark.parametrize(
    ("target", "rfq_id"),
    [
        (SubmissionTarget.RFQ, None),
        (SubmissionTarget.REVIEW_ONLY, uuid4()),
        (SubmissionTarget.CATALOG, uuid4()),
    ],
)
def test_submission_target_and_rfq_id_must_agree(target, rfq_id) -> None:
    with pytest.raises(ValidationError, match="rfq_id"):
        _submission_model(target=target, rfq_id=rfq_id)


def test_rfq_submission_declares_its_target() -> None:
    rfq_id = uuid4()
    submission = _submission_model(target=SubmissionTarget.RFQ, rfq_id=rfq_id)
    assert submission.target is SubmissionTarget.RFQ
    assert submission.rfq_id == rfq_id


# -- category A: Harbor's records ----------------------------------------


def test_trial_keeps_harbors_payload_whole() -> None:
    """Fields we never modelled must survive the round trip (SPEC 7.1)."""
    payload = {
        "id": str(uuid4()),
        "task_name": "ge/spreadsheet-reconciliation",
        "some_field_from_a_future_harbor": {"nested": True},
    }
    trial = TrialRecord(
        trial_id=uuid4(),
        trial_name="trial-1",
        task_name="ge/spreadsheet-reconciliation",
        agent_name="claude-code",
        harbor_payload=payload,
    )

    assert trial.harbor_payload["some_field_from_a_future_harbor"] == {"nested": True}
    assert trial.credential_source is CredentialSource.UNKNOWN
    assert trial.succeeded is False  # never finished


def test_trial_promotes_harbors_cost_field_names() -> None:
    fields = set(TrialRecord.model_fields)
    assert {"n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"} <= fields


# -- category B: ours ----------------------------------------------------


def test_ledger_entries_are_double_entry_integer_cents() -> None:
    entry = LedgerEntry(
        entry_id=uuid4(),
        kind=LedgerEntryKind.CONTRIBUTOR_CREDIT,
        amount_usd_cents=25_000,
        debit_account="platform:escrow",
        credit_account="user:contributor-1",
        transaction_id=uuid4(),
    )

    assert isinstance(entry.amount_usd_cents, int)
    assert entry.debit_account != entry.credit_account

    with pytest.raises(ValidationError):
        LedgerEntry.model_validate(entry.model_dump() | {"amount_usd_cents": -1})


def test_category_b_models_have_no_dict_catchalls() -> None:
    """The rl-studio failure mode, asserted against.

    `world_settings` was a jsonb god-object of ~40 booleans. Category B gets
    ordinary columns; the only legitimate loose dict in the codebase is
    `TrialRecord.harbor_payload`, which is category A.
    """
    from ge_core.models import catalog, grading, market, review, task, user

    for module in (user, review, grading, catalog, market, task):
        for name in dir(module):
            model = getattr(module, name)
            if not (isinstance(model, type) and hasattr(model, "model_fields")):
                continue
            for field_name, field in model.model_fields.items():
                annotation = str(field.annotation)
                assert "dict[str, Any]" not in annotation, (
                    f"{module.__name__}.{name}.{field_name} is a jsonb-shaped "
                    "catch-all in a category B model"
                )


def test_benchmark_reference_imports_accepted() -> None:
    from ge_core.models.task import TaskProvenance

    assert TaskProvenance.BENCHMARK_REFERENCE.imported_state is ReviewState.ACCEPTED
    assert TaskProvenance.CONTRIBUTED.imported_state is ReviewState.DRAFT
