"""The load-setting registry and its one `/v1/status` parser, on recorded bodies."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ge_core.models import load_settings
from ge_core.models.load_settings import (
    LOAD_SETTINGS,
    MAX_ARGUMENT_CHARACTERS,
    LoadSetting,
    configuration_settings,
    load_request_fields,
    reported_load_settings,
)

FIXTURES = Path(__file__).parent / "fixtures" / "studio_control"


def _status(name: str) -> dict[str, Any]:
    """One recorded `/v1/status` body."""
    return json.loads((FIXTURES / name).read_text())


def test_the_registry_names_the_four_settings_and_which_define_a_round() -> None:
    assert [setting.name for setting in LOAD_SETTINGS] == [
        "cache_type_kv",
        "speculative_type",
        "gpu_memory_mode",
        "llama_extra_args",
    ]
    assert {setting.name for setting in LOAD_SETTINGS if setting.configuration} == {
        "cache_type_kv",
        "llama_extra_args",
    }


def test_a_load_that_set_only_arguments_reports_them_and_the_two_modes() -> None:
    # Recorded 2026-10-04 from a load that sent llama_extra_args ["--top-k", "1"].
    assert reported_load_settings(_status("v1_status_loaded_extra_args.json")) == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }


def test_a_load_that_set_every_setting_reports_all_four() -> None:
    # Recorded 2026-10-07 from a load that sent q8_0, off, manual and two options.
    assert reported_load_settings(_status("v1_status_loaded_all_settings.json")) == {
        "cache_type_kv": "q8_0",
        "speculative_type": "off",
        "gpu_memory_mode": "manual",
        "llama_extra_args": ("--top-k", "1", "--seed", "42"),
    }


def test_a_load_that_cleared_its_arguments_reports_none() -> None:
    # Recorded 2026-10-07 from the reload that sent `llama_extra_args: []`.
    assert reported_load_settings(_status("v1_status_loaded_cleared.json")) == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
    }


def test_a_request_without_arguments_says_so() -> None:
    """Measured 2026-10-07: a reload that leaves the list out keeps the last load's."""
    assert load_request_fields({}) == {"llama_extra_args": []}
    assert load_request_fields(None) == {"llama_extra_args": []}
    assert load_request_fields({"cache_type_kv": "q8_0"}) == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": [],
    }


def test_a_load_that_set_nothing_reports_only_the_two_modes() -> None:
    # Recorded 2026-10-07: null KV cache type and null requested arguments.
    assert reported_load_settings(_status("v1_status_loaded_no_settings.json")) == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
    }


def test_an_argument_list_over_the_bound_is_an_unusable_report() -> None:
    body = _status("v1_status_loaded_extra_args.json")
    body["requested_llama_extra_args"] = ["--x", "a" * MAX_ARGUMENT_CHARACTERS]
    assert reported_load_settings(body) is None


@pytest.mark.parametrize("token", ["--x\x00", "a\nb", "\x1b[0m"])
def test_an_argument_with_a_control_character_is_an_unusable_report(token: str) -> None:
    """Postgres refuses a NUL in text, and the worker stores these in a shared tick."""
    body = _status("v1_status_loaded_extra_args.json")
    body["requested_llama_extra_args"] = ["--top-k", token]
    assert reported_load_settings(body) is None


def test_a_wrong_type_drops_that_setting_and_keeps_the_rest() -> None:
    body = _status("v1_status_loaded_extra_args.json")
    body["gpu_memory_mode"] = 7
    assert reported_load_settings(body) == {
        "speculative_type": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }


def test_a_new_registry_row_is_parsed_with_no_parser_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = LoadSetting(
        name="load_mode",
        label="Load mode",
        request_key="load_mode",
        status_key="requested_load_mode",
        kind="text",
        configuration=False,
    )
    monkeypatch.setattr(load_settings, "LOAD_SETTINGS", (*LOAD_SETTINGS, row))
    body = _status("v1_status_loaded_no_settings.json")
    body["requested_load_mode"] = "mlock"
    assert reported_load_settings(body)["load_mode"] == "mlock"
    assert load_request_fields({"load_mode": "mlock"}) == {
        "llama_extra_args": [],
        "load_mode": "mlock",
    }


def test_request_fields_use_each_settings_request_key() -> None:
    values = {
        "cache_type_kv": "q8_0",
        "speculative_type": "off",
        "gpu_memory_mode": "manual",
        "llama_extra_args": ("--top-k", "20"),
    }
    assert load_request_fields(values) == {
        "cache_type_kv": "q8_0",
        "speculative_type": "off",
        "gpu_memory_mode": "manual",
        "llama_extra_args": ["--top-k", "20"],
    }


def test_only_the_configuration_settings_define_a_round() -> None:
    values = {
        "cache_type_kv": "q8_0",
        "speculative_type": "off",
        "llama_extra_args": ("--top-k", "20"),
    }
    assert configuration_settings(values) == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--top-k", "20"),
    }
    assert configuration_settings({"speculative_type": "auto"}) == {}
    assert configuration_settings(None) == {}
