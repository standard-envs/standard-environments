"""Selection identities stay portable and safe for the unique database index."""

from uuid import UUID

import pytest
from pydantic import ValidationError

from ge_api.comparison_contracts import ComparisonSelection

BENCHMARK_ID = UUID("00000000-0000-4000-8000-000000000001")


def test_supported_candidates_fit_request_key():
    """Keep all eight supported digest/run identities within the byte budget."""
    candidates = [
        f"row:sha256:{str(index) * 64}:{BENCHMARK_ID}/run:{BENCHMARK_ID}"
        for index in range(8)
    ]
    selection = ComparisonSelection(
        benchmark_id=BENCHMARK_ID,
        group_id=BENCHMARK_ID,
        offset=10000,
        partition_id="p" * 256,
        revision="r" * 256,
        candidate_ids=candidates,
    )
    assert len(selection.request_key().encode()) <= 2048


def test_unicode_request_key_rejected_before_database():
    """Varied multibyte IDs cannot overflow a PostgreSQL B-tree tuple."""
    candidates = [
        "".join(chr(0x4E00 + 256 * index + char) for char in range(256))
        for index in range(8)
    ]
    with pytest.raises(ValidationError, match="2048"):
        ComparisonSelection(benchmark_id=BENCHMARK_ID, candidate_ids=candidates)


def test_canonical_key_matches_javascript_utf16_order():
    """Supplementary characters sort before private-use BMP characters in JS."""
    selection = ComparisonSelection(
        benchmark_id=BENCHMARK_ID, candidate_ids=["\ue000", "😀", "a", "😀"]
    )
    assert selection.request_key() == (
        f'["{BENCHMARK_ID}",null,null,null,0,["a","😀","\ue000"]]'
    )
