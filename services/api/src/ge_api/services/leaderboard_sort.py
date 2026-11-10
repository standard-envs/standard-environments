"""Order a whole ranked leaderboard by a viewer's chosen columns before it is paged."""

import re
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.schemas import BenchmarkLeaderboardRow
from ge_api.services.leaderboard_usage import populate_usage

#: One chosen column and whether it sorts descending; later keys break earlier ties.
SortKey = tuple[str, bool]


def _text(value: str) -> list[Any]:
    """Compare text case-blind, with digit runs as numbers so 0.164 follows 0.99; a run
    compares by length then digits, never through `int`, which refuses 4,300+ digits."""
    return [
        (len(part.lstrip("0")), part.lstrip("0")) if index % 2 else part.casefold()
        for index, part in enumerate(re.split(r"(\d+)", value))
    ]


def model_label(row: BenchmarkLeaderboardRow) -> str:
    """The Model cell's text: name, quantization and each frozen value, as the web's
    `modelLabel` shows them, so one model run with different settings sorts apart."""
    configuration = row.configuration
    parts = [configuration.model_name, configuration.model_quantization]
    for values in (configuration.model_parameters, configuration.model_load_settings):
        for name, value in (values or {}).items():
            if isinstance(value, list):
                value = " ".join(value)
            elif isinstance(value, float) and value.is_integer():
                value = int(value)
            parts.append(f"{name} {value}")
    return " · ".join(part for part in parts if part)


def _per_round(name: str) -> Callable[[BenchmarkLeaderboardRow], Any]:
    """Read one per-round usage mean, absent when the row's usage was never summed."""
    return lambda row: (
        getattr(row.usage.per_round, name) if row.usage.per_round else None
    )


#: Each sortable column of the leaderboard table, by the id its URL and API use.
COLUMNS: dict[str, Callable[[BenchmarkLeaderboardRow], Any]] = {
    "rank": lambda row: row.rank,
    "model": lambda row: _text(model_label(row)),
    "harness": lambda row: _text(
        f"{row.configuration.harness} / {row.configuration.harness_version}"
    ),
    "reasoning": lambda row: _text(row.configuration.effective_reasoning_effort),
    "mean_score": lambda row: row.mean_score,
    "rounds": lambda row: row.completed_rounds,
    "tasks": lambda row: row.covered_tasks / row.task_count if row.task_count else None,
    "tokens": _per_round("total_tokens"),
    "completion": _per_round("completion_seconds"),
    "cost": _per_round("cost_usd"),
}
#: Columns whose values exist only after a row's stored usage is summed.
USAGE_COLUMNS = frozenset({"tokens", "completion", "cost"})
PASS_AT_K = re.compile(r"pass@([1-9][0-9]*)")


def _value(row: BenchmarkLeaderboardRow, column: str) -> Any:
    """One row's value under a column; `pass@<k>` reads any k the rows estimated."""
    if match := PASS_AT_K.fullmatch(column):
        return row.pass_at_k.get(match.group(1))
    return COLUMNS[column](row)


def parse_sort(items: Sequence[str]) -> list[SortKey]:
    """Read `column:asc|desc` items in priority order; refuse unknowns and repeats."""
    keys: list[SortKey] = []
    seen: set[str] = set()
    for item in items:
        column, _, direction = item.partition(":")
        if column not in COLUMNS and not PASS_AT_K.fullmatch(column):
            raise ValueError(f"unknown leaderboard sort column: {column}")
        if direction not in ("asc", "desc"):
            raise ValueError(f"leaderboard sort direction must be asc or desc: {item}")
        if column in seen:
            raise ValueError(f"leaderboard sort repeats column: {column}")
        seen.add(column)
        keys.append((column, direction == "desc"))
    return keys


def sort_rows(
    rows: list[BenchmarkLeaderboardRow], sort: Sequence[SortKey]
) -> list[BenchmarkLeaderboardRow]:
    """Stable multi-key order, absent values last either way; ties keep rank order."""
    ordered = list(rows)
    estimated = {k for row in ordered for k in row.pass_at_k}
    for column, descending in reversed(sort):
        # A k no row estimates is absent everywhere and moves nothing: skip its pass.
        if (match := PASS_AT_K.fullmatch(column)) and match.group(1) not in estimated:
            continue
        values = [(_value(row, column), row) for row in ordered]
        present = [pair for pair in values if pair[0] is not None]
        present.sort(key=lambda pair: pair[0], reverse=descending)
        absent = [row for value, row in values if value is None]
        ordered = [row for _, row in present] + absent
    return ordered


async def order_page(
    session: AsyncSession,
    ranked: list[BenchmarkLeaderboardRow],
    roots: dict[UUID, UUID],
    sort: Sequence[SortKey],
    *,
    offset: int,
    limit: int,
    include_usage: bool,
    incomplete: Sequence[BenchmarkLeaderboardRow] = (),
) -> list[BenchmarkLeaderboardRow]:
    """Sort the whole board, then page it; a usage sort sums every row's usage first,
    any other sort only the page's; unranked `incomplete` rows join whichever set is."""
    usage_sort = any(column in USAGE_COLUMNS for column, _ in sort)
    if usage_sort:
        await populate_usage(session, [*ranked, *incomplete], roots)
    page = sort_rows(ranked, sort)[offset : offset + limit]
    if include_usage and not usage_sort:
        await populate_usage(session, [*page, *incomplete], roots)
    return page
