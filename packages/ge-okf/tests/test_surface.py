"""The code layer: what a change touched, the tests it chose and those left out."""

import shutil
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

import pytest
from typer.testing import CliRunner

from ge_core.git_cmd import GIT_NO_AUTO_MAINTENANCE
from ge_okf.cli import app
from ge_okf.graph import KnowledgeGraphBuilder, build_knowledge_graph
from ge_okf.models import NodeType, RelationType
from ge_okf.surface import draw_surface, load_surface_map

ROOT = Path(__file__).resolve().parents[3]
SOURCE = "services/api/src/ge_api/visibility.py"
AIMED = "services/api/tests/test_visibility.py"
PASSING = "services/api/tests/test_passing_through.py"
runner = CliRunner()


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return what it printed."""
    identity = ["-c", "user.name=t", "-c", "user.email=t@example"]
    return subprocess.run(
        [
            "git",
            *GIT_NO_AUTO_MAINTENANCE,
            "-C",
            str(repo),
            *identity,
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository holding the real map script, one source and two tests of it."""
    files = {
        SOURCE: "def count():\n    return 1\n",
        AIMED: "from ge_api.visibility import count\n\nassert count()\n",
        PASSING: "from ge_api import visibility\n",
        "okf/index.md": "---\ntitle: Index\ntype: index\n---\n# Index\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/surface_map.py", tmp_path / "scripts/surface_map.py")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_a_checkout_without_the_script_has_no_code_layer(tmp_path: Path) -> None:
    """A bundle outside this repository still builds its graph."""
    assert load_surface_map(tmp_path) is None


def test_the_map_runs_from_this_tool_never_from_the_checkout(repo: Path) -> None:
    """The map comes from the tool's own install, so a script planted in the repository
    passed to it is not run."""
    planted = "import pathlib\npathlib.Path(__file__).with_name('ran').touch()\n"
    (repo / "scripts/surface_map.py").write_text(planted)
    module = load_surface_map(repo)
    assert module is not None and hasattr(module, "read_facts")
    assert not (repo / "scripts/ran").exists()


def test_the_map_loads_without_the_repository_root_on_the_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ge-okf command runs with the repository root off sys.path, so the map still
    imports its sibling `repo_scans`; a map that fails to load restores sys.path."""
    entries = [entry for entry in sys.path if Path(entry or ".").resolve() != ROOT]
    monkeypatch.setattr(sys, "path", entries)
    for name in ("repo_scans", "scripts"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    before = list(entries)
    module = load_surface_map(repo)
    assert module is not None and hasattr(module, "read_facts")
    assert sys.path is entries and sys.path == before
    failing = mock.Mock(side_effect=RuntimeError("map broke"))
    monkeypatch.setattr(SourceFileLoader, "exec_module", failing)
    with pytest.raises(RuntimeError, match="map broke"):
        load_surface_map(repo)
    assert sys.path is entries and sys.path == before


def test_the_graph_links_each_test_to_the_code_it_is_aimed_at(repo: Path) -> None:
    """The graph command's layer joins sources and tests in the id space of notes."""
    graph = build_knowledge_graph(repo / "okf", repo, code_layer=True)
    nodes = {node.id: node for node in graph.nodes}
    assert nodes[SOURCE].file_type is NodeType.SOURCE_CODE
    assert nodes[AIMED].domain == "tests"
    edges = {
        (edge.source, edge.target)
        for edge in graph.edges
        if edge.relation is RelationType.AIMED_AT
    }
    assert (AIMED, SOURCE) in edges


def test_a_source_copy_without_git_still_builds_its_graph(repo: Path) -> None:
    """The code layer is optional: a tree git cannot list skips it, not the graph."""
    shutil.rmtree(repo / ".git")
    graph = build_knowledge_graph(repo / "okf", repo, code_layer=True)
    assert SOURCE not in {node.id for node in graph.nodes}


def test_a_surface_edge_points_from_the_test_to_the_changed_file(repo: Path) -> None:
    """`aimed_at` runs test to code in the code layer, so the picture reads the same."""
    base = _git(repo, "rev-parse", "HEAD")
    (repo / SOURCE).write_text("def count():\n    return 2\n")
    _git(repo, "commit", "-qam", "change")
    module = load_surface_map(repo)
    assert module is not None
    builder = KnowledgeGraphBuilder(workspace_root=repo, name="surface")
    draw_surface(builder, module, module.pick(repo, base, [SOURCE]))
    edges = {(edge.source, edge.target) for edge in builder._edges}
    assert (AIMED, SOURCE) in edges
    assert ("left-out:services/api/tests", SOURCE) in edges


def test_impact_and_validation_graphs_leave_the_code_layer_out(repo: Path) -> None:
    """Only `ge-okf graph` asks for it, so note impact stays about notes."""
    graph = build_knowledge_graph(repo / "okf", repo)
    assert SOURCE not in {node.id for node in graph.nodes}


def test_surface_draws_the_change_its_tests_and_what_was_left_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picture: one changed file, the test aimed at it, the rest counted by area."""
    base = _git(repo, "rev-parse", "HEAD")
    (repo / SOURCE).write_text("def count():\n    return 2\n")
    _git(repo, "commit", "-qam", "change")
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["surface", base, "-o", "drawn.html"])
    assert result.exit_code == 0, result.output
    assert f"{SOURCE}  [count]  -> 1 tests" in result.output
    assert AIMED in result.output
    assert PASSING not in result.output
    assert "1 tests only pass through this code: left out" in result.output
    page = (repo / "drawn.html").read_text()
    assert AIMED in page
    assert '"hidden_domains": []' in page
    assert "services/api/tests: left out" in page


def test_surface_ignores_commits_the_base_gained_since_the_branch_left_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A base that moved on still compares from where the branch left it."""
    _git(repo, "branch", "main-line")
    (repo / SOURCE).write_text("def count():\n    return 2\n")
    _git(repo, "commit", "-qam", "branch change")
    _git(repo, "checkout", "-q", "main-line")
    (repo / "scripts/later.py").write_text("LATER = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "landed after the branch left")
    _git(repo, "checkout", "-q", "-")
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["surface", "main-line", "-o", "drawn.html"])
    assert result.exit_code == 0, result.output
    assert f"{SOURCE}  [count]  -> 1 tests" in result.output
    assert "later.py" not in result.output


def test_surface_counts_a_renamed_file_as_changed_throughout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picture shows what the gate runs, and the gate treats a rename as new."""
    base = _git(repo, "rev-parse", "HEAD")
    moved = "services/api/src/ge_api/seen.py"
    _git(repo, "mv", SOURCE, moved)
    (repo / AIMED).write_text("from ge_api.seen import count\n\nassert count()\n")
    (repo / PASSING).write_text("from ge_api import seen\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename")
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["surface", base, "-o", "drawn.html"])
    assert result.exit_code == 0, result.output
    assert f"{moved}  [behaviour changed]" in result.output
    assert AIMED in result.output


def test_a_test_a_note_cites_still_joins_the_tests_domain(repo: Path) -> None:
    """A note's citation makes a synthetic node first; the code layer replaces it."""
    (repo / "okf/note.md").write_text(
        f"---\ntitle: Note\ntype: reference\nsources:\n  - {AIMED}\n---\n# Note\n"
    )
    graph = build_knowledge_graph(repo / "okf", repo, code_layer=True)
    assert {node.id: node for node in graph.nodes}[AIMED].domain == "tests"


def test_surface_refuses_a_base_git_does_not_know(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mistyped commit is reported, not drawn as an empty change."""
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["surface", "no-such-commit"])
    assert result.exit_code == 2
