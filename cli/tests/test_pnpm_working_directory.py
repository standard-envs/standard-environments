"""Package commands use the pushed tree's lockfiles and package directories."""

import subprocess
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from scripts import compile_graph
from scripts import run_touched_tests as gate


@pytest.mark.parametrize(
    ("locks", "manager"),
    [((), "pnpm"), (("bun.lock",), "bun"), (("pnpm-lock.yaml", "bun.lock"), "pnpm")],
)
def test_web_install_uses_the_web_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locks: tuple[str, ...],
    manager: str,
) -> None:
    """Web installs from its own lock, favoring pnpm if both locks are present."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "web").mkdir()
    for name in locks:
        (tmp_path / "web" / name).touch()
    run = Mock()
    monkeypatch.setattr(gate, "run", run)
    gate.ensure_web_dependencies()
    run.assert_any_call([manager, "install", "--frozen-lockfile"], cwd="web")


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
    ("full", "sources", "args"),
    [
        (True, None, ["run"]),
        (False, None, ["run", "src/a.test.ts", "src/reader.test.ts"]),
        (
            False,
            ["web/src/a.ts"],
            ["related", "--run", "src/a.ts", "src/a.test.ts", "src/reader.test.ts"],
        ),
    ],
)
def test_bun_web_checks_keep_vitest_selection_and_eslint_delimiter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: bool,
    sources: list[str] | None,
    args: list[str],
) -> None:
    """Bun passes lint's delimiter and every selected test argument from web."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "web/src").mkdir(parents=True)
    (tmp_path / "web/src/a.test.ts").touch()
    (tmp_path / "web/bun.lock").touch()
    (tmp_path / "web/node_modules").mkdir()
    run = Mock()
    monkeypatch.setattr(gate, "run", run)
    monkeypatch.setattr(gate, "web_readers", lambda _paths: ["web/src/reader.test.ts"])
    monkeypatch.setattr(gate, "web_file_openers", lambda: [])
    monkeypatch.setattr(gate, "web_reader_modules", lambda: [])

    gate.execute(["web/src/a.test.ts"], full_web=full, web_sources=sources)

    run.assert_any_call(
        ["bun", "run", "eslint", "--", "--", "src/a.test.ts"], cwd="web"
    )
    run.assert_any_call(["bun", "run", "vitest", *args], cwd="web")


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


@pytest.mark.parametrize(
    ("package", "changed", "check"),
    [
        ("motion", "motion/pnpm-lock.yaml", "typecheck"),
        ("landing", "web/src/components/brand-mark.tsx", "check"),
    ],
)
def test_bun_node_checks_keep_the_package_directory_and_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package: str,
    changed: str,
    check: str,
) -> None:
    """A deleted lock or an outside reader still selects the package's Bun checks."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / package).mkdir()
    (tmp_path / package / "bun.lock").touch()
    run = Mock()
    monkeypatch.setattr(gate, "run", run)

    gate.run_node_packages([changed])

    prerequisite = [call(["make", "web/node_modules"])] if package == "motion" else []
    assert run.call_args_list == [
        *prerequisite,
        call(["bun", "install", "--frozen-lockfile"], cwd=f"{package}/"),
        call(["bun", "run", check], cwd=f"{package}/"),
        call(["bun", "run", "test"], cwd=f"{package}/"),
    ]


@pytest.mark.parametrize(
    ("lock", "install"),
    [
        ("pnpm-lock.yaml", ["pnpm", "install", "--frozen-lockfile"]),
        ("bun.lock", ["bun", "install", "--frozen-lockfile"]),
    ],
)
def test_motion_graph_install_uses_motion_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock: str, install: list[str]
) -> None:
    """The cold graph install uses motion's pin before selecting its compiler."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "motion").mkdir()
    (tmp_path / "motion" / lock).touch()
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(compile_graph.subprocess, "run", run)
    compile_graph.compile_graph.cache_clear()
    assert gate.node_packages(["web/src/other.ts"]) == ["motion/"]
    run.assert_called_once_with(
        install,
        cwd=str(tmp_path / "motion"),
        capture_output=True,
        text=True,
        check=False,
    )
