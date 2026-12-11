from __future__ import annotations

import json

import pytest

from ge_cli_core.harbor.reward_errors import (
    INVALID_REWARD_MESSAGE,
    collect_reward_errors,
    normalize_reward_error_kind,
    parse_reward_errors,
    reward_error_category,
)


def _write(path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def test_collector_combines_root_and_every_namespaced_step(tmp_path) -> None:
    trial = tmp_path / "trial"
    _write(
        trial / "verifier/reward-errors.json",
        {
            "judged": {
                "status": "errored",
                "kind": "llm",
                "error": "root judge unavailable",
                "attempts": 3,
            }
        },
    )
    _write(
        trial / "steps/analyze/verifier/reward-errors.json",
        {
            "quality": {
                "status": "errored",
                "kind": "llm",
                "error": "step judge unavailable",
                "attempts": 2,
            }
        },
    )
    _write(trial / "steps/render/verifier/reward-errors.json", {})

    errors = collect_reward_errors(trial)

    assert set(errors) == {"judged", "analyze/quality"}
    assert errors["judged"]["attempts"] == 3
    assert errors["analyze/quality"]["attempts"] == 2


def test_collector_never_ignores_malformed_root_or_step_sidecars(tmp_path) -> None:
    trial = tmp_path / "trial"
    root = trial / "verifier/reward-errors.json"
    root.parent.mkdir(parents=True)
    root.write_text("{not-json")
    step = trial / "steps/analyze/verifier/reward-errors.json"
    _write(step, {"judged": {"status": "scored", "error": "wrong status"}})

    errors = collect_reward_errors(trial)

    assert errors["__verifier__"]["kind"] == "verifier"
    assert errors["__verifier__"]["error"] == INVALID_REWARD_MESSAGE
    assert errors["analyze/__verifier__"]["kind"] == "verifier"


@pytest.mark.parametrize(
    ("dimension", "kind", "expected"),
    [
        ("rubric", "llm", "judge"),
        ("rubric", "agent", "judge"),
        ("rubric", "jev", "judge"),
        ("reward", "aggregate", "aggregate"),
        ("configuration", "verifier", "verifier"),
        ("configuration", "future-kind", "verifier"),
        ("configuration", [], "verifier"),
        ("configuration", {}, "verifier"),
        ("__verifier__", "llm", "verifier"),
        ("step/__verifier__", "agent", "verifier"),
    ],
)
def test_reward_error_categories_fail_closed(
    dimension: str, kind: object, expected: str
) -> None:
    assert reward_error_category(dimension, kind) == expected


@pytest.mark.parametrize("kind", [[], {}], ids=["list-kind", "object-kind"])
def test_unhashable_unknown_kind_metadata_is_preserved_and_fails_closed(
    kind: object,
) -> None:
    parsed = parse_reward_errors(
        {
            "configuration": {
                "status": "errored",
                "kind": kind,
                "error": "unknown future metadata",
            }
        }
    )

    assert parsed["configuration"]["kind"] == kind
    assert reward_error_category("configuration", kind) == "verifier"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("llm", "llm"),
        ("agent", "agent"),
        ("jev", "jev"),
        ("programmatic", "programmatic"),
        ("aggregate", "aggregate"),
        ("pending", "pending"),
        ("verifier", "verifier"),
        ("future-kind", "unknown"),
        ("   ", "unknown"),
        ([], "unknown"),
    ],
)
def test_persisted_reward_error_kinds_use_a_fail_closed_allowlist(
    kind: object, expected: str
) -> None:
    assert normalize_reward_error_kind(kind) == expected
