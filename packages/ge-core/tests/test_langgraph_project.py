"""A graph staged for Harbor's LangGraph agent carries the ge_cli_core files it reads
and ge-core's own pins."""

from __future__ import annotations

import tomllib
from pathlib import Path

import ge_cli_core
from ge_core.harbor.langgraph_project import (
    GE_CLI_CORE_FILES,
    RUNNER_EXTRA,
    runner_pins,
    stage_project,
)

PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


def test_the_pins_are_the_ones_the_pyproject_declares_for_the_extra() -> None:
    """The metadata read gives back each `langgraph-runner` pin as written, and no
    pin of another extra."""
    extras = tomllib.loads(PYPROJECT.read_text())["project"]["optional-dependencies"]
    assert extras[RUNNER_EXTRA]
    assert sorted(runner_pins()) == sorted(extras[RUNNER_EXTRA])


def test_staging_copies_the_graph_beside_the_ge_cli_core_files_it_reads(
    tmp_path: Path,
) -> None:
    """The graph's own files stay where they were, the ge_cli_core files go under
    `ge_cli_core/`, and what an earlier staging left is gone."""
    graph = tmp_path / "graph"
    (graph / "pkg").mkdir(parents=True)
    (graph / "langgraph.json").write_text("{}")
    (graph / "pkg" / "mod.py").write_text("x = 1\n")
    dest = tmp_path / "staged"
    dest.mkdir()
    (dest / "stale.txt").write_text("left by an earlier staging")
    options = stage_project(graph, dest)
    staged = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    assert staged == {
        "langgraph.json",
        "pkg/mod.py",
        *(f"ge_cli_core/{name}" for name in GE_CLI_CORE_FILES),
    }
    assert options == {"project_path": str(dest), "dependency_overrides": runner_pins()}


def test_staged_files_hold_the_bytes_of_their_sources(tmp_path: Path) -> None:
    """Each staged file, the graph's own and every ge_cli_core one, holds the bytes of
    its source."""
    graph = tmp_path / "graph"
    (graph / "pkg").mkdir(parents=True)
    (graph / "langgraph.json").write_text('{"graphs": {}}')
    (graph / "pkg" / "mod.py").write_text("x = 1\n")
    dest = tmp_path / "staged"
    stage_project(graph, dest)
    assert (dest / "langgraph.json").read_text() == '{"graphs": {}}'
    assert (dest / "pkg" / "mod.py").read_text() == "x = 1\n"
    package = Path(ge_cli_core.__path__[0])
    for name in GE_CLI_CORE_FILES:
        source = (package / name).read_bytes()
        assert source
        assert (dest / "ge_cli_core" / name).read_bytes() == source
