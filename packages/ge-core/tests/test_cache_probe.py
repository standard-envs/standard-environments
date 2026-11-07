"""Cache-probe classes from the recorded 2026-11-07 bodies, with no network."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

from ge_core.models.credential import CredentialProvider
from ge_core.models.provider_upstreams import PROVIDER_UPSTREAMS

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
    """A probe output directory under the home cache, never /tmp."""
    path = Path.home() / ".cache" / "ge-cache-probe" / name
    shutil.rmtree(path, ignore_errors=True)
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


def test_classify_gemini_3_7_flash_is_explicit_only() -> None:
    """0% unmarked to 100% marked, both served by Google."""
    result = probe.classify(_records("gemini_3_7_flash.jsonl"))
    assert result.cls == "explicit-only"
    assert result.model == "google/gemini-3.7-flash"


def test_classify_kimi_k2_thinking_is_explicit_only_without_a_write_price() -> None:
    """Marked reads without a catalog write price, so the price rule would miss it."""
    result = probe.classify(_records("kimi_k2_thinking.jsonl"))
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
