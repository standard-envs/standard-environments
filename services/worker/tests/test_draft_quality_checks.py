"""Durable Harbor quality-check contract for immutable draft revisions."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

from ge_api.testing import write_bundle
from ge_cli_core.harbor.pin import HARBOR_PINNED_VERSION

EXPECTED_CRITERIA = {
    "behavior_in_task_description",
    "behavior_in_tests",
    "informative_test_structure",
    "anti_cheating_measures",
    "structured_data_schema",
    "pinned_dependencies",
    "typos",
    "tests_or_solution_in_image",
    "test_deps_in_image",
    "hardcoded_solution",
    "file_reference_mentioned",
}


def _quality_module():
    return importlib.import_module("ge_api.services.quality")


def _document(*, failed: str | None = None) -> dict[str, dict[str, str]]:
    return {
        name: {
            "outcome": (
                "fail"
                if name == failed
                else "not_applicable"
                if name == "structured_data_schema"
                else "pass"
            ),
            "explanation": f"bounded explanation for {name}",
        }
        for name in sorted(EXPECTED_CRITERIA)
    }


def _emit(wrapper: Path, document: object, output: Path) -> subprocess.CompletedProcess:
    result = wrapper / "check-result.json"
    result.write_text(json.dumps(document))
    output.mkdir()
    return subprocess.run(
        [
            sys.executable,
            str(wrapper / "tests" / "emit.py"),
            str(result),
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_pinned_quality_definition_has_the_exact_harbor_021_contract() -> None:
    definition = _quality_module().load_quality_definition()

    assert definition.harbor_version == HARBOR_PINNED_VERSION
    assert definition.agent == "claude-code"
    assert definition.model == "claude-sonnet-4-6"
    assert set(definition.criteria) == EXPECTED_CRITERIA
    assert len(definition.criteria) == 11
    assert definition.rubric_digest == (
        "sha256:0b2bf9e42e8a6290d9f43dab68c9ba61e5e00784deef0f586ca53af608f2903d"
    )
    assert definition.prompt_digest == (
        "sha256:49d7c0b529bd4bd42edcb5d342a0b865c27137bfe821ccc7923c280de61b9ed0"
    )
    # The fork's analyze-absolute-result-path patch names the result's absolute path.
    assert definition.output_digest == (
        "sha256:c3ee4ffa0468f0d5c462bdb43a23bd44102b2121f71ab65a1570a5947f4e6e3d"
    )


def test_wrapper_promotes_all_pass_and_not_applicable_to_normalized_evidence(
    tmp_path: Path,
) -> None:
    quality = _quality_module()
    source = write_bundle(tmp_path / "source", name="quality/normalized")
    wrapper = tmp_path / "wrapper"

    definition = quality.assemble_quality_check_task(source, wrapper)
    completed = _emit(wrapper, _document(), tmp_path / "verifier")

    assert completed.returncode == 0, completed.stderr
    assert definition.criteria == tuple(sorted(EXPECTED_CRITERIA))
    reward = json.loads((tmp_path / "verifier" / "reward.json").read_text())
    details = json.loads((tmp_path / "verifier" / "reward-details.json").read_text())
    assert reward == {"quality": 1, "reward": 1}
    criteria = details["quality"]["criteria"]
    assert {row["id"] for row in criteria} == EXPECTED_CRITERIA
    assert all(row["value"] == 1 for row in criteria)
    assert {row["raw"] for row in criteria} == {"pass", "not_applicable"}
    assert (wrapper / "environment" / "task" / "instruction.md").read_bytes() == (
        source / "instruction.md"
    ).read_bytes()


def test_wrapper_keeps_a_valid_fail_distinct_from_structural_failure(
    tmp_path: Path,
) -> None:
    quality = _quality_module()
    source = write_bundle(tmp_path / "source", name="quality/failing")
    wrapper = tmp_path / "wrapper"
    quality.assemble_quality_check_task(source, wrapper)

    valid = _emit(
        wrapper,
        _document(failed="anti_cheating_measures"),
        tmp_path / "valid-verifier",
    )
    assert valid.returncode == 0, valid.stderr
    reward = json.loads((tmp_path / "valid-verifier" / "reward.json").read_text())
    details = json.loads(
        (tmp_path / "valid-verifier" / "reward-details.json").read_text()
    )
    assert reward == {"quality": 0, "reward": 1}
    failed = [row for row in details["quality"]["criteria"] if row["raw"] == "fail"]
    assert [(row["id"], row["value"]) for row in failed] == [
        ("anti_cheating_measures", 0)
    ]

    malformed_wrapper = tmp_path / "malformed-wrapper"
    quality.assemble_quality_check_task(source, malformed_wrapper)
    malformed = _emit(
        malformed_wrapper,
        {"anti_cheating_measures": {"outcome": "pass"}},
        tmp_path / "invalid-verifier",
    )
    assert malformed.returncode != 0
    assert not (tmp_path / "invalid-verifier" / "reward.json").exists()
    assert not (tmp_path / "invalid-verifier" / "reward-details.json").exists()
