"""A row's sampling as one typed column per registry field (no jsonb in authored
tables), read and written as the `SamplingValues` mapping the rest of the code uses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ge_core.models.sampling import SAMPLING_FIELDS, SamplingValues


def read_sampling(row: object, prefix: str) -> SamplingValues | None:
    """The set values held in `row`'s `<prefix><field>` columns; None when none is."""
    return sampling_from(
        [getattr(row, f"{prefix}{field.name}") for field in SAMPLING_FIELDS]
    )


def write_sampling(
    row: object, prefix: str, values: Mapping[str, float | int | str] | None
) -> None:
    """Set every `<prefix><field>` column from `values`, clearing the absent ones."""
    for field in SAMPLING_FIELDS:
        setattr(row, f"{prefix}{field.name}", (values or {}).get(field.name))


def sampling_columns(table: type, prefix: str) -> list[Any]:
    """The mapped `<prefix><field>` columns of `table`, in registry order."""
    return [getattr(table, f"{prefix}{field.name}") for field in SAMPLING_FIELDS]


def sampling_from(
    columns: Sequence[float | int | str | None],
) -> SamplingValues | None:
    """The mapping for column values selected in registry order."""
    values = {
        field.name: value
        for field, value in zip(SAMPLING_FIELDS, columns, strict=True)
        if value is not None
    }
    return values or None
