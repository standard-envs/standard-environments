"""A comparison pins its source reports and never pairs task versions by name."""

import json

import pytest
import ra_common
import ra_compare
import ra_fetch
import ra_report


def source(identifier, rows):
    """A staged source in the API's comparison_inputs shape."""
    return {
        "analysis_id": identifier,
        "manifest_digest": "sha256:" + identifier * 64,
        "files": {
            "metrics.json": json.dumps({"schema": 1, "extractor_version": 1, "executions": rows}),
            "SUMMARY.md": "# Source analysis\n",
            "recommendations.json": '{"schema": 1, "suggestions": []}',
        },
    }


def entry(task_id, reward, model="m"):
    """One scored execution, including the partial-credit case."""
    return {
        "task_id": task_id,
        "task_name": "same task name",
        "model": model,
        "harness": "codex",
        "outcome": "scored",
        "reward": reward,
    }


def test_exact_task_matching_and_configuration_matrix():
    """All baseline configurations stay separate and repeated attempts average per task."""
    found = ra_compare.calculate(
        {
            "baseline_analysis_id": "a",
            "sources": [
                source("a", [entry("one", 0), entry("one", 1), entry("old-version", 1), entry("one", 1, "other")]),
                source("b", [entry("one", 1), entry("new-version", 0)]),
            ],
        }
    )
    assert len(found["comparisons"]) == 2
    first = found["comparisons"][0]
    assert first["mean_paired_delta"] == 0.5
    assert first["matched_tasks"][0]["baseline_attempts"] == 2
    assert first["baseline_only"] == first["candidate_only"] == 1
    assert found["comparisons"][1]["mean_paired_delta"] == 0


def test_comparison_fetch_and_final_check(tmp_path):
    """The app's staged comparison produces report files and rejects an unstamped summary."""
    inputs, out = tmp_path / "inputs", tmp_path / "out"
    inputs.mkdir()
    snapshot = {
        "baseline_analysis_id": "a",
        "sources": [source("a", [entry("one", 0)]), source("b", [entry("one", 1)])],
    }
    (inputs / "comparison.json").write_text(json.dumps(snapshot))
    assert ra_fetch.main(["--comparison", "id", "--recorded", str(inputs), "--out", str(out), "--json"]) == 0
    assert ra_report.main(["finish", "--out", str(out), "--json"]) == 1
    stamp = ra_common.marker(ra_common.fingerprint(json.dumps(snapshot, sort_keys=True)))
    (out / "SUMMARY.md").write_text(f"# Comparison\n\nOne task improved.\n{stamp}\n")
    assert ra_report.main(["finish", "--out", str(out), "--json"]) == 0
    assert "delta" in (out / "results.csv").read_text()
    assert json.loads((out / "run.json").read_text())["sources"][0]["manifest_digest"] == "sha256:" + "a" * 64


def test_draft_lineage_pairs_preserve_the_changed_revisions():
    """Edited-versus-committed experiments pair recorded lineage with explicit draft provenance."""
    before = {**entry("one", 0), "draft_revision_id": "old"}
    after = {**entry("one", 1), "draft_revision_id": "new"}
    result = ra_compare.calculate(
        {"baseline_analysis_id": "a", "sources": [source("a", [before]), source("b", [after])]}
    )["comparisons"][0]
    assert result["mean_paired_delta"] == 1
    assert result["matched_tasks"][0]["baseline_draft_revisions"] == ["old"]
    assert result["matched_tasks"][0]["candidate_draft_revisions"] == ["new"]


def test_browser_and_saved_comparison_share_paired_contract():
    """Only scored repeats contribute scores and draft provenance on either surface."""
    from pathlib import Path

    fixture = json.loads((Path(__file__).parent / "fixtures/paired_metrics.json").read_text())
    sources = [
        {
            "analysis_id": key,
            "files": {"metrics.json": json.dumps({"schema": 1, "extractor_version": 1, "executions": fixture[key]})},
        }
        for key in ("baseline", "candidate")
    ]
    result = ra_compare.calculate({"baseline_analysis_id": "baseline", "sources": sources})
    matched = result["comparisons"][0]["matched_tasks"]
    assert len(matched) == 1
    for key in ("task_id", "baseline", "candidate", "delta"):
        assert matched[0][key] == fixture["expected"][key]
    assert (matched[0]["baseline_draft_revisions"] != matched[0]["candidate_draft_revisions"]) == fixture["expected"][
        "draft_changed"
    ]


def test_final_check_refuses_oversized_snapshot_before_writing_metrics(tmp_path, monkeypatch):
    """Bound the untrusted raw input even when its checksum file was replaced."""
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/comparison.json").write_bytes(b" " * 17)
    (tmp_path / "metrics.json").write_text("unchanged")
    monkeypatch.setattr(ra_compare, "MAX_SNAPSHOT_BYTES", 16)
    with pytest.raises(ra_common.Fatal, match="snapshot exceeds"):
        ra_compare.finish(tmp_path, expected_sha256="0" * 64)
    assert (tmp_path / "metrics.json").read_text() == "unchanged"
