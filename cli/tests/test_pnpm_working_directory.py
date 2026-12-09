"""Package commands start where their pinned pnpm version can be selected."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import compile_graph
from scripts import run_touched_tests as gate


def test_web_install_uses_the_web_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The web install asks pnpm to resolve its pin from web, not the repository."""
    monkeypatch.chdir(tmp_path)
    run = Mock()
    monkeypatch.setattr(gate, "run", run)
    gate.ensure_web_dependencies()
    run.assert_any_call(["pnpm", "install", "--frozen-lockfile"], cwd="web")


@pytest.mark.parametrize(
    ("full", "expected"),
    [
        (True, ["pnpm", "exec", "vitest", "run"]),
        (
            False,
            ["pnpm", "exec", "vitest", "related", "--run", "src/a.ts", "src/a.test.ts"],
        ),
    ],
)
def test_web_checks_use_the_web_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: bool, expected: list[str]
) -> None:
    """Lint and either web test selection start in web with web-relative paths."""
    monkeypatch.chdir(tmp_path)
    test = tmp_path / "web/src/a.test.ts"
    test.parent.mkdir(parents=True)
    test.touch()
    (tmp_path / "web/node_modules").mkdir()
    run = Mock()
    monkeypatch.setattr(gate, "run", run)
    monkeypatch.setattr(gate, "web_readers", lambda _paths: [])
    monkeypatch.setattr(gate, "web_file_openers", lambda: [])
    monkeypatch.setattr(gate, "web_reader_modules", lambda: [])
    gate.execute(
        ["web/src/a.test.ts"],
        full_web=full,
        web_sources=[] if full else ["web/src/a.ts"],
    )
    run.assert_any_call(["pnpm", "exec", "eslint", "--", "src/a.test.ts"], cwd="web")
    run.assert_any_call(expected, cwd="web")


@pytest.mark.parametrize(
    ("package", "commands"),
    [
        (
            "landing",
            [
                ["pnpm", "install", "--frozen-lockfile"],
                ["pnpm", "run", "check"],
                ["pnpm", "test"],
            ],
        ),
        (
            "motion",
            [
                ["pnpm", "install", "--frozen-lockfile"],
                ["pnpm", "run", "typecheck"],
                ["pnpm", "test"],
            ],
        ),
    ],
)
def test_node_checks_use_the_package_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package: str,
    commands: list[list[str]],
) -> None:
    """Each package's install and checks run from that package."""
    monkeypatch.chdir(tmp_path)
    run = Mock()
    monkeypatch.setattr(gate, "run", run)
    gate.run_node_packages([f"{package}/fixture.txt"])
    for command in commands:
        run.assert_any_call(command, cwd=f"{package}/")


def test_motion_graph_install_uses_motion_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cold graph install uses motion's pin before selecting its compiler."""
    (tmp_path / "motion").mkdir()
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(compile_graph.subprocess, "run", run)
    compile_graph.compile_graph.cache_clear()
    compile_graph.compile_graph(str(tmp_path), *gate.NODE_PACKAGE_GRAPHS["motion/"])
    run.assert_called_once_with(
        ["pnpm", "install", "--frozen-lockfile"],
        cwd=str(tmp_path / "motion"),
        capture_output=True,
        text=True,
        check=False,
    )
