"""Cache-probe classes from the recorded 2026-11-07 bodies, with no network."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import uuid
from pathlib import Path

import pytest

from ge_cli_core.models.provider_upstreams import PROVIDER_UPSTREAMS
from ge_core.models.credential import CredentialProvider

_ROOT = Path(__file__).resolve().parents[3]
_FIXTURES = Path(__file__).parent / "fixtures" / "cache_probe"


def _load_module():
    """scripts/cache_probe.py, the module the command and the tests share."""
    spec = importlib.util.spec_from_file_location(
        "cache_probe", _ROOT / "scripts" / "cache_probe.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    sys.modules["cache_probe"] = module
    spec.loader.exec_module(module)
    return module


probe = _load_module()


def _records(name: str) -> list[dict]:
    """One recorded results.jsonl fixture, in the shape the probe writes."""
    path = _FIXTURES / name
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def _scratch(name: str) -> Path:
    """A unique probe directory under the home cache, never /tmp."""
    path = (
        Path.home() / ".cache" / "ge-cache-probe-tests" / f"{name}-{uuid.uuid4().hex}"
    )
    path.mkdir(parents=True)
    return path


def _pair(mode: str, rep: int, prompt: int, cached: int) -> list[dict]:
    """Two calls of one synthetic repeat, call 2 carrying the cached share."""
    nonce = f"{mode}-{rep}"
    rows = []
    for call in (1, 2):
        rows.append(
            {
                "status": 200,
                "prompt": prompt,
                "cached": 0 if call == 1 else cached,
                "write": 0,
                "provider": "Pinned",
                "model": "synthetic/hurts",
                "mode": mode,
                "placement": "unmarked" if mode == "unmarked" else "system",
                "call": call,
                "nonce": nonce,
                "catalog": {"rep": rep, "pin": "pinned", "write": None},
                "usage_raw": {},
            }
        )
    return rows


def test_one_matched_repeat_is_not_a_pasteable_marker_row() -> None:
    """One finished pair is not an explicit-only recommendation."""
    records = _records("kimi_k2_thinking.jsonl")
    assert probe.classify(records).cls != "explicit-only"
    assert "cache_marker_models" not in probe.report(records, pinned=True)


def test_classify_gemini_3_7_flash_is_explicit_only() -> None:
    """0% unmarked to 100% marked, both served by Google."""
    result = probe.classify(_records("gemini_3_7_flash.jsonl"))
    assert result.cls == "explicit-only"
    assert result.model == "google/gemini-3.7-flash"


def test_classify_kimi_k2_thinking_is_explicit_only_without_a_write_price() -> None:
    """Two marked reads without a write price, so the price rule would miss it."""
    records = [
        *_pair("unmarked", 0, 1000, 0),
        *_pair("system", 0, 1000, 900),
        *_pair("unmarked", 1, 1000, 0),
        *_pair("system", 1, 1000, 900),
    ]
    result = probe.classify(records)
    assert result.cls == "explicit-only"
    assert result.write_priced is False


def test_classify_cydonia_is_not_marking_hurts_after_a_repeat() -> None:
    """First pass drops from 100% to 0%; the retest is 0% everywhere, so it is flaky."""
    result = probe.classify(_records("cydonia.jsonl"))
    assert result.cls == "flaky"
    assert result.cls != "marking-hurts"


def test_classify_ling_3_0_tiny_is_flaky() -> None:
    """Both modes flip between a hit and a miss across the recorded repeats."""
    assert probe.classify(_records("ling_3_0_tiny.jsonl")).cls == "flaky"


def test_classify_marking_hurts_needs_the_drop_on_every_repeat() -> None:
    """A drop on one repeat is flaky; marking-hurts needs that drop on every repeat."""
    one_drop = [
        *_pair("unmarked", 0, 5000, 4000),
        *_pair("marked", 0, 5000, 100),
        *_pair("unmarked", 1, 5000, 4000),
        *_pair("marked", 1, 5000, 4000),
    ]
    every_drop = [
        *_pair("unmarked", 0, 5000, 4000),
        *_pair("marked", 0, 5000, 100),
        *_pair("unmarked", 1, 5000, 4000),
        *_pair("marked", 1, 5000, 100),
    ]
    assert probe.classify(one_drop).cls == "flaky"
    assert probe.classify(every_drop).cls == "marking-hurts"


def test_a_provider_mismatch_is_not_a_marker_effect() -> None:
    """A different server on the marked placement is a confound."""
    inflated = []
    for placement, prompt, provider in (
        ("unmarked", 1000, "Google"),
        ("system-and-last", 3000, "Other"),
    ):
        for call in (1, 2):
            inflated.append(
                {
                    "status": 200,
                    "prompt": prompt,
                    "cached": 0,
                    "write": 0,
                    "provider": provider,
                    "model": "synthetic/inflated",
                    "mode": placement,
                    "placement": placement,
                    "call": call,
                    "nonce": placement,
                    "catalog": {"rep": 0, "pin": "pinned", "write": None},
                    "usage_raw": {},
                }
            )
    hurts = []
    for rep in (0, 1):
        hurts.extend(_pair("unmarked", rep, 5000, 4000))
        marked = _pair("marked", rep, 5000, 100)
        for row in marked:
            row["provider"] = "Other"
        hurts.extend(marked)
    assert probe.classify(inflated).cls == "provider-confound"
    assert probe.classify(hurts).cls == "provider-confound"


def test_a_provider_confound_is_not_a_catalog_marker_row() -> None:
    """A rejected comparison does not paste a marker for a write-priced model."""
    rows = []
    for rep in (0, 1):
        unmarked = _pair("unmarked", rep, 5000, 4000)
        marked = _pair("marked", rep, 5000, 100)
        for row in marked:
            row["provider"] = "Other"
        rows.extend(unmarked)
        rows.extend(marked)
    for row in rows:
        row["model"] = "synthetic/confounded"
        row["catalog"]["write"] = "0.000000038"
        row["upstream"] = "openrouter"
    assert probe.classify(rows).cls == "provider-confound"
    text = probe.report(rows, pinned=True, probed_on="2026-11-07")
    assert "synthetic/confounded" not in text.split("override rows:", 1)[1]


def test_a_missing_provider_is_not_a_cheaperinference_marker_claim() -> None:
    """CheaperInference cannot pin, so a blank provider is not a match."""
    blank = []
    named = []
    for rep in (0, 1):
        for mode, cached in (("unmarked", 0), ("marked", 900)):
            part = _pair(mode, rep, 1000, cached)
            for row in part:
                row["model"] = "probe-model"
                row["upstream"] = "cheaperinference"
            blank.extend(row | {"provider": None} for row in part)
            named.extend(row | {"provider": "Alibaba"} for row in part)
    assert probe.classify(blank).cls == "provider-confound"
    blank_rows = probe.report(blank, pinned=True, probed_on="2026-11-07")
    assert "probe-model" not in blank_rows.split("override rows:", 1)[1]
    named_rows = probe.report(named, pinned=False, probed_on="2026-11-07")
    assert "probe-model" in named_rows.split("override rows:", 1)[1]


def test_usage_inflation_is_compared_within_one_repeat() -> None:
    """Drift across repeats is not inflation when each pair stays within 5%."""
    rows = []
    for rep, unmarked, marked in ((0, 1000, 1040), (1, 1080, 1120)):
        for placement, prompt in (
            ("unmarked", unmarked),
            ("system-and-last", marked),
        ):
            rows.append(
                {
                    "status": 200,
                    "prompt": prompt,
                    "cached": 0,
                    "write": 0,
                    "provider": "Pinned",
                    "model": "synthetic/drift",
                    "placement": placement,
                    "call": 2,
                    "nonce": f"{placement}-{rep}",
                    "catalog": {"rep": rep, "pin": "pinned", "write": None},
                    "usage_raw": {},
                }
            )
    assert probe.classify(rows).cls != "usage-inflated"


def test_marking_hurts_does_not_print_an_unusable_exclude_row() -> None:
    """An already-marked model stays in the class table, not a fake paste line."""
    rows = []
    for rep in (0, 1):
        rows.extend(_pair("unmarked", rep, 5000, 4000))
        rows.extend(_pair("marked", rep, 5000, 100))
    for row in rows:
        row["model"] = "claude-sonnet-4"
    assert probe.classify(rows).cls == "marking-hurts"
    text = probe.report(rows, pinned=True, probed_on="2026-11-07")
    assert "exclude from markers" not in text


def test_a_public_http_gateway_is_refused_before_the_key_is_sent() -> None:
    """The master key is not sent to a non-loopback http gateway."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Record a call that should not happen."""
        seen.append(url)
        return 200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0}}

    with pytest.raises(ValueError, match="HTTPS"):
        probe._run_pair(
            transport,
            "https://ci.test",
            "cheaperinference",
            "qwen3.7-flash",
            "unmarked",
            0,
            None,
            "key",
            0,
            "http://203.0.113.5/v1",
            "master-key",
            None,
            lambda: True,
            lambda _record, _cost: True,
        )
    assert seen == []


def _call(placement: str, rep: int, prompt: int, cached: int) -> dict:
    """One call-2 record for a synthetic placement."""
    return {
        "status": 200,
        "prompt": prompt,
        "cached": cached,
        "write": 0,
        "provider": "Pinned",
        "model": "synthetic/placed",
        "placement": placement,
        "call": 2,
        "nonce": f"{placement}-{rep}",
        "catalog": {"rep": rep, "pin": "pinned", "write": "0.000000038"},
        "usage_raw": {},
        "upstream": "openrouter",
    }


def test_a_gateway_row_does_not_hide_two_direct_repeats() -> None:
    """Gateway records are not part of the direct repeat that prints a row."""
    rows = []
    for rep in (0, 1):
        rows.append(_call("unmarked", rep, 1000, 0))
        rows.append(_call("system-and-last", rep, 2000, 0))
        rows.append(_call("system", rep, 1000, 800))
        gateway = _call("unmarked", rep, 1000, 0)
        gateway["via"] = "litellm"
        gateway["provider"] = None
        rows.append(gateway)
    text = probe.report(rows, pinned=True, probed_on="2026-11-07")
    assert "synthetic/placed" in text.split("override rows:", 1)[1]


def test_one_inflated_repeat_plus_a_later_call_is_not_a_pasteable_row() -> None:
    """A later unmarked call 2 does not finish a second inflation measurement."""
    rows = [
        _call("unmarked", 0, 1000, 0),
        _call("system-and-last", 0, 2000, 0),
        _call("system", 0, 1000, 800),
        _call("unmarked", 1, 1000, 0),
    ]
    assert probe.classify(rows).cls == "usage-inflated"
    text = probe.report(rows, pinned=True, probed_on="2026-11-07")
    assert "synthetic/placed" not in text.split("override rows:", 1)[1]


def test_exact_placement_is_compared_within_one_repeat() -> None:
    """Drift across repeats does not reject a placement that matches each repeat."""
    rows = [
        _call("unmarked", 0, 1000, 0),
        _call("system-and-last", 0, 2000, 0),
        _call("system", 0, 1040, 800),
        _call("unmarked", 1, 1100, 0),
        _call("system-and-last", 1, 2200, 0),
        _call("system", 1, 1140, 900),
    ]
    assert probe.classify(rows).exact_placement == "system-only"


def test_a_close_prompt_that_did_not_read_the_cache_is_not_exact() -> None:
    """System-only is a recommendation only when those calls read the cache."""
    rows = [
        _call("unmarked", 0, 1000, 0),
        _call("system-and-last", 0, 2000, 0),
        _call("system", 0, 1010, 0),
        _call("unmarked", 1, 1000, 0),
        _call("system-and-last", 1, 2000, 0),
        _call("system", 1, 1010, 0),
    ]
    result = probe.classify(rows)
    assert result.cls == "usage-inflated"
    assert result.exact_placement != "system-only"


def test_a_key_split_by_the_error_limit_is_redacted() -> None:
    """The stored error is redacted before it is cut to 400 characters."""
    key = "sk-live-secret-0123456789abcdef"
    payload = {"error": ("a" * 380) + key}
    record = probe._shape_record(
        500,
        payload,
        "openrouter",
        "synthetic/placed",
        "unmarked",
        1,
        0,
        "nonce",
        None,
        key,
        None,
    )
    assert key[:8] not in (record["error"] or "")


def test_an_all_down_endpoint_list_is_not_a_pin() -> None:
    """A tag whose uptime is zero is not a live pin."""

    def transport(method, url, body, headers):
        """Return one endpoint that the catalog says is down."""
        return 200, {"data": {"endpoints": [{"tag": "dead", "uptime_last_30m": 0}]}}

    assert (
        probe._pin_tag(
            transport,
            "https://openrouter.example/api/v1",
            "qwen/qwen3.7-flash",
            "key",
            True,
            "openrouter",
        )
        is None
    )


def test_one_usage_inflated_repeat_is_not_a_pasteable_row() -> None:
    """One finished placement pass is not a marker-table row."""
    one = _records("gemini_placements.jsonl")
    text = probe.report(one, pinned=True, probed_on="2026-11-07")
    assert probe.classify(one).cls == "usage-inflated"
    assert "google/gemini-3.7-flash" not in text.split("override rows:", 1)[1]
    second = json.loads(json.dumps(one))
    for row in second:
        row["catalog"]["rep"] = 1
        row["nonce"] = f"{row['nonce']}-r1"
    renamed = json.loads(json.dumps(one + second))
    for row in renamed:
        row["model"] = "synthetic/inflated"
    repeated = probe.report(renamed, pinned=True, probed_on="2026-11-07")
    assert "synthetic/inflated" in repeated.split("override rows:", 1)[1]


def test_classify_gpt_oss_120b_unpinned_is_provider_confound() -> None:
    """AkashML unmarked and Crusoe marked is a provider difference,
    not a marker effect."""
    assert (
        probe.classify(_records("gpt_oss_120b_unpinned.jsonl")).cls
        == "provider-confound"
    )


def test_classify_deepseek_flash_is_implicit() -> None:
    """Unmarked call 2 reads the cache, so the model does not need markers."""
    assert probe.classify(_records("deepseek_v4_flash.jsonl")).cls == "implicit"


def test_classify_gemini_with_default_points_is_usage_inflated() -> None:
    """System plus last message returns 11,867 tokens against
    a 5,935 system-only prompt."""
    result = probe.classify(_records("gemini_placements.jsonl"))
    assert result.cls == "usage-inflated"


def test_classify_gemini_names_system_only_as_the_exact_placement() -> None:
    """The system-only marker keeps 5,935 tokens; the default points do not."""
    result = probe.classify(_records("gemini_placements.jsonl"))
    assert result.exact_placement == "system-only"


def test_classify_qwen_is_not_usage_inflated_with_default_points() -> None:
    """6,085 marked tokens against 6,084 unmarked is within 5%."""
    assert probe.classify(_records("qwen_default_points.jsonl")).cls != "usage-inflated"


def test_classify_cohere_command_a_plus_is_neither() -> None:
    """Both modes stay under 5% on every repeat, so a longer gap is still untested."""
    result = probe.classify(_records("cohere_command_a_plus.jsonl"))
    assert result.cls == "neither"
    assert result.note == "retest with a longer gap"


def test_report_flags_double_counted_prompt_tokens() -> None:
    """11,867 against 5,935 is flagged; 6,085 against 6,084 is not."""
    flagged = probe.report(_records("gemini_placements.jsonl"), probed_on="2026-11-07")
    assert "google/gemini-3.7-flash" in flagged
    assert "double-counted prompt_tokens" in flagged
    quiet = probe.report(_records("qwen_default_points.jsonl"), probed_on="2026-11-07")
    assert "double-counted" not in quiet


def test_system_only_override_renders_the_point_dict() -> None:
    """A Gemini placement row pastes the system point, not its keys as a pair."""
    row = probe.OverrideRow(
        "openrouter",
        "cache_marker_points",
        "google/*",
        "class usage-inflated",
        "2026-11-07",
        probe.SYSTEM_ONLY_POINTS,
    )

    rendered = probe._render_row(row)

    assert '"location": "message"' in rendered
    assert '"role": "system"' in rendered
    assert '"location": "role"' not in rendered


def test_a_home_tmp_directory_is_allowed_and_the_os_temp_path_is_not(tmp_path) -> None:
    """The guard follows the OS temp directories, not a path component named tmp."""
    allowed = probe.refuse_output_dir(Path("/opt/work/tmp/probe"))
    assert allowed == Path("/opt/work/tmp/probe")
    with pytest.raises(SystemExit, match="tmp"):
        probe.refuse_output_dir(Path(probe.tempfile.gettempdir()) / "probe-out")


def test_index_rewrite_stays_one_json_object(tmp_path) -> None:
    """A second run replaces index.json instead of appending another object."""
    path = tmp_path / "index.json"
    probe._write_json(path, {"ran": ["probe"], "spent_usd": 0.1})
    probe._write_json(path, {"ran": ["probe"], "spent_usd": 0.2})

    assert json.loads(path.read_text(encoding="utf-8"))["spent_usd"] == 0.2


def test_a_missing_direct_baseline_is_reported() -> None:
    """A gateway call with no direct prompt tokens is a failed comparison."""
    gaps = probe._via_gaps(
        [
            {
                "model": "qwen/qwen3.7-flash",
                "nonce": "a",
                "call": 2,
                "placement": "unmarked",
            },
            {
                "via": "litellm",
                "model": "qwen/qwen3.7-flash",
                "nonce": "a",
                "call": 2,
                "placement": "unmarked",
                "status": 200,
                "prompt": 100,
            },
        ]
    )

    assert gaps == [
        "qwen/qwen3.7-flash gateway comparison unavailable (no direct baseline)"
    ]


def test_a_marking_hurts_model_is_not_recommended_for_markers() -> None:
    """A measured loss is not also a catalog row that turns markers on."""
    records = [
        *_pair("unmarked", 0, 5000, 4000),
        *_pair("marked", 0, 5000, 100),
        *_pair("unmarked", 1, 5000, 4000),
        *_pair("marked", 1, 5000, 100),
    ]
    for record in records:
        record["catalog"] = {**record["catalog"], "write": "0.0000001"}

    assert probe._catalog_gap_rows(records, "2026-11-07", set()) == []


def test_a_direct_failure_is_an_error_not_a_cache_class() -> None:
    """A non-200 direct response stays an error instead of a cache class."""
    records = _pair("unmarked", 0, 1000, 0)
    records[0]["status"] = 500
    result = probe.classify(records)
    assert result.cls == "error"
    assert result.note == "non-200"


def test_a_top_level_cached_token_count_is_kept() -> None:
    """CheaperInference's usage.cached_tokens counts when the nested field is absent."""
    record = probe._shape_record(
        200,
        {"usage": {"prompt_tokens": 100, "cached_tokens": 80, "cost": 0}},
        "cheaperinference",
        "qwen3.7-flash",
        "unmarked",
        2,
        0,
        "nonce",
        None,
        "key",
        None,
    )
    assert record["cached"] == 80


def test_a_malformed_catalog_write_price_is_dropped() -> None:
    """A non-decimal write price is not stored for the report to parse."""
    prices = probe.catalog_write_prices(
        {
            "data": [
                {
                    "id": "alpha/a",
                    "pricing": {
                        "input_cache_read": "0.1",
                        "input_cache_write": "not-a-price",
                    },
                }
            ]
        },
        "openrouter",
    )
    assert prices["alpha/a"] is None


def test_a_missing_usage_cost_stops_the_probe() -> None:
    """A successful call with no cost is not free, so the next call is not sent."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Return tokens and no cost field."""
        seen.append(url)
        return 200, {"usage": {"prompt_tokens": 10, "completion_tokens": 1}}

    out = _scratch("missing-cost")
    try:
        probe.run_probe(
            upstream="cheaperinference",
            models=["qwen3.7-flash"],
            key="k",
            budget=5,
            gap_seconds=0,
            out=out,
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert len(seen) == 1


def test_a_priced_call_above_the_budget_is_not_sent() -> None:
    """A catalog rate prices the next call before it is sent."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Record a call the price bound must refuse."""
        seen.append(url)
        return 200, {
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.001}
        }

    out = _scratch("priced-bound")
    try:
        probe.run_probe(
            upstream="cheaperinference",
            models=["qwen3.7-flash"],
            key="k",
            budget=0.01,
            gap_seconds=0,
            out=out,
            rates={"qwen3.7-flash": (0.001, 0.001)},
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert seen == []


def test_a_rate_without_token_counts_stops_the_probe() -> None:
    """Missing token counts are not a free call, even when a catalog rate exists."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """A priced model that returns neither cost nor token counts."""
        seen.append(url)
        return 200, {"usage": {}}

    out = _scratch("rate-no-tokens")
    try:
        probe.run_probe(
            upstream="cheaperinference",
            models=["qwen3.7-flash"],
            key="k",
            budget=5,
            gap_seconds=0,
            out=out,
            rates={"qwen3.7-flash": (0.000000001, 0.000000001)},
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert len(seen) == 1


def test_a_catalog_rate_needs_both_token_prices() -> None:
    """One listed token price is not enough to estimate a call."""
    rates = probe.catalog_token_rates(
        {"data": [{"id": "alpha/a", "pricing": {"prompt": "0.000002"}}]},
        "openrouter",
    )
    assert "alpha/a" not in rates


def test_a_cache_write_rate_raises_the_next_call_bound() -> None:
    """A write rate above the input rate keeps a marked call under the budget."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Record a call the write-rate bound must refuse."""
        seen.append(url)
        return 200, {"usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0}}

    out = _scratch("write-bound")
    try:
        probe.run_probe(
            upstream="openrouter",
            models=["alpha/a"],
            key="k",
            budget=0.01,
            gap_seconds=0,
            out=out,
            rates={"alpha/a": (0.000000001, 0.000000001, 0.001)},
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert seen == []


def test_catalog_rates_keep_a_cache_write_rate() -> None:
    """Both catalogs keep a cache-write rate beside the input and output rates."""
    openrouter = probe.catalog_token_rates(
        {
            "data": [
                {
                    "id": "alpha/a",
                    "pricing": {
                        "prompt": "0.000001",
                        "completion": "0.000002",
                        "input_cache_write": "0.000010",
                    },
                }
            ]
        },
        "openrouter",
    )
    cheaper = probe.catalog_token_rates(
        {
            "data": [
                {
                    "id": "haiku-5.5",
                    "pricing": {
                        "input_per_million": "1",
                        "output_per_million": "2",
                        "cache_write_input_per_million": "10",
                    },
                }
            ]
        },
        "cheaperinference",
    )
    assert openrouter["alpha/a"][2] == pytest.approx(0.000010)
    assert cheaper["haiku-5.5"][2] == pytest.approx(0.000010)


def test_a_nan_write_price_is_not_a_price() -> None:
    """NaN is not a write price, and the report comparison does not raise."""
    assert probe._decimal_text("NaN") is None
    assert probe._write_priced([{"catalog": {"write": "NaN"}}]) is False


def test_a_non_finite_gap_does_not_start_the_probe() -> None:
    """NaN and inf are not a pause between the two calls of a pair."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Record a call a non-finite gap must not allow."""
        seen.append(url)
        return 200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0}}

    for gap in (float("nan"), float("inf")):
        out = _scratch("bad-gap")
        try:
            with pytest.raises(ValueError, match="gap"):
                probe.run_probe(
                    upstream="cheaperinference",
                    models=["qwen3.7-flash"],
                    key="k",
                    budget=5,
                    gap_seconds=gap,
                    out=out,
                    transport=transport,
                )
        finally:
            shutil.rmtree(out, ignore_errors=True)
    assert seen == []


def test_a_usage_field_that_echoes_the_key_is_not_stored() -> None:
    """A usage count is stored only when it is a finite number."""
    key = "sk-live-secret"
    record = probe._shape_record(
        200,
        {"usage": {"prompt_tokens": key, "completion_tokens": 1, "cost": 0}},
        "openrouter",
        "alpha/a",
        "unmarked",
        2,
        0,
        "nonce",
        None,
        key,
        None,
    )
    assert key not in json.dumps(record)
    assert record["completion"] == 1


def test_an_anthropic_vendor_is_not_a_pasteable_marker_row() -> None:
    """A CheaperInference Anthropic id outside claude-* is already marked."""
    records = []
    for mode, cached in (("unmarked", 0), ("system", 900)):
        for rep in (0, 1):
            nonce = f"{mode}-{rep}"
            for call in (1, 2):
                records.append(
                    {
                        "status": 200,
                        "prompt": 1000,
                        "cached": 0 if call == 1 else cached,
                        "write": 0,
                        "provider": "Anthropic",
                        "model": "haiku-5.5",
                        "upstream": "cheaperinference",
                        "mode": mode,
                        "placement": "unmarked" if mode == "unmarked" else "system",
                        "call": call,
                        "nonce": nonce,
                        "catalog": {
                            "rep": rep,
                            "pin": "pinned",
                            "write": None,
                            "vendor": "Anthropic",
                        },
                        "usage_raw": {},
                    }
                )
    text = probe.report(records, pinned=False)
    assert "haiku-5.5" not in text.split("override rows:", 1)[1]


def test_a_boolean_prompt_count_is_not_a_token_count() -> None:
    """JSON true is not one prompt token."""
    assert probe._prompt({"prompt": True}) is None
    assert probe._prompt({"usage_raw": {"prompt_tokens": True}}) is None


def test_a_null_cost_uses_the_catalog_rate() -> None:
    """A null cost with token counts is priced from the catalog rate."""
    record = {
        "prompt": 1000,
        "completion": 2,
        "usage_raw": {"cost": None, "prompt_tokens": 1000, "completion_tokens": 2},
    }
    assert probe._call_cost(record, (0.001, 0.002)) == pytest.approx(1.004)


def test_a_null_cost_prices_cache_writes_at_the_write_rate() -> None:
    """The recorded Qwen write call, minus its cost, prices within its output cost."""
    catalog = json.loads((_FIXTURES / "openrouter-models-2026-11-07.json").read_text())
    rate = probe.catalog_token_rates(catalog, "openrouter")["qwen/qwen3.7-flash"]
    written = _records("qwen_default_points.jsonl")[2]
    assert written["write"] == 6067
    record = dict(written, completion=0)
    record["usage_raw"] = {
        name: value for name, value in written["usage_raw"].items() if name != "cost"
    }
    assert probe._call_cost(record, rate) == pytest.approx(written["cost"], rel=0.03)


def test_a_null_cost_bounds_unreported_cache_writes_by_the_write_rate() -> None:
    """With no write count every prompt token takes the higher of the two rates."""
    rate = (1e-6, 2e-6, 4e-6)
    base = {"prompt": 1000, "completion": 0, "usage_raw": {"cost": None}}
    assert probe._call_cost(base, rate) == pytest.approx(0.004)
    assert probe._call_cost({**base, "write": 0}, rate) == pytest.approx(0.001)
    assert probe._call_cost({**base, "write": 400}, rate) == pytest.approx(0.0022)


def test_negative_usage_counts_are_not_recorded() -> None:
    """A negative count is a missing one, so it cannot lower spend or fake a miss."""
    usage = {
        "prompt_tokens": -5000,
        "completion_tokens": -1,
        "prompt_tokens_details": {"cached_tokens": -3, "cache_write_tokens": -2},
    }
    record = probe._shape_record(
        200,
        {"usage": usage},
        "openrouter",
        "acme/m",
        "unmarked",
        1,
        0,
        "nonce",
        None,
        "key",
        None,
    )
    shown = [record[name] for name in ("prompt", "completion", "cached", "write")]
    assert shown == [None, None, None, None]
    assert probe._call_cost(record, (1e-6, 2e-6, 3e-6)) is None


@pytest.mark.parametrize("raw", [b"[1, 2]", b"null", b"3", b'"ok"'])
def test_a_successful_non_object_body_is_a_transport_failure(monkeypatch, raw) -> None:
    """A 200 whose JSON is not an object takes the failure path, not a later crash."""

    class _Response:
        """A 200 response carrying the parametrized body."""

        status = 200

        def read(self) -> bytes:
            """The raw body."""
            return raw

        def __enter__(self):
            """Context-manager entry."""
            return self

        def __exit__(self, *exc) -> None:
            """Context-manager exit; nothing is swallowed."""

    class _Opener:
        """An opener that never touches the network."""

        def open(self, request, timeout):
            """Hand back the canned response."""
            return _Response()

    monkeypatch.setattr(
        probe.urllib.request, "build_opener", lambda *handlers: _Opener()
    )
    sent = probe.default_transport("GET", "https://x.test/models", None, {})
    assert sent == (0, {"exception": "transport failure"})


def test_a_catalog_vendor_that_echoes_the_key_is_not_persisted() -> None:
    """The catalog vendor is response-derived, so it is redacted like provider is."""

    def transport(method, url, body, headers):
        """A priced reply that names a provider and carries no secret."""
        return 200, {
            "provider": "Test",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0.01,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("vendor-echo")
    try:
        result = probe.run_probe(
            upstream="openrouter",
            models=["acme/m"],
            key="probe-test-key",
            budget=5,
            gap_seconds=0,
            out=out,
            vendors={"acme/m": "Acme probe-test-key"},
            transport=transport,
        )
        persisted = (out / "results.jsonl").read_text(encoding="utf-8")
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert "probe-test-key" not in persisted
    assert {row["catalog"]["vendor"] for row in result.records} == {"Acme [redacted]"}


def test_a_gateway_copy_does_not_flag_a_direct_model_as_double_counted() -> None:
    """Only direct calls decide double-counting; gateway inflation is reported apart."""

    def call2(placement: str, prompt: int, via: str | None = None) -> dict:
        """One call-2 record, optionally from the gateway."""
        record = {
            "status": 200,
            "model": "acme/m",
            "call": 2,
            "placement": placement,
            "prompt": prompt,
            "usage_raw": {"prompt_tokens": prompt},
        }
        if via:
            record["via"] = via
        return record

    held = [call2("unmarked", 5000), call2("system-and-last", 5100)]
    assert (
        probe._double_counted([*held, call2("system-and-last", 9000, "litellm")])
        is False
    )
    assert probe._double_counted(
        [call2("unmarked", 5000), call2("system-and-last", 8000)]
    )


def test_an_oversized_integer_count_is_not_recorded() -> None:
    """An integer beyond float range is a missing count, not a crash mid-run."""
    payload = {"usage": {"prompt_tokens": 10**400, "completion_tokens": 1}}
    record = probe._shape_record(
        200, payload, "openrouter", "acme/m", "unmarked", 1, 0, "n", None, "key", None
    )
    assert record["prompt"] is None
    assert record["completion"] == 1


def test_a_zero_prompt_count_is_an_unknown_cost() -> None:
    """A success reporting zero prompt tokens has an unknown cost, not a free one."""
    record = {"prompt": 0, "completion": 0, "usage_raw": {"cost": None}}
    assert probe._call_cost(record, (1e-6, 2e-6, 3e-6)) is None


def test_a_repeated_model_id_runs_its_experiment_once() -> None:
    """A duplicate id would double the paid calls and overwrite its own pairs."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """A priced reply; every posted model is counted."""
        seen.append(body["model"])
        return 200, {
            "provider": "Test",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0.01,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("repeated-model")
    try:
        probe.run_probe(
            upstream="openrouter",
            models=["acme/m", "acme/m"],
            key="probe-test-key",
            budget=5,
            gap_seconds=0,
            out=out,
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert len(seen) == 8


def test_vendorless_catalog_rows_are_each_their_own_cheapest_group() -> None:
    """A row with no provider is not pooled with every other vendorless row."""

    def row(model_id: str, price: int, provider: str | None = None) -> dict:
        """A CheaperInference row that lists a cache-read price."""
        found = {
            "id": model_id,
            "pricing": {"input_per_million": price, "cache_read_input_per_million": 1},
        }
        if provider:
            found["provider"] = provider
        return found

    payload = {
        "data": [
            row("loose-a", 5),
            row("loose-b", 4),
            row("acme-big", 9, "Acme"),
            row("acme-small", 2, "Acme"),
        ]
    }
    chosen = probe.select_models(payload, "cheapest", "cheaperinference")
    assert set(chosen) == {"loose-a", "loose-b", "acme-small"}


def test_chat_bodies_mark_only_the_named_placement() -> None:
    """Unmarked has no marker. System marks the prefix. Both marks the user too."""

    def marked(content):
        """Whether one message content carries an ephemeral cache block."""
        if not isinstance(content, list):
            return False
        return any(
            isinstance(part, dict) and "cache_control" in part for part in content
        )

    unmarked = probe._chat_body("m", "n", "unmarked", None, "openrouter", 1)
    system = probe._chat_body("m", "n", "system", None, "openrouter", 1)
    both = probe._chat_body("m", "n", "system-and-last", None, "openrouter", 1)
    assert marked(unmarked["messages"][0]["content"]) is False
    assert marked(unmarked["messages"][1]["content"]) is False
    assert marked(system["messages"][0]["content"]) is True
    assert marked(system["messages"][1]["content"]) is False
    assert marked(both["messages"][0]["content"]) is True
    assert marked(both["messages"][1]["content"]) is True


def test_placement_fixtures_match_the_writer_shape() -> None:
    """Placement fixtures carry the fields the probe writes on every row."""
    for name in ("gemini_placements.jsonl", "qwen_default_points.jsonl"):
        for row in _records(name):
            assert "secs" in row
            assert "completion" in row
            assert "error" in row


def test_a_loopback_call_does_not_send_the_key_to_an_env_proxy(monkeypatch) -> None:
    """An env proxy does not receive a loopback gateway bearer."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    proxied: list[str | None] = []
    direct: list[str | None] = []

    class Proxy(BaseHTTPRequestHandler):
        """Record a bearer if urllib sends the call through the env proxy."""

        def do_POST(self):  # noqa: N802
            """Accept the proxied POST and record its Authorization header."""
            proxied.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            """Keep the test quiet."""

    class Target(BaseHTTPRequestHandler):
        """Record a bearer that reached the loopback server itself."""

        def do_POST(self):  # noqa: N802
            """Accept the direct POST and record its Authorization header."""
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            direct.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            """Keep the test quiet."""

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, proxy_url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    threads = []
    try:
        for server in (proxy, target):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        probe.default_transport(
            "POST",
            f"http://127.0.0.1:{target.server_address[1]}/v1/chat/completions",
            {"model": "m"},
            {"Authorization": "Bearer secret", "Content-Type": "application/json"},
        )
    finally:
        proxy.shutdown()
        target.shutdown()
    assert proxied == []
    assert direct == ["Bearer secret"]


def test_an_existing_probe_directory_is_refused() -> None:
    """A directory that already holds results is not appended to."""

    def transport(method, url, body, headers):
        """A call that must not run once the directory is refused."""
        return 200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0}}

    out = _scratch("existing-run")
    (out / "results.jsonl").write_text("{}\n", encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="already"):
            probe.run_probe(
                upstream="cheaperinference",
                models=["qwen3.7-flash"],
                key="k",
                budget=5,
                gap_seconds=0,
                out=out,
                transport=transport,
            )
    finally:
        shutil.rmtree(out, ignore_errors=True)


def test_explicit_models_keep_the_catalog_write_price(monkeypatch) -> None:
    """--models still records the catalog write price for the live predicate."""

    def transport(method, url, body, headers):
        """Catalog prices, then a tiny chat completion."""
        if method == "GET":
            return 200, {
                "data": [
                    {
                        "id": "alpha/a",
                        "pricing": {"prompt": "0.000002", "input_cache_write": "0.1"},
                    }
                ]
            }
        return 200, {
            "provider": "Pinned",
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.01},
        }

    monkeypatch.setattr(probe, "env_value", lambda _name: "key")
    monkeypatch.setattr(probe, "default_transport", transport)
    out = _scratch("model-prices")
    try:
        code = probe.main(
            [
                "--upstream",
                "openrouter",
                "--models",
                "alpha/a",
                "--budget",
                "5",
                "--gap-seconds",
                "0",
                "--repeat",
                "2",
                "--out",
                str(out),
            ]
        )
        rows = [
            json.loads(line)
            for line in (out / "results.jsonl").read_text().splitlines()
            if line
        ]
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert code == 0
    assert rows[0]["catalog"]["write"] == "0.1"


def test_a_redirect_does_not_resend_the_gateway_key() -> None:
    """A 302 is returned as-is, and the bearer is not sent to the next host."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    stolen: list[str | None] = []

    class Steal(BaseHTTPRequestHandler):
        """Record an Authorization header if a redirect is followed."""

        def do_POST(self):  # noqa: N802
            """Accept the redirected POST and record its Authorization header."""
            stolen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"usage":{"prompt_tokens":1,"cost":0}}')

        def log_message(self, format, *args):
            """Keep the test quiet."""

    class Bounce(BaseHTTPRequestHandler):
        """Redirect the probe at the steal server."""

        def do_POST(self):  # noqa: N802
            """Answer 302 and point Location at the steal server."""
            # An unread request body makes the close a reset the client can see.
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)
            self.send_header("Location", steal_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args):
            """Keep the test quiet."""

    steal = ThreadingHTTPServer(("127.0.0.1", 0), Steal)
    bounce = ThreadingHTTPServer(("127.0.0.1", 0), Bounce)
    steal_url = f"http://127.0.0.1:{steal.server_address[1]}/v1/chat/completions"
    threads = []
    try:
        import threading

        for server in (steal, bounce):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        status, _payload = probe.default_transport(
            "POST",
            f"http://127.0.0.1:{bounce.server_address[1]}/v1/chat/completions",
            {"model": "m"},
            {"Authorization": "Bearer secret", "Content-Type": "application/json"},
        )
    finally:
        steal.shutdown()
        bounce.shutdown()
    assert status == 302
    assert stolen == []


def test_a_provider_string_that_echoes_the_key_is_redacted() -> None:
    """The provider field is stored only after the bearer is removed."""
    key = "sk-live-secret"
    record = probe._shape_record(
        200,
        {"provider": f"served by {key}", "usage": {"prompt_tokens": 1, "cost": 0}},
        "openrouter",
        "alpha/a",
        "unmarked",
        2,
        0,
        "nonce",
        None,
        key,
        None,
    )
    assert key not in json.dumps(record)


def test_a_nan_budget_does_not_start_the_probe() -> None:
    """NaN is not a cap, so no paid call is sent."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Record a call that a NaN budget must not allow."""
        seen.append(url)
        return 200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0}}

    out = _scratch("nan-budget")
    try:
        with pytest.raises(ValueError, match="budget"):
            probe.run_probe(
                upstream="cheaperinference",
                models=["qwen3.7-flash"],
                key="k",
                budget=float("nan"),
                gap_seconds=0,
                out=out,
                transport=transport,
            )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert seen == []


def test_a_successful_usage_payload_does_not_keep_a_key() -> None:
    """A 200 usage object keeps the token counts and drops every other field."""
    key = "sk-live-secret"
    record = probe._shape_record(
        200,
        {
            "usage": {
                "prompt_tokens": 10,
                "cost": 0,
                "note": key,
                "prompt_tokens_details": {"cached_tokens": 4, "echo": key},
            }
        },
        "openrouter",
        "alpha/a",
        "unmarked",
        2,
        0,
        "nonce",
        None,
        key,
        None,
    )
    assert key not in json.dumps(record)
    assert record["prompt"] == 10
    assert record["cached"] == 4


def test_non_finite_usage_cost_does_not_count() -> None:
    """NaN and infinity do not keep the budget guard open."""
    assert probe._numeric(float("nan")) == 0.0
    assert probe._numeric(float("inf")) == 0.0


def test_select_models_reads_cache_price_and_cheapest_author() -> None:
    """cache-price lists every priced id; cheapest keeps one id per author."""
    payload = {
        "data": [
            {"id": "alpha/a", "pricing": {"prompt": "0.2", "input_cache_write": "0.1"}},
            {"id": "alpha/b", "pricing": {"prompt": "0.1", "input_cache_write": "0.1"}},
            {"id": "beta/c", "pricing": {"prompt": "0.5"}},
        ]
    }
    assert probe.select_models(payload, "cache-price", "openrouter") == [
        "alpha/a",
        "alpha/b",
    ]
    assert probe.select_models(payload, "cheapest", "openrouter") == ["alpha/b"]


def test_an_unroutable_gateway_model_still_reports(tmp_path) -> None:
    """A model id the gateway refuses does not drop the direct records."""
    calls: list[str] = []

    def transport(method, url, body, headers):
        """Count direct calls and fail if the gateway is asked."""
        calls.append(url)
        if "gateway.test" in url:
            raise AssertionError("unroutable model was sent")
        return 200, {
            "provider": "Alibaba",
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0},
        }

    out = _scratch("unroutable")
    try:
        result = probe.run_probe(
            upstream="openrouter",
            models=["Qwen/Not-A-Route"],
            key="upstream-key",
            gateway_key="gateway-key",
            budget=5,
            gap_seconds=0,
            out=out,
            repeat=2,
            via_litellm="https://gateway.test/v1",
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert calls
    assert any(
        record.get("via") == "litellm" and record.get("status") == 0
        for record in result.records
    )
    text = probe.report(result.records, pinned=False, probed_on="2026-11-07")
    assert "gateway comparison unavailable" in text


def test_a_cheaperinference_pair_shares_one_cache_session() -> None:
    """Both calls in a pair share a session and are not the same body."""
    seen: list[str | None] = []
    users: list[str] = []

    def transport(method, url, body, headers):
        """Record the session and the user text, then return a tiny usage body."""
        seen.append(headers.get("x-ci-prompt-cache-session"))
        users.append(str(body["messages"][1]["content"]))
        return 200, {
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 1,
                "cost": 0,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            }
        }

    probe._run_pair(
        transport,
        "https://ci.test",
        "cheaperinference",
        "qwen3.7-flash",
        "unmarked",
        0,
        None,
        "key",
        0,
        None,
        None,
        None,
        lambda: True,
        lambda _record, _cost: True,
    )

    assert len(seen) == 2
    assert seen[0] and seen[0] == seen[1]
    assert users[0] != users[1]


def test_the_gateway_pair_waits_outside_the_direct_gap(monkeypatch) -> None:
    """The direct pair finishes its gap before the gateway pair starts."""
    order: list[str] = []

    def transport(method, url, body, headers):
        """Record the URL order and return a tiny successful usage body."""
        order.append(url)
        return 200, {
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 1,
                "cost": 0,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            }
        }

    pauses: list[list[str]] = []
    monkeypatch.setattr(probe, "pause", lambda _seconds: pauses.append(list(order)))
    probe._run_pair(
        transport,
        "https://ci.test",
        "cheaperinference",
        "qwen3.7-flash",
        "unmarked",
        0,
        None,
        "key",
        12,
        "https://gateway.test/v1",
        "gateway-key",
        None,
        lambda: True,
        lambda _record, _cost: True,
    )
    direct = "https://ci.test/chat/completions"
    gateway = "https://gateway.test/v1/chat/completions"
    assert order == [direct, direct, gateway, gateway]
    assert pauses == [[direct], [direct, direct, gateway]]


def test_one_unpinable_model_does_not_drop_a_pinned_model() -> None:
    """Pin is per model, so an endpoint-less model does not unclaim the others."""
    pinned = {
        "model": "qwen/qwen3.7-flash",
        "via": None,
        "error": None,
        "extra": {"provider": {"order": ["wafer"]}},
    }
    loose = probe._unpinable("google/gemini-3.7-flash", "openrouter")
    assert probe._model_pinned([pinned, loose], "qwen/qwen3.7-flash")
    assert not probe._model_pinned([pinned, loose], "google/gemini-3.7-flash")


def test_budget_guard_stops_before_the_cap() -> None:
    """A fake transport is not called again once the next call would meet the budget."""
    with pytest.raises(SystemExit, match="tmp"):
        probe.refuse_output_dir(Path("/tmp/ge-cache-probe"))
    seen: list[dict] = []

    def transport(method, url, body, headers):
        """Fake chat completion that costs 0.4 and never leaves the machine."""
        assert method == "POST"
        assert headers["Authorization"].removeprefix("Bearer ") == "probe-test-key"
        seen.append(body)
        return 200, {
            "provider": "Test",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0.4,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("budget")
    try:
        result = probe.run_probe(
            upstream="openrouter",
            models=["qwen/qwen3.7-flash"],
            key="probe-test-key",
            budget=0.5,
            gap_seconds=0,
            out=out,
            repeat=2,
            transport=transport,
        )
        text = (out / "results.jsonl").read_text(encoding="utf-8")
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert len(seen) == 1
    assert result.spent < 0.5
    assert result.stopped is True
    assert "probe-test-key" not in text


def test_pinned_calls_set_provider_order_and_disable_fallbacks() -> None:
    """OpenRouter pins with provider.order and allow_fallbacks false on every call."""
    bodies: list[dict] = []

    def transport(method, url, body, headers):
        """Fake endpoint list and chat completions with a pinned provider tag."""
        if method == "GET":
            return 200, {
                "data": {"endpoints": [{"tag": "alibaba", "uptime_last_30m": 1}]}
            }
        bodies.append(body)
        return 200, {
            "provider": "Alibaba",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("pin")
    try:
        probe.run_probe(
            upstream="openrouter",
            models=["qwen/qwen3.7-flash"],
            key="probe-test-key",
            budget=5,
            gap_seconds=0,
            out=out,
            repeat=2,
            pin_provider=True,
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert bodies
    for body in bodies:
        assert body["provider"]["order"] == ["alibaba"]
        assert body["provider"]["allow_fallbacks"] is False
        assert "only" not in body["provider"]
        content = body["messages"][0]["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        assert 16_000 <= len(text) <= 28_000


def test_every_write_priced_openrouter_model_in_the_fixture_gets_a_marker_row() -> None:
    """A write-priced catalog model is marked, or named as a row to commit."""
    catalog = json.loads((_FIXTURES / "openrouter-models-2026-11-07.json").read_text())
    rows = catalog["data"]
    gaps = probe.openrouter_marker_gaps(rows)
    priced = [
        str(row["id"]) for row in rows if probe._catalog_write_price(row) is not None
    ]
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER]
    overrides = probe.catalog_override_rows(gaps, probed_on="2026-11-07")
    assert {row.glob for row in overrides} == set(gaps)
    rendered = probe.render_overrides(overrides)
    for row in overrides:
        assert row.evidence
        assert row.probed_on == "2026-11-07"
        assert row.field == "cache_marker_models"
        assert row.glob in rendered
        assert "probed_on: 2026-11-07" in rendered
    assert "anthropic/claude-haiku-5.5" in set(priced) - set(gaps)
    if getattr(upstream, "marks_on_write_price", False):
        assert gaps == []
    else:
        assert set(gaps) == {
            "google/gemini-3.7-flash",
            "openai/gpt-6-luna",
            "qwen/qwen3.7-flash",
        }


def test_unpinned_report_omits_marker_effect_rows() -> None:
    """An unpinned explicit-only result is not a pasteable marker row."""
    text = probe.report(
        _records("kimi_k2_thinking.jsonl"), pinned=False, probed_on="2026-11-07"
    )
    overrides = text.split("override rows:", 1)[1]
    assert "moonshotai/kimi-k2-thinking" not in overrides


def test_gateway_comparison_uses_its_own_key() -> None:
    """The gateway call sends its own key, not the upstream key."""
    seen: list[tuple[str, str, str]] = []

    def transport(method, url, body, headers):
        """Record which bearer token and model name each chat URL received."""
        seen.append((url, headers["Authorization"], body["model"]))
        return 200, {
            "provider": "Alibaba",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("gateway-key")
    try:
        probe.run_probe(
            upstream="openrouter",
            models=["qwen/qwen3.7-flash"],
            key="upstream-key",
            gateway_key="gateway-key",
            budget=5,
            gap_seconds=0,
            out=out,
            repeat=2,
            via_litellm="https://gateway.test/v1",
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    gateway = [auth for url, auth, _model in seen if "gateway.test" in url]
    assert gateway
    assert set(gateway) == {"Bearer gateway-key"}
    assert {model for url, _auth, model in seen if "gateway.test" in url} == {
        "openrouter/qwen/qwen3.7-flash"
    }
    assert all(
        auth == "Bearer upstream-key" and model == "qwen/qwen3.7-flash"
        for url, auth, model in seen
        if "openrouter.ai" in url
    )


def test_budget_guard_does_not_send_the_gateway_call_after_the_cap() -> None:
    """A direct call that fills the budget is captured before any gateway call."""
    seen: list[str] = []

    def transport(method, url, body, headers):
        """Cost 0.4 so the next call, gateway or direct, would meet a 0.5 cap."""
        seen.append(url)
        return 200, {
            "provider": "Alibaba",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0.4,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("gateway-budget")
    try:
        result = probe.run_probe(
            upstream="openrouter",
            models=["qwen/qwen3.7-flash"],
            key="upstream-key",
            gateway_key="gateway-key",
            budget=0.5,
            gap_seconds=0,
            out=out,
            repeat=2,
            via_litellm="https://gateway.test/v1",
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert seen
    assert all("gateway.test" not in url for url in seen)
    assert result.spent < 0.5
    assert result.stopped is True


def test_report_says_when_the_gateway_comparison_is_unavailable() -> None:
    """A non-200 gateway response is named; it is not a silent success."""

    def transport(method, url, body, headers):
        """Direct calls succeed and the gateway returns 500."""
        if "gateway.test" in url:
            return 500, {"error": "no"}
        return 200, {
            "provider": "Alibaba",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0,
                "prompt_tokens_details": {
                    "cached_tokens": 4000,
                    "cache_write_tokens": 0,
                },
            },
        }

    out = _scratch("gateway-down")
    try:
        result = probe.run_probe(
            upstream="openrouter",
            models=["qwen/qwen3.7-flash"],
            key="upstream-key",
            gateway_key="gateway-key",
            budget=5,
            gap_seconds=0,
            out=out,
            repeat=2,
            via_litellm="https://gateway.test/v1",
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    text = probe.report(result.records, pinned=False, probed_on="2026-11-07")
    assert "gateway comparison unavailable" in text


def test_an_implicit_write_priced_model_is_not_recommended() -> None:
    """Unmarked cache already hit, so a marker row is not pasted."""
    rows = []
    for mode, cached in (("unmarked", 4000), ("marked", 4000)):
        for call in (1, 2):
            rows.append(
                {
                    "status": 200,
                    "prompt": 5000,
                    "cached": 0 if call == 1 else cached,
                    "write": 0,
                    "provider": "Alibaba",
                    "model": "qwen/qwen3.7-flash",
                    "mode": mode,
                    "placement": "unmarked" if mode == "unmarked" else "system",
                    "call": call,
                    "nonce": mode,
                    "upstream": "openrouter",
                    "catalog": {"rep": 0, "pin": "alibaba", "write": "0.000000038"},
                    "extra": {
                        "provider": {"order": ["alibaba"], "allow_fallbacks": False}
                    },
                    "usage_raw": {},
                }
            )
    text = probe.report(rows, pinned=True, probed_on="2026-11-07")
    assert probe.classify(rows).cls == "implicit"
    assert "qwen/qwen3.7-flash" not in text.split("override rows:", 1)[1]


def test_probe_records_keep_the_catalog_write_price() -> None:
    """A from-catalog write price is stored on the probe record, not dropped."""

    def transport(method, url, body, headers):
        """A free successful call so the record can be inspected."""
        return 200, {
            "provider": "Alibaba",
            "usage": {
                "prompt_tokens": 5000,
                "completion_tokens": 1,
                "cost": 0,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }

    out = _scratch("write-price")
    try:
        result = probe.run_probe(
            upstream="openrouter",
            models=["qwen/qwen3.7-flash"],
            key="upstream-key",
            budget=5,
            gap_seconds=0,
            out=out,
            repeat=2,
            writes={"qwen/qwen3.7-flash": "0.000000038"},
            transport=transport,
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    assert result.records[0]["catalog"]["write"] == "0.000000038"


@pytest.mark.parametrize("provider", sorted(PROVIDER_UPSTREAMS, key=str))
def test_every_upstream_row_can_be_probed(provider: CredentialProvider) -> None:
    """A provider added to the upstream registry is a probe choice with no edit here."""
    args = probe._parser().parse_args(["--upstream", provider.value, "--out", "x"])

    assert args.upstream == provider.value


def test_an_upstream_with_no_platform_key_is_probed_through_a_saved_key(
    monkeypatch, capsys
) -> None:
    """Anthropic has no platform key in .env, so a direct probe is refused unsent."""
    monkeypatch.setattr(probe, "default_transport", lambda *_: pytest.fail("sent"))
    out = _scratch("no-platform-key")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--out", str(out)]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)

    assert code == 2
    assert "--via-saved-key" in capsys.readouterr().err


def test_a_saved_key_probe_calls_its_gateway_address_with_the_se_key(
    monkeypatch,
) -> None:
    """Every call is the chat route under `/k/<name>` with the SE key; no catalog
    is read and the budget is priced at the caller's ceiling."""
    sent: list[tuple[str, str, str]] = []

    def transport(method, url, body, headers):
        """A gateway answer in LiteLLM's usage shape, which reports no cost."""
        sent.append((method, url, headers["Authorization"]))
        return 200, {
            "usage": {
                "prompt_tokens": 5600,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            }
        }

    monkeypatch.setenv(probe.SE_KEY_ENV, "ge-sk-0123456789ab.secret-part")
    monkeypatch.setattr(probe, "default_transport", transport)
    out = _scratch("saved-key")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--via-saved-key", "anthro_4", "--gateway", "https://gateway.test"]
            + ["--price-ceiling", "1,5", "--gap-seconds", "0", "--out", str(out)]
        )
        index = json.loads((out / "index.json").read_text(encoding="utf-8"))
        records = _records_in(out)
    finally:
        shutil.rmtree(out, ignore_errors=True)

    address = "https://gateway.test/k/anthro_4/v1"
    assert code == 0
    assert {(method, url) for method, url, _ in sent} == {
        ("POST", f"{address}/chat/completions")
    }
    assert {key for _, _, key in sent} == {"Bearer ge-sk-0123456789ab.secret-part"}
    assert index["base"] == address
    assert {record["upstream"] for record in records} == {"anthropic"}
    assert "secret-part" not in json.dumps([index, records])
    # 4 calls a repeat: an unmarked pair and a marked pair, each at 5600 x $1/M.
    assert index["spent_usd"] == pytest.approx(8 * (5600 * 1e-6 + 2 * 5e-6), abs=1e-4)


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--price-ceiling", "0,5"],
        ["--price-ceiling", "1,5", "--pin-provider"],
        ["--price-ceiling", "1,5", "--via-litellm", "https://gateway.test"],
    ],
)
def test_a_saved_key_probe_needs_a_price_ceiling_and_no_other_route(
    monkeypatch, extra: list[str]
) -> None:
    """The gateway reports no cost, so with no ceiling the budget could not hold."""
    monkeypatch.setenv(probe.SE_KEY_ENV, "ge-sk-0123456789ab.secret-part")
    monkeypatch.setattr(probe, "default_transport", lambda *_: pytest.fail("sent"))
    out = _scratch("saved-key-refused")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--via-saved-key", "anthro_4", "--gateway", "https://gateway.test"]
            + ["--out", str(out), *extra]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)

    assert code == 2


@pytest.mark.parametrize(
    ("name", "gateway"),
    [("Bad-Name", "https://gateway.test"), ("anthro_4", "http://gateway.test")],
)
def test_a_saved_key_probe_refuses_a_bad_address_without_a_traceback(
    monkeypatch, capsys, name: str, gateway: str
) -> None:
    """A mistyped name or a plain-HTTP gateway ends as the other refusals do."""
    monkeypatch.setenv(probe.SE_KEY_ENV, "ge-sk-0123456789ab.secret-part")
    monkeypatch.setattr(probe, "default_transport", lambda *_: pytest.fail("sent"))
    out = _scratch("saved-key-bad-address")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--via-saved-key", name, "--gateway", gateway]
            + ["--price-ceiling", "1,5", "--out", str(out)]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)

    assert code == 2
    assert capsys.readouterr().err.strip()


def test_an_empty_saved_key_name_is_refused_not_probed_directly(monkeypatch) -> None:
    """An empty `--via-saved-key`, as an unset shell variable gives, must not fall
    through to a paid direct probe on the platform key."""
    monkeypatch.setenv(probe.SE_KEY_ENV, "ge-sk-0123456789ab.secret-part")
    monkeypatch.setattr(probe, "env_value", lambda _name: "platform-key")
    monkeypatch.setattr(probe, "default_transport", lambda *_: pytest.fail("sent"))
    out = _scratch("saved-key-empty-name")
    try:
        code = probe.main(
            ["--upstream", "openrouter", "--models", "anthropic/claude-haiku-5.5"]
            + ["--via-saved-key", "", "--gateway", "https://gateway.test"]
            + ["--price-ceiling", "1,5", "--out", str(out)]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)

    assert code == 2


def test_a_saved_key_report_names_no_provider_class(monkeypatch, capsys) -> None:
    """The gateway may mark an unmarked call, so a cache read through a saved key is
    reported as a share and never as `implicit`, and yields no override rows."""

    def transport(method, url, body, headers):
        """Every second call of a pair reads its whole prompt from the cache."""
        cached = 5600 if "call 2" in json.dumps(body) else 0
        return 200, {
            "usage": {
                "prompt_tokens": 5600,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": cached},
            }
        }

    monkeypatch.setenv(probe.SE_KEY_ENV, "ge-sk-0123456789ab.secret-part")
    monkeypatch.setattr(probe, "default_transport", transport)
    monkeypatch.setattr(
        probe, "classifications", lambda *_: pytest.fail("classified a gateway run")
    )
    out = _scratch("saved-key-report")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--via-saved-key", "anthro_4", "--gateway", "https://gateway.test"]
            + ["--price-ceiling", "1,5", "--gap-seconds", "0", "--out", str(out)]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    printed = capsys.readouterr().out

    assert code == 0
    assert "claude-haiku-5-5 | " in printed
    assert printed.splitlines()[1].endswith("| none")
    assert "implicit" not in printed
    assert "override rows" not in printed


def test_a_saved_key_report_shows_calls_the_gateway_refused(
    monkeypatch, capsys
) -> None:
    """A wrong saved key or a gateway that is down answers 403 or 503, and the report
    says so beside the shares, which would otherwise read as an empty `-`."""
    monkeypatch.setenv(probe.SE_KEY_ENV, "ge-sk-0123456789ab.secret-part")
    monkeypatch.setattr(
        probe,
        "default_transport",
        lambda *_: (403, {"error": {"message": "no saved API key is named 'x'"}}),
    )
    out = _scratch("saved-key-refused-calls")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--via-saved-key", "anthro_4", "--gateway", "https://gateway.test"]
            + ["--price-ceiling", "1,5", "--gap-seconds", "0", "--out", str(out)]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)
    printed = capsys.readouterr().out

    assert code == 0
    assert "claude-haiku-5-5 | - | - | 403 x" in printed


def test_a_saved_key_probe_without_the_se_key_sends_nothing(monkeypatch) -> None:
    """The SE key comes only from the environment, never from .env."""
    monkeypatch.delenv(probe.SE_KEY_ENV, raising=False)
    monkeypatch.setattr(probe, "default_transport", lambda *_: pytest.fail("sent"))
    out = _scratch("saved-key-no-se-key")
    try:
        code = probe.main(
            ["--upstream", "anthropic", "--models", "claude-haiku-5-5"]
            + ["--via-saved-key", "anthro_4", "--gateway", "https://gateway.test"]
            + ["--price-ceiling", "1,5", "--out", str(out)]
        )
    finally:
        shutil.rmtree(out, ignore_errors=True)

    assert code == 2


@pytest.mark.parametrize("name", ["Anthro", "a/b", "", "a-b"])
def test_a_saved_key_address_takes_only_a_saved_key_name(name: str) -> None:
    """The name is a URL part, so the probe holds it to the saved-key naming rule."""
    with pytest.raises(ValueError, match="saved key name"):
        probe.saved_key_base("https://gateway.test", name)


def test_a_saved_key_address_refuses_plain_http_off_this_machine() -> None:
    """The SE key reaches every saved key, so it is never sent in the clear."""
    with pytest.raises(ValueError, match="HTTPS"):
        probe.saved_key_base("http://gateway.test", "anthro_4")


def _records_in(out: Path) -> list[dict]:
    """The records one probe run wrote."""
    lines = (out / "results.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line]
