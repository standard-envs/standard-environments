"""The contributor CLI writes the shared scaffold without a subprocess fork."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ge_cli import _harbor
from ge_cli.main import app


def _tree(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (
            path.read_bytes(),
            path.stat().st_mode & 0o777,
        )
        for path in root.rglob("*")
        if path.is_file()
    }


def test_task_init_writes_the_shared_scaffold_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def subprocess_must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("task init must use the in-process shared scaffold")

    monkeypatch.setattr(_harbor, "harbor", subprocess_must_not_run)
    result = CliRunner().invoke(
        app,
        [
            "task",
            "init",
            "acme/demo",
            "--tasks-dir",
            str(tmp_path),
            "--description",
            "Shared bytes",
        ],
    )

    assert result.exit_code == 0, result.output
    module = importlib.import_module("ge_cli_core.harbor.scaffold")
    expected_root = tmp_path / "expected"
    module.write_task_scaffold(
        module.build_task_scaffold(org="acme", name="demo", description="Shared bytes"),
        expected_root,
    )
    assert _tree(tmp_path / "demo") == _tree(expected_root)


def test_task_init_is_immediately_valid_as_a_stock_harbor_task(tmp_path: Path) -> None:
    initialized = CliRunner().invoke(
        app,
        ["task", "init", "acme/demo", "--tasks-dir", str(tmp_path)],
    )
    task_dir = tmp_path / "demo"

    validated = CliRunner().invoke(
        app,
        [
            "task",
            "validate",
            str(task_dir),
            "--skip-run",
            "--skip-quality",
            "--json",
        ],
    )

    assert initialized.exit_code == 0, initialized.output
    assert task_dir.joinpath("environment").is_dir()
    assert validated.exit_code == 0, validated.output
    result = json.loads(validated.output)
    assert result["outcome"] == "not_run"
    assert result["schema_valid"] is True
