"""The checked-in Library search rule matches the pinned Python splitter."""

import json
from pathlib import Path

import pytest

from ge_api.services.catalog_search import split_words
from scripts.generate_search_words import outputs

_VECTORS = Path(__file__).parents[3] / "web/src/data/__fixtures__/search-words.json"
_CASES = json.loads(_VECTORS.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _CASES, ids=[case["name"] for case in _CASES])
def test_search_words(case: dict) -> None:
    """Check the shared expectations against the Python reference."""
    assert case["input"].lower() == case["lower"]
    assert list(split_words(case["input"])) == case["words"]


def test_generated_outputs() -> None:
    """The TypeScript rule and migration data must regenerate byte for byte."""
    for path, content in outputs().items():
        assert path.read_bytes() == content.encode(), path
