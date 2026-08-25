"""`ge-ingest dataset-curate` -- the operator's half of the curator.

The subcommand exists because the corpus is 169.50 GB on an SMB mount and the
run that turns it into an envelope is a thing an operator starts, watches, and
reads numbers off. Those numbers are the point: the publication acceptance
compares a manifest digest and a dedup ratio against a previous run, so every
one of them is printed as its own `key=value` line rather than inside prose
somebody would have to parse back out.

The exit codes are the other half of the contract. A curation gap is not a
crash and not a success -- it is a human's turn -- so it gets its own code.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from harbor_dataset_curate_support import write_curation_toml, write_strict_harbor_tree

from ge_api.cli import main


def test_dataset_curate_writes_an_envelope_and_prints_its_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    curation = write_curation_toml(tmp_path / "c.toml")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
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


def test_dataset_curate_exits_three_when_a_server_is_uncurated(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = write_curation_toml(tmp_path / "c.toml")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
            "--out",
            str(tmp_path / "envelope"),
        ]
    )

    assert exit_code == 3


def test_dataset_curate_exits_five_on_an_expected_digest_mismatch(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    curation = write_curation_toml(tmp_path / "c.toml")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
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
    curation = write_curation_toml(tmp_path / "c.toml")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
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
    curation = write_curation_toml(tmp_path / "c.toml")
    metrics_path = tmp_path / "metrics.json"

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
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


def test_dataset_curate_exits_four_when_the_curation_file_is_unreadable(
    tmp_path: Path,
) -> None:
    """Not a curation gap and not a digest mismatch, so not 3 and not 5.

    The codes exist so an operator's script can tell "your turn" from "this
    input is broken"; folding an unreadable file into the gap code would tell
    a script to go and fill in a field in a file that does not parse.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    curation = tmp_path / "c.toml"
    curation.write_text("[apps]\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
            "--out",
            str(tmp_path / "envelope"),
        ]
    )

    assert exit_code == 4
