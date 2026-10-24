"""Selection identities stay portable and safe for the unique database index."""

from uuid import UUID

import pytest
from pydantic import ValidationError

from ge_api.comparison_contracts import ComparisonSelection

BENCHMARK_ID = UUID("00000000-0000-4000-8000-000000000001")


def test_largest_viewport_fits_request_key():
    """Keep the longest supported partition, revision and offset within the budget."""
    selection = ComparisonSelection(
        benchmark_id=BENCHMARK_ID,
        group_id=BENCHMARK_ID,
        offset=10000,
        partition_id="p" * 256,
        revision="r" * 256,
    )
    assert len(selection.request_key().encode()) <= 2048


def test_escaped_request_key_rejected_before_database():
    """Control characters serialize six bytes each, so the key cap still binds."""
    with pytest.raises(ValidationError, match="2048"):
        ComparisonSelection(
            benchmark_id=BENCHMARK_ID, partition_id="\x01" * 256, revision="\x01" * 256
        )


def test_canonical_key_names_the_viewport_and_the_retired_candidate_slot():
    """The key matches the Zero client byte for byte, and its sixth slot stays null so
    a Zero image built before candidates were retired keys the same row."""
    assert ComparisonSelection(benchmark_id=BENCHMARK_ID).request_key() == (
        f'["{BENCHMARK_ID}",null,null,null,0,null]'
    )


@pytest.mark.parametrize("legacy", [None, ["row:a"]])
def test_a_peer_still_sending_candidate_ids_keys_the_same_viewport(legacy):
    """An older Zero image or tab sends the retired list; it is dropped, not refused."""
    sent = ComparisonSelection.model_validate(
        {"benchmarkId": str(BENCHMARK_ID), "candidateIds": legacy}
    )
    assert (
        sent.request_key()
        == ComparisonSelection(benchmark_id=BENCHMARK_ID).request_key()
    )
    assert "candidate_ids" not in sent.model_dump()


def test_other_unknown_selection_fields_are_still_refused():
    """Only the retired candidate list is tolerated."""
    with pytest.raises(ValidationError):
        ComparisonSelection.model_validate(
            {"benchmarkId": str(BENCHMARK_ID), "role": "admin"}
        )
