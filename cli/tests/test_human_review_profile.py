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
