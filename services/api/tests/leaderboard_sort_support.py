"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import json
from pathlib import Path

from ge_api.schemas import BenchmarkLeaderboardRow

#: The page the code-review benchmark's Group 2 served in production.
RECORDED = Path(__file__).parents[3] / (
    "web/src/data/__fixtures__/code-review-leaderboard-group-page.json"
)


def _rows(**changes: dict[str, object]) -> list[BenchmarkLeaderboardRow]:
    """Recorded rows renamed by model, with per-row field or per-round usage changes."""
    page = json.loads(RECORDED.read_text())
    base = BenchmarkLeaderboardRow.model_validate(page["items"][0])
    rows = []
    for rank, (name, fields) in enumerate(changes.items(), 1):
        row = base.model_copy(deep=True)
        row.configuration_id = f"sha256:{name * 64}"
        row.configuration.model_name = name
        row.rank = rank
        assert row.usage.per_round is not None
        for key, value in fields.items():
            if key in type(row.usage.per_round).model_fields:
                setattr(row.usage.per_round, key, value)
            else:
                setattr(row, key, value)
        rows.append(row)
    return rows
