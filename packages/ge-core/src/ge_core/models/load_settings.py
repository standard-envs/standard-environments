"""Optional settings an Unsloth Studio load takes and its status reports back: one
registry row each, read by the load request, the status parser and the run record."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "LOAD_SETTINGS",
    "MAX_COPIED_SETTINGS_BYTES",
    "LoadSetting",
    "LoadSettingValues",
    "configuration_settings",
    "copied_settings_bytes",
    "describe_load_setting",
    "load_request_fields",
    "over_copied_budget",
    "reported_load_settings",
]

#: A model's or a run's load settings; a setting that is absent was not set.
type LoadSettingValues = dict[str, str | tuple[str, ...]]

#: Codex security review (2026-11-28): reported settings are copied into every job
#: route; ~2 MiB × 500 routes ≈ 950 MB of writes per launch.
# Review finding shown invalid: the server is user-run, and the owner kept this bound
# with its dated finding above ("Keep the limit, dated").
MAX_COPIED_SETTINGS_BYTES = 32_768


def copied_settings_bytes(*facts: object) -> int:
    """The UTF-8 bytes of *facts* serialized, the size a job route copies of a model."""
    return len(json.dumps(facts, ensure_ascii=False).encode())


def over_copied_budget(*facts: object) -> bool:
    """Whether *facts* together pass `MAX_COPIED_SETTINGS_BYTES`."""
    return copied_settings_bytes(*facts) > MAX_COPIED_SETTINGS_BYTES


@dataclass(frozen=True)
class LoadSetting:
    """One setting of a Studio load: its `/v1/load` key and its `/v1/status` key."""

    name: str
    label: str
    request_key: str
    status_key: str
    kind: Literal["text", "tokens"]
    #: Runs that differ in it belong to different rounds; the rest only change speed.
    configuration: bool


LOAD_SETTINGS: tuple[LoadSetting, ...] = (
    LoadSetting(
        name="cache_type_kv",
        label="KV cache type",
        request_key="cache_type_kv",
        status_key="cache_type_kv",
        kind="text",
        configuration=True,
    ),
    LoadSetting(
        name="speculative_type",
        label="Speculative decoding",
        request_key="speculative_type",
        status_key="speculative_type",
        kind="text",
        configuration=False,
    ),
    LoadSetting(
        name="gpu_memory_mode",
        label="GPU memory mode",
        request_key="gpu_memory_mode",
        status_key="gpu_memory_mode",
        kind="text",
        configuration=False,
    ),
    LoadSetting(
        name="llama_extra_args",
        label="Extra arguments",
        request_key="llama_extra_args",
        status_key="requested_llama_extra_args",
        kind="tokens",
        configuration=True,
    ),
)


def _text(value: object) -> str | None:
    """A printable ASCII value, or None for anything else."""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        return None
    value = value.strip()
    return value or None


def _tokens(value: object) -> tuple[str, ...] | None:
    """An argument list as a tuple; None when it is not a list of strings."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def reported_load_settings(
    status: Mapping[str, object], *, within_budget: bool = True
) -> LoadSettingValues | None:
    """The settings a `/v1/status` body reports for its active model; None when an
    argument is unstorable or, unless `within_budget` is off, past the copied budget."""
    values: LoadSettingValues = {}
    for setting in LOAD_SETTINGS:
        reported = status.get(setting.status_key)
        if setting.kind == "text":
            text = _text(reported)
            if text is not None:
                values[setting.name] = text
            continue
        tokens = _tokens(reported)
        # A control character cannot be stored (Postgres refuses NUL in text).
        # Review (an empty argument refused as unprintable): `"".isprintable()` is True
        # in Python, so an empty token is storable and its report stays usable.
        storable = all(token.isprintable() for token in tokens or ())
        # Review (a reported list the load form will not resend): the form and the
        # load request cap a typed list at 32 entries of 200 characters. A longer one
        # set in Studio's own screen is still stored here and sent by automatic loads,
        # and the form says why its Load is off; that cap is not this parser's to move.
        if not storable:
            return None
        if tokens:
            values[setting.name] = tokens
    if within_budget and over_copied_budget(values):
        return None
    return values


def load_request_fields(
    values: Mapping[str, str | tuple[str, ...]] | None,
) -> dict[str, Any]:
    """The `/v1/load` keys in registry order: each set text value and every argument
    list, empty when unset, since a reload that leaves one out keeps the last load's."""
    fields: dict[str, Any] = {}
    for setting in LOAD_SETTINGS:
        value = (values or {}).get(setting.name)
        if setting.kind == "tokens":
            fields[setting.request_key] = list(value or ())
        elif value:
            fields[setting.request_key] = value
    return fields


def _fingerprint(arguments: Sequence[str]) -> str:
    """An argument list as `sha256:` and twelve hex digits, equal for equal lists."""
    # A guessed list can be checked against this unkeyed digest; a strong secret is
    # not guessable, and a keyed digest needs a secret the app does not hold.
    digest = hashlib.sha256(json.dumps(list(arguments)).encode()).hexdigest()
    return f"sha256:{digest[:12]}"


def describe_load_setting(value: str | Sequence[str] | None) -> str:
    """One setting's value for a message stored where anyone who sees the run reads
    it: text as it is, an argument list as its fingerprint, an unset one as none."""
    if not value:
        return "none"
    return value if isinstance(value, str) else _fingerprint(value)


def published_load_settings(
    values: Mapping[str, str | Sequence[str]] | None,
) -> dict[str, str]:
    """The set values as anyone may read them: text as it is, and an argument list as
    a fingerprint, since arguments are free text that can hold a key or a path."""
    published: dict[str, str] = {}
    for setting in LOAD_SETTINGS:
        value = (values or {}).get(setting.name)
        if not value:
            continue
        # Review (text settings published as typed): KV cache type and the two modes
        # are llama-server keywords (`q8_0`, `off`, `auto`); unlike an argument list
        # they are not free text a key or a path would be put in, and a round is
        # told apart by reading them.
        published[setting.name] = describe_load_setting(value)
    return published


def configuration_settings(
    values: Mapping[str, str | tuple[str, ...]] | None,
) -> LoadSettingValues:
    """The set values that define a run's configuration, in registry order."""
    return {
        setting.name: values[setting.name]
        for setting in LOAD_SETTINGS
        if setting.configuration and values and values.get(setting.name)
    }
