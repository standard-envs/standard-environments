"""The recorded responses the other tests stand on keep the platform's shape and hold no key."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

from ra_test_support import DATASET, EARLY, TRIAL_PASSED_ONCE, WORLD

#: Keys the 2026-10-07 probe note lists per route, the ones this plugin reads.
EXPECTED = {
    f"/run-groups?dataset_id={DATASET}&limit=100&offset=0": {"items", "total", "limit", "offset"},
    f"/run-groups/{EARLY}": {"group_id", "dataset_id", "custom_benchmark_id", "created_at", "targets", "children"},
    f"/run-groups/{EARLY}/lineage?limit=200": {"items", "total", "limit", "next_cursor"},
    f"/trials/{TRIAL_PASSED_ONCE}": {
        "trial_id",
        "job_id",
        "task_id",
        "task_name",
        "agent_name",
        "model_name",
        "exception_type",
        "reward",
        "rewards",
        "attempt_outcome",
        "score_reason",
        "started_at",
    },
    f"/trials/{TRIAL_PASSED_ONCE}/files": {"files", "truncated", "directories"},
}
ESCAPED_AMPERSAND_PATTERN = re.compile(r"&amp;|\\u0026", re.IGNORECASE)
SIGNED_QUERY_PATTERN = re.compile(
    r"[?&;](?:x-goog-signature|googleaccessid|x-amz-signature|signature|sig)=",
    re.IGNORECASE,
)


def _strings_in_json(value: object) -> Iterator[str]:
    """Yield every string key and string value recursively from decoded JSON."""
    if isinstance(value, dict):
        for key, nested in value.items():
            if isinstance(key, str):
                yield key
            yield from _strings_in_json(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _strings_in_json(nested)
    elif isinstance(value, str):
        yield value


def _bundle_urls_in_json(value: object) -> Iterator[object]:
    """Yield bundle_url field values recursively from decoded JSON."""
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "bundle_url":
                yield nested
            yield from _bundle_urls_in_json(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _bundle_urls_in_json(nested)


def _is_fake_bundle_url(value: str) -> bool:
    """Return whether a bundle URL has a reserved host and an empty query."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return bool(
        parsed.scheme.casefold() in {"http", "https"}
        and parsed.hostname
        and parsed.hostname.casefold().endswith(".invalid")
        and not parsed.query
    )


def _bundle_url_check_counts(value: object) -> tuple[int, int]:
    """Return (non_null_count, unsafe_count) for bundle_url values in JSON."""
    non_null = [url for url in _bundle_urls_in_json(value) if url is not None]
    unsafe_count = sum(not isinstance(url, str) or not _is_fake_bundle_url(url) for url in non_null)
    return len(non_null), unsafe_count


def _has_signed_query_parameter(value: str) -> bool:
    """Return whether a decoded string contains a signed URL query parameter."""
    normalized = ESCAPED_AMPERSAND_PATTERN.sub("&", value)
    return bool(SIGNED_QUERY_PATTERN.search(normalized))


def _signed_string_count(value: object) -> int:
    """Count decoded JSON strings carrying a signed URL query parameter."""
    return sum(_has_signed_query_parameter(text) for text in _strings_in_json(value))


def test_recorded_responses_keep_the_keys_the_plugin_reads():
    """Recorded responses keep the keys the plugin reads."""
    for route, keys in EXPECTED.items():
        assert keys <= set(WORLD[route]), route
    lineage_row = WORLD[f"/run-groups/{EARLY}/lineage?limit=200"]["items"][0]
    assert {
        "task_id",
        "target_ordinal",
        "sample_ordinal",
        "attempt_number",
        "job_id",
        "status",
        "failure_reason",
    } <= set(lineage_row)
    job = next(value for key, value in WORLD.items() if key.startswith("/jobs/"))
    assert {"job_id", "task_id", "status", "trial_ids", "failure_reason", "last_error", "started_at"} <= set(job)
    file_row = WORLD[f"/trials/{TRIAL_PASSED_ONCE}/files"]["files"][0]
    assert set(file_row) == {"path", "media_type", "size_bytes", "modified_at", "previewable", "downloadable"}
    task = next(value for key, value in WORLD.items() if key.startswith("/tasks/"))
    assert {"task_id", "org", "name", "capabilities"} <= set(task)
    assert {"key", "label", "primary"} <= set(task["capabilities"][0])


def test_recorded_responses_hold_no_key_and_no_home_path():
    """Recorded responses hold no key and no home path."""
    text = json.dumps(WORLD)
    assert not re.search(r"ge-sk-[A-Za-z0-9_-]{8,}", text)
    assert "/Users/" not in text


def test_recorded_bundle_urls_use_fake_hosts_and_empty_queries():
    """Bundle URL fields use reserved hosts and carry no query string."""
    non_null_count, unsafe_count = _bundle_url_check_counts(WORLD)

    assert non_null_count >= 1, "expected at least one non-null bundle_url in fixture"
    assert unsafe_count == 0, "bundle_url fixture values need .invalid hosts and empty queries"


def test_recorded_responses_hold_no_signed_url_parameters():
    """No decoded JSON string carries a signed URL query parameter."""
    assert _signed_string_count(WORLD) == 0, "fixture must not contain a signed query parameter"


def test_json_string_scanner_finds_signed_parameters_in_nested_text_and_keys():
    """The recursive guard finds signed parameters in text values and object keys."""
    names = ("X-Goog-Signature", "GoogleAccessId", "X-Amz-Signature", "Signature", "sig")
    for name in names:
        for separator in ("?", "&", ";"):
            samples = (
                {"nested": [{"__text__": f"download https://storage.invalid/bundle{separator}{name}=fake"}]},
                {f"https://storage.invalid/bundle{separator}{name}=fake": "response"},
            )
            for world in samples:
                assert _signed_string_count(world) == 1
    assert _signed_string_count({"nested": [{"__text__": "https://storage.invalid/bundle"}]}) == 0


def test_signed_guard_catches_review_edge_cases():
    """Guard catches nested URLs, quotes/brackets/IPv6, Signature=, escapes, and uppercase schemes."""
    signed_samples = (
        {"__text__": "https://h.invalid/p?redirect=https://o.invalid/x&sig=abc"},
        {
            "__text__": 'https://h.invalid/p?response-content-disposition=attachment;filename="a.zip"&X-Amz-Signature=abc'
        },
        {"__text__": "https://h.invalid/p?ids[]=1&sig=abc"},
        {"__text__": "http://[::1]:8000/p?sig=abc"},
        {"__text__": "https://cdn.invalid/k?Expires=1&Signature=abc&Key-Pair-Id=K"},
        {"__text__": "https://h.invalid/p?a=1&amp;X-Goog-Signature=abc"},
        {"__text__": r"https://h.invalid/p?a=1\u0026X-Goog-Signature=abc"},
        {"__text__": "HTTPS://h.invalid/p?X-Goog-Signature=abc"},
    )
    for sample in signed_samples:
        assert _signed_string_count(sample) == 1, sample["__text__"]
    assert _signed_string_count({"__text__": "signature=plain-prose-without-delimiter"}) == 0


def test_bundle_url_check_allows_null_when_non_null_invalid_exists():
    """Null bundle_url values pass only when a non-null .invalid URL is also present."""
    mixed_world = {
        "/tasks/1": {"bundle_url": None},
        "/tasks/2": {"bundle_url": "https://storage.invalid/cas/sha256/ab/cd/abcd"},
    }
    assert _bundle_url_check_counts(mixed_world) == (1, 0)
    assert _bundle_url_check_counts({"/tasks/1": {"bundle_url": None}}) == (0, 0)
    assert _bundle_url_check_counts({"/tasks/1": {"bundle_url": "https://storage.googleapis.com/b/o"}}) == (1, 1)
    assert _bundle_url_check_counts({"/tasks/1": {"bundle_url": "https://storage.invalid/b?x=1"}}) == (1, 1)
    assert _bundle_url_check_counts({"/tasks/1": {"bundle_url": 123}}) == (1, 1)
