"""The load-setting registry and its one `/v1/status` parser, on recorded bodies."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from ge_core.models import load_settings
from ge_core.models.load_settings import (
    LOAD_SETTINGS,
    MAX_COPIED_SETTINGS_BYTES,
    LoadSetting,
    configuration_settings,
    copied_settings_bytes,
    describe_load_setting,
    load_request_fields,
    published_load_settings,
    reported_load_settings,
)

FIXTURES = Path(__file__).parent / "fixtures" / "studio_control"


def _status(name: str) -> dict[str, Any]:
    """One recorded `/v1/status` body."""
    return json.loads((FIXTURES / name).read_text())


def test_the_registry_names_the_four_settings_and_which_define_a_round() -> None:
    """The registry lists four settings; KV cache type and arguments define a round."""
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
    """A recorded status after a load with arguments parses to them and both modes."""
    # Recorded 2026-10-04 from a load that sent llama_extra_args ["--top-k", "1"].
    assert reported_load_settings(_status("v1_status_loaded_extra_args.json")) == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }


def test_a_load_that_set_every_setting_reports_all_four() -> None:
    """A recorded status after a load that set all four parses to all four."""
    # Recorded 2026-10-07 from a load that sent q8_0, off, manual and two options.
    assert reported_load_settings(_status("v1_status_loaded_all_settings.json")) == {
        "cache_type_kv": "q8_0",
        "speculative_type": "off",
        "gpu_memory_mode": "manual",
        "llama_extra_args": ("--top-k", "1", "--seed", "42"),
    }


def test_a_load_that_cleared_its_arguments_reports_none() -> None:
    """A recorded status after an explicit empty list holds no arguments."""
    # Recorded 2026-10-07 from the reload that sent `llama_extra_args: []`.
    assert reported_load_settings(_status("v1_status_loaded_cleared.json")) == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
    }


def test_the_published_form_names_arguments_by_fingerprint_never_by_text() -> None:
    """A stored tuple and a document's list of the same arguments publish alike."""
    values = {"cache_type_kv": "q8_0", "llama_extra_args": ("--api-key", "SECRET")}
    published = published_load_settings(values)
    assert published["cache_type_kv"] == "q8_0"
    assert re.fullmatch(r"sha256:[0-9a-f]{12}", published["llama_extra_args"])
    assert published == published_load_settings(
        {"cache_type_kv": "q8_0", "llama_extra_args": ["--api-key", "SECRET"]}
    )
    other = published_load_settings({"llama_extra_args": ("--api-key", "OTHER")})
    assert other["llama_extra_args"] != published["llama_extra_args"]
    assert published_load_settings(None) == {}
    # Publishing what is already published changes nothing.
    assert published_load_settings(published) == published


def test_a_message_names_an_argument_list_by_its_fingerprint() -> None:
    """A refusal is stored where anyone who sees the run reads it."""
    arguments = ("--api-key", "SECRET")
    fingerprint = published_load_settings({"llama_extra_args": arguments})
    assert describe_load_setting(arguments) == fingerprint["llama_extra_args"]
    assert describe_load_setting("q8_0") == "q8_0"
    assert describe_load_setting(None) == describe_load_setting(()) == "none"


def test_an_empty_argument_is_a_usable_token() -> None:
    """An option deliberately passed an empty value is stored and the report used."""
    reported = reported_load_settings(
        {"requested_llama_extra_args": ["--chat-template", ""], "cache_type_kv": "q8_0"}
    )
    assert reported == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--chat-template", ""),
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
    """A recorded status after a plain load parses to the two default modes."""
    # Recorded 2026-10-07: null KV cache type and null requested arguments.
    assert reported_load_settings(_status("v1_status_loaded_no_settings.json")) == {
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
    }


def _padded_report(pad: str) -> dict[str, Any]:
    """A recorded status whose argument list ends in *pad*."""
    body = _status("v1_status_loaded_extra_args.json")
    body["requested_llama_extra_args"] = ["--x", pad]
    return body


def test_a_report_past_the_old_text_bound_is_kept_whole() -> None:
    """No undated cap (Code rule 12): a 101-character text value parses as reported."""
    body = _status("v1_status_loaded_extra_args.json")
    body["cache_type_kv"] = "k" * 101
    settings = reported_load_settings(body)
    assert settings is not None
    assert settings["cache_type_kv"] == "k" * 101


@pytest.mark.parametrize("character", ["a", "é"])
def test_a_report_is_kept_to_the_copied_byte_budget_and_unusable_past_it(
    character: str,
) -> None:
    """The settings copied onto every job route total at most 32,768 UTF-8 bytes."""
    base = reported_load_settings(_padded_report(""))
    assert base is not None
    room = (MAX_COPIED_SETTINGS_BYTES - copied_settings_bytes(base)) // len(
        character.encode()
    )

    at_budget = reported_load_settings(_padded_report(character * room))
    past_budget = reported_load_settings(_padded_report(character * (room + 1)))

    assert at_budget is not None
    assert at_budget["llama_extra_args"] == ("--x", character * room)
    assert copied_settings_bytes(at_budget) <= MAX_COPIED_SETTINGS_BYTES
    assert past_budget is None


def test_a_report_of_many_text_settings_counts_toward_the_same_budget() -> None:
    """Text settings share the budget with the argument list, whatever carries it."""
    base = reported_load_settings(_padded_report(""))
    assert base is not None
    body = _padded_report(
        "p" * (MAX_COPIED_SETTINGS_BYTES - copied_settings_bytes(base))
    )
    assert reported_load_settings(body) is not None
    body["gpu_memory_mode"] = "auto" * 2
    assert reported_load_settings(body) is None


@pytest.mark.parametrize("token", ["--x\x00", "a\nb", "\x1b[0m"])
def test_an_argument_with_a_control_character_is_an_unusable_report(token: str) -> None:
    """Postgres refuses a NUL in text, and the worker stores these in a shared tick."""
    body = _status("v1_status_loaded_extra_args.json")
    body["requested_llama_extra_args"] = ["--top-k", token]
    assert reported_load_settings(body) is None


def test_a_wrong_type_drops_that_setting_and_keeps_the_rest() -> None:
    """A wrongly typed value is left out and the other settings still parse."""
    body = _status("v1_status_loaded_extra_args.json")
    body["gpu_memory_mode"] = 7
    assert reported_load_settings(body) == {
        "speculative_type": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }


def test_a_new_registry_row_is_parsed_with_no_parser_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row added to the registry is parsed and sent without any other edit."""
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
    """Each set value goes into the load request under its row's request key."""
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
    """Only the rows marked as configuration are returned as round-defining."""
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
