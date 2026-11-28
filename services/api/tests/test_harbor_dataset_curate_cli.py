"""`ge-ingest dataset-curate` -- the operator's half of the curator.

The subcommand exists because the corpus is 169.50 GB on an SMB mount and the
run that turns it into an envelope is a thing an operator starts, watches, and
reads numbers off. Those numbers are the point: the publication acceptance
compares a manifest digest and a dedup ratio against a previous run, so every
one of them is printed as its own `key=value` line rather than inside prose
somebody would have to parse back out.

The exit codes are the other half of the contract: a refused input is not a
crash, and a digest that came out wrong is neither.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from harbor_dataset_curate_support import write_strict_harbor_tree

from ge_api.cli import main
from ge_api.settings import get_api_settings


def test_dataset_curate_writes_an_envelope_and_prints_its_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--out",
            str(tmp_path / "envelope"),
        ]
    )

    captured = capsys.readouterr().out
    assert exit_code == 0
    assert "manifest_digest=sha256:" in captured
    assert "logical_bytes=" in captured
    assert "unique_bytes=" in captured
    assert "dedup_ratio=" in captured


@pytest.mark.parametrize(
    ("extra", "state"), [([], "done"), (["--limit", "0"], "stopped")]
)
def test_dataset_curate_logs_its_progress_pass(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, extra: list[str], state: str
) -> None:
    """The operator's curation counts its files as the publish worker's does."""
    caplog.set_level(logging.INFO, logger="ge_core.publish_progress")
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    files = sum(path.is_file() for path in (source / "tasks/alpha").rglob("*"))

    main(["dataset-curate", str(source), "--out", str(tmp_path / "out"), *extra])

    last = [r for r in caplog.records if r.name == "ge_core.publish_progress"][-1]
    counted = files if state == "done" else 0
    assert last.getMessage().startswith(
        f"publish_progress dataset=source stage=dataset_curate state={state} "
        f"files={counted} elapsed_s="
    )


def test_dataset_curate_exits_five_on_an_expected_digest_mismatch(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--out",
            str(tmp_path / "envelope"),
            "--expect-manifest-digest",
            f"sha256:{'0' * 64}",
        ]
    )

    assert exit_code == 5


def test_dataset_curate_limit_takes_the_first_n_members_in_ordinal_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--limit` is the frozen sample's own switch, so it has to be ordinal.

    `dataset.toml` states the member order and the curator honours it, which
    is what makes `--limit 2` mean the same two members on every machine. A
    sampled or set-ordered limit would produce a different envelope each run
    and no digest anybody could pin.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--out",
            str(tmp_path / "envelope"),
            "--limit",
            "2",
        ]
    )

    manifest = json.loads(
        (tmp_path / "envelope/harbor-dataset-manifest.v1.json").read_text()
    )
    assert exit_code == 0
    assert [task["source_task_id"] for task in manifest["tasks"]] == ["zulu", "alpha"]
    assert "task_total=2" in capsys.readouterr().out


def test_dataset_curate_writes_its_metrics_where_a_script_can_read_them(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")
    metrics_path = tmp_path / "metrics.json"

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--out",
            str(tmp_path / "envelope"),
            "--metrics-json",
            str(metrics_path),
        ]
    )

    metrics = json.loads(metrics_path.read_text())
    assert exit_code == 0
    assert metrics["manifest_digest"].startswith("sha256:")
    assert metrics["task_total"] == 2
    assert metrics["failure_total"] == 0
    assert metrics["logical_bytes"] > metrics["unique_bytes"]
    assert metrics["dedup_ratio"] > 1.0


def test_dataset_curate_exits_four_on_a_limit_of_zero(tmp_path: Path) -> None:
    """`--limit 0` is a typo, not a request for an empty envelope.

    A curator that honoured it would write a valid, signed, empty manifest and
    exit 0, and the frozen-sample run that asked for five members would report
    success having published none of them.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--out",
            str(tmp_path / "envelope"),
            "--limit",
            "0",
        ]
    )

    assert exit_code == 4
    assert not (tmp_path / "envelope/harbor-dataset-manifest.v1.json").exists()


def test_dataset_curate_honours_the_configured_task_byte_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A one-byte per-task limit refuses the tree (exit 4) instead of curating it."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    monkeypatch.setenv("GE_API_DATASET_MAX_TASK_BYTES", "1")
    get_api_settings.cache_clear()

    try:
        exit_code = main(
            ["dataset-curate", str(source), "--out", str(tmp_path / "envelope")]
        )
    finally:
        get_api_settings.cache_clear()

    assert exit_code == 4
