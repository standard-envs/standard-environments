"""Local validation shares declaration rules with import and authoring."""

from pathlib import Path

import pytest

from ge_cli._profile import check_profile, load_task_toml


def test_invalid_review_is_a_structural_failure(tmp_path: Path) -> None:
    """An unknown review method cannot pass CLI validation as unrelated metadata."""
    (tmp_path / "task.toml").write_text('[metadata.human_review]\nmethod = "judge"\n')
    with pytest.raises(ValueError, match="metadata.human_review"):
        load_task_toml(tmp_path)
    findings = check_profile(tmp_path)
    assert len(findings) == 1 and not findings[0].ok
    assert "metadata.human_review" in findings[0].detail


def test_unrelated_metadata_remains_compatible(tmp_path: Path) -> None:
    """Plain Harbor and unknown unrelated metadata retain existing parse behavior."""
    (tmp_path / "task.toml").write_text('[metadata]\ncustomer = "example"\n')
    assert load_task_toml(tmp_path) == {"metadata": {"customer": "example"}}


def test_static_validation_defers_unresolved_repository_review_defaults(
    tmp_path: Path,
) -> None:
    """Static profile validation defers only missing inherited repository defaults."""
    (tmp_path / "task.toml").write_text("[metadata.ge]\nhuman_review_enabled = true\n")
    config = load_task_toml(tmp_path)
    assert config["metadata"]["ge"]["human_review_enabled"] is True
    schema = next(
        finding
        for finding in check_profile(tmp_path)
        if finding.name == "task.toml schema"
    )
    assert schema.ok


def test_static_validation_keeps_invalid_review_metadata_strict(
    tmp_path: Path,
) -> None:
    """Deferral does not accept malformed recognized review settings."""
    (tmp_path / "task.toml").write_text(
        '[metadata.ge]\nhuman_review_enabled = "true"\n'
    )
    with pytest.raises(ValueError, match="metadata.ge"):
        load_task_toml(tmp_path)
    schema = next(
        finding
        for finding in check_profile(tmp_path)
        if finding.name == "task.toml schema"
    )
    assert not schema.ok
