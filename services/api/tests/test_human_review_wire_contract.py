"""Review request text and machine evidence retain their finite wire contracts."""

import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_api.human_review_schemas import HumanReviewSave
from ge_api.schemas import BenchmarkLeaderboardEvidence, RunGroupHarborAggregateRead
from ge_api.services.human_review_access import _digest


@pytest.fixture(params=[RunGroupHarborAggregateRead, BenchmarkLeaderboardEvidence])
def machine_evidence(request):
    """Supply complete wire values for both public machine-evidence projections."""
    payload = {"task_id": str(uuid4()), "job_id": str(uuid4())}
    if request.param is RunGroupHarborAggregateRead:
        payload.update(eval_name="judge", metrics=[], pass_at_k={})
    else:
        payload.update(
            task_name="article",
            trial_id=str(uuid4()),
            group_id=str(uuid4()),
            round_number=1,
            task_digest="sha256:" + "a" * 64,
            score=1.0,
            included=True,
        )
    return request.param, payload


@pytest.mark.parametrize("field", ["notes", "idempotency_key"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
def test_review_decision_rejects_non_scalar_request_text(field, surrogate):
    """Escaped high and low surrogates fail validation before hashing or storage."""
    payload = {
        "presentation_id": str(uuid4()),
        "expected_revision": 0,
        "idempotency_key": "request-1",
        "outcome": "skip",
        field: "text" + surrogate,
    }
    with pytest.raises(ValidationError, match=field):
        HumanReviewSave.model_validate(json.loads(json.dumps(payload)))


@pytest.mark.parametrize("notes", [None, "", "Déjà vu — 文章 🐙", "n" * 16000])
def test_review_decision_preserves_scalar_text_and_legacy_default(notes):
    """Legacy notes, limits and supplementary characters survive hashing unchanged."""
    payload = {
        "presentation_id": str(uuid4()),
        "expected_revision": 0,
        "idempotency_key": "résultat-🐙",
        "outcome": "skip",
    }
    if notes is not None:
        payload["notes"] = notes
    parsed = HumanReviewSave.model_validate_json(json.dumps(payload))
    assert parsed.notes == (notes or "")
    assert parsed.idempotency_key == payload["idempotency_key"]
    assert _digest(parsed.model_dump(mode="json")).startswith("sha256:")
