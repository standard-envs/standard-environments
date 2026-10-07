"""A row's Studio load settings as one typed column per registry row (no jsonb in
authored tables), read and written as the `LoadSettingValues` mapping the code uses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ge_core.models.load_settings import LOAD_SETTINGS, LoadSettingValues


def read_load_settings(row: object, prefix: str) -> LoadSettingValues:
    """The set values held in `row`'s `<prefix><setting>` columns."""
    return load_settings_from(
        [getattr(row, f"{prefix}{setting.name}") for setting in LOAD_SETTINGS]
    )


def write_load_settings(
    row: object, prefix: str, values: Mapping[str, str | tuple[str, ...]] | None
) -> None:
    """Set every `<prefix><setting>` column from `values`, clearing the absent ones."""
    for setting in LOAD_SETTINGS:
        value = (values or {}).get(setting.name)
        stored = list(value) if isinstance(value, tuple) else value
        setattr(row, f"{prefix}{setting.name}", stored or None)


def load_setting_columns(table: type, prefix: str) -> list[Any]:
    """The mapped `<prefix><setting>` columns of `table`, in registry order."""
    return [getattr(table, f"{prefix}{setting.name}") for setting in LOAD_SETTINGS]


def load_settings_from(
    columns: Sequence[str | Sequence[str] | None],
) -> LoadSettingValues:
    """The mapping for column values selected in registry order."""
    return {
        setting.name: value if isinstance(value, str) else tuple(value)
        for setting, value in zip(LOAD_SETTINGS, columns, strict=True)
        if value
    }
