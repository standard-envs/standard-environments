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


def test_the_comparison_brief_keeps_the_graders_answers_out_of_prompt_changes(tmp_path):
    """The comparison brief proposes prompt changes too, so it carries the one shared rule."""
    inputs, out = tmp_path / "inputs", tmp_path / "out"
    inputs.mkdir()
    snapshot = {
        "baseline_analysis_id": "a",
        "sources": [source("a", [entry("one", 0)]), source("b", [entry("one", 1)])],
    }
    (inputs / "comparison.json").write_text(json.dumps(snapshot))
    assert ra_fetch.main(["--comparison", "id", "--recorded", str(inputs), "--out", str(out), "--json"]) == 0
    brief = " ".join((out / "briefs" / "comparison.md").read_text().split())
    assert " ".join(ra_common.suggestion_rules().split()) in brief


def test_the_comparison_brief_asks_for_no_changes_verdicts_or_efficiency(tmp_path):
    """Review (Sonnet, PR B): 0.21.0 reports suggest no changes and weigh no cost or time, and their
    `recommendations.json` is empty, so the comparison asks for neither changes nor verdicts."""
    inputs, out = tmp_path / "inputs", tmp_path / "out"
    inputs.mkdir()
    snapshot = {
        "baseline_analysis_id": "a",
        "sources": [source("a", [entry("one", 0)]), source("b", [entry("one", 1)])],
    }
    (inputs / "comparison.json").write_text(json.dumps(snapshot))
    assert ra_fetch.main(["--comparison", "id", "--recorded", str(inputs), "--out", str(out), "--json"]) == 0
    brief = (out / "briefs" / "comparison.md").read_text()
    assert [w for w in ("Propose", "verdict", "efficiency", "recommendations.json") if w in brief] == []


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


def test_configuration_explosion_refused_before_task_aggregation(monkeypatch):
    """A small source snapshot cannot expand into thousands of configuration pairs."""

    def no_means(rows):
        """Cardinality admission must happen before any pair task work."""
        pytest.fail("task aggregation ran before pair admission")

    snapshot = {
        "baseline_analysis_id": "a",
        "sources": [source(key, [entry("one", 1, f"model-{i}") for i in range(33)]) for key in ("a", "b")],
    }
    monkeypatch.setattr(ra_compare, "means", no_means)
    with pytest.raises(ra_common.Fatal, match="configuration pairs"):
        ra_compare.calculate(snapshot)


def test_matched_task_explosion_is_refused(monkeypatch):
    """Matching repeated suites must not materialize an unbounded cross product."""
    rows = [entry(f"task-{task}", 1, f"model-{model}") for model in range(16) for task in range(40)]
    snapshot = {"baseline_analysis_id": "a", "sources": [source(key, rows) for key in ("a", "b")]}

    def no_output(value):
        """Matched-row admission must precede constructing any output."""
        pytest.fail("output construction ran before matched-row admission")

    monkeypatch.setattr(ra_compare, "measured_size", no_output)
    with pytest.raises(ra_common.Fatal, match="matched task rows"):
        ra_compare.calculate(snapshot)


def test_output_bytes_refused_without_publishing_partial_metrics(tmp_path, monkeypatch):
    """Long retained labels exceed output limits even below the row cardinality caps."""
    row = {**entry("one", 1), "task_name": "x" * 1000}
    snapshot = {"baseline_analysis_id": "a", "sources": [source(key, [row]) for key in ("a", "b")]}
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/comparison.json").write_text(json.dumps(snapshot))
    (tmp_path / "metrics.json").write_text("unchanged")
    monkeypatch.setattr(ra_compare, "MAX_METRICS_BYTES", 512, raising=False)
    with pytest.raises(ra_common.Fatal, match="metrics.*budget"):
        ra_compare.finish(tmp_path)
    assert (tmp_path / "metrics.json").read_text() == "unchanged"


def test_csv_bytes_refused_without_overwriting_outputs(tmp_path, monkeypatch):
    """Repeated configuration text cannot grow CSV beyond the publication limit."""
    snapshot = {
        "baseline_analysis_id": "a",
        "sources": [source(key, [entry("one", 1, "long-model-" * 100)]) for key in ("a", "b")],
    }
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/comparison.json").write_text(json.dumps(snapshot))
    (tmp_path / "metrics.json").write_text("old metrics")
    (tmp_path / "results.csv").write_text("old csv")
    monkeypatch.setattr(ra_compare, "MAX_CSV_BYTES", 512)
    with pytest.raises(ra_common.Fatal, match="CSV.*budget"):
        ra_compare.finish(tmp_path)
    assert (tmp_path / "metrics.json").read_text() == "old metrics"
    assert (tmp_path / "results.csv").read_text() == "old csv"


def test_limits_accept_complete_boundary_comparison(monkeypatch):
    """A matrix exactly at both limits retains every pair and matched task."""
    rows = [entry(task, 1, model) for model in ("m1", "m2") for task in ("t1", "t2")]
    snapshot = {"baseline_analysis_id": "a", "sources": [source(key, rows) for key in ("a", "b")]}
    monkeypatch.setattr(ra_compare, "MAX_CONFIGURATION_PAIRS", 4)
    monkeypatch.setattr(ra_compare, "MAX_MATCHED_TASK_ROWS", 8)
    metrics = ra_compare.calculate(snapshot)
    assert len(metrics["comparisons"]) == 4
    assert sum(len(row["matched_tasks"]) for row in metrics["comparisons"]) == 8
    assert all(row["unchanged"] == 2 for row in metrics["comparisons"])


def test_prepare_points_the_brief_at_per_source_files(tmp_path):
    """The analyst reads each source's summary and recommendations on their own and the
    computed metrics, never the whole snapshot (up to 32 MiB as sources grow)."""
    inputs, out = tmp_path / "inputs", tmp_path / "out"
    inputs.mkdir()
    snapshot = {
        "baseline_analysis_id": "a",
        "sources": [source("a", [entry("one", 0)]), source("b", [entry("one", 1)])],
    }
    snapshot["sources"][1]["files"]["SUMMARY.md"] = "# Candidate analysis\n"
    (inputs / "comparison.json").write_text(json.dumps(snapshot))

    assert ra_fetch.main(["--comparison", "id", "--recorded", str(inputs), "--out", str(out), "--json"]) == 0

    brief = (out / "briefs" / "comparison.md").read_text()
    assert "raw/comparison.json" not in brief and "raw/sources/<analysis id>/SUMMARY.md" in brief
    assert (out / "raw" / "sources" / "b" / "SUMMARY.md").read_text() == "# Candidate analysis\n"
    assert (out / "raw" / "sources" / "a" / "recommendations.json").read_text() == ('{"schema": 1, "suggestions": []}')
    assert (out / "raw" / "comparison.json").is_file()
