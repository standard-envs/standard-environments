"""Plugin scripts load by path, so two files of one name stay different modules."""

from __future__ import annotations

import builtins
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from ge_core.plugin_script import _module_name, load

REPO = Path(__file__).resolve().parents[3]
_DATABASE_URL = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_snapshot_clash"
_CLI_SCRIPTS = (
    "packages/plugins/code-review/generator/generate.py",
    "packages/plugins/run-analysis/evals/generator/score.py",
    "packages/plugins/run-analysis/evals/generator/generate.py",
    "packages/plugins/run-analysis/evals/generator/collect_report.py",
    "packages/plugins/run-analysis/evals/generator/snapshot.py",
    "packages/plugins/benchmark-builder/evals/generator/generate.py",
    "packages/plugins/benchmark-builder/evals/generator/snapshot.py",
)
_BARE_STEMS = ("snapshot", "generate", "finish", "checks", "server", "collect_report")


def test_cached_module_with_a_different_file_raises(tmp_path: Path) -> None:
    """A cache entry for this path's name that points at another file is refused."""
    path = tmp_path / "snapshot.py"
    path.write_text("MARKER = 'real'\n")
    other = tmp_path / "other.py"
    other.write_text("MARKER = 'other'\n")
    name = _module_name(path.resolve())
    decoy = ModuleType(name)
    decoy.__file__ = str(other.resolve())
    sys.modules[name] = decoy
    try:
        with pytest.raises(ImportError):
            load(path)
    finally:
        sys.modules.pop(name, None)


def test_failed_exec_drops_the_cache_key(tmp_path: Path) -> None:
    """A script that raises is not left cached, and a fixed copy then loads."""
    path = tmp_path / "snapshot.py"
    path.write_text("raise RuntimeError('boom')\n")
    name = _module_name(path.resolve())
    try:
        with pytest.raises(RuntimeError, match="boom"):
            load(path)
        assert name not in sys.modules
        assert all(
            Path(getattr(module, "__file__", "") or "").resolve() != path.resolve()
            for module in sys.modules.values()
        )
        path.write_text("MARKER = 'fixed'\n")
        module = load(path)
        assert module.MARKER == "fixed"
        assert sys.modules.get("snapshot") is not module
    finally:
        sys.modules.pop(name, None)


def test_collect_report_stays_free_of_ge_core() -> None:
    """The report collector stays a stdlib script, with no ge_core import."""
    source = (
        REPO / "packages/plugins/run-analysis/evals/generator/collect_report.py"
    ).read_text()
    assert "ge_core" not in source


@pytest.fixture
def isolated_script_imports(monkeypatch):
    """Load real scripts with unused data/service imports isolated from startup."""
    # These names are used only when a command actually stages, generates or scores.
    exports = {
        "ge_api.db.session": "dispose_engine get_sessionmaker session_scope",
        "ge_api.db.tables": (
            "Analysis JobSubmission RunGroup User CanonicalDatasetPublication "
            "CanonicalDatasetTask Task TaskMetadataDocument TaskTaxonomyAssignment"
        ),
        "ge_api.db.tables.task_metadata": "SEARCH_LINES SEARCH_TEXT",
        "ge_api.schemas": "CustomBenchmarkWrite",
        "ge_api.plugin_inputs": (
            "RESPONSES_FILE StagingTarget run_reads stage_plugin_run staging_target"
        ),
        "ge_api.services.analyses": "AnalysisTargetSpec",
        "ge_api.services.benchmark_builder_tools": (
            "BuilderTools _task_row SHOWN UNTRUSTED"
        ),
        "ge_api.services.dataset_filters": "current_publication_ids taxonomy_match",
        "ge_api.services.dataset_reads": "list_publications",
        "ge_api.services.run_admission": "admitted_by_columns",
        "ge_api.services.task_catalog_search": (
            "LIMIT_COLUMNS CatalogFilters _members search_catalog"
        ),
        "ge_api.services.task_qa_tools": "PAGE_SIZE QaTools",
        "ge_api.services.task_tree": (
            "TaskFileNotFound TaskFileTooLarge TaskFileUnsupported TaskTreeUnavailable "
            "read_manifest read_manifest_file"
        ),
        "ge_core.adapters.factory": "build_services build_object_storage",
    }
    stubs = {}
    for module_name, names in exports.items():
        module = ModuleType(module_name)
        for name in names.split():
            # A command reaching an unused imported service fails instead of doing I/O.
            setattr(module, name, object())
        stubs[module_name] = module

    original_import = builtins.__import__
    script_files = {str(REPO / relative) for relative in _CLI_SCRIPTS}

    def script_import(name, globals=None, locals=None, fromlist=(), level=0):
        """Substitute only the named script's unused data dependencies."""
        if (
            globals
            and globals.get("__file__") in script_files
            and level == 0
            and name in stubs
            and fromlist
        ):
            assert all(hasattr(stubs[name], symbol) for symbol in fromlist)
            return stubs[name]
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", script_import)
    monkeypatch.setattr(sys, "path", list(sys.path))
    plugin_modules = {
        _module_name((REPO / relative).resolve())
        for relative in (
            *_CLI_SCRIPTS,
            "packages/plugins/code-review/generator/snapshot.py",
        )
    }
    for name in plugin_modules:
        # load() replaces a non-module entry; monkeypatch restores even an absent key.
        monkeypatch.setitem(sys.modules, name, None)


@pytest.mark.parametrize("relative", _CLI_SCRIPTS)
def test_each_script_still_runs_as_a_cli(
    relative: str, monkeypatch, capsys, isolated_script_imports
) -> None:
    """Each host script still answers --help when started as its own program."""
    if relative != "packages/plugins/run-analysis/evals/generator/collect_report.py":
        monkeypatch.chdir(REPO)
        monkeypatch.setattr(sys, "argv", [str(REPO / relative), "--help"])
        monkeypatch.setenv("GE_API_TEST_DATABASE_URL", _DATABASE_URL)
        with pytest.raises(SystemExit) as exited:
            runpy.run_path(str(REPO / relative), run_name="__main__")
        assert exited.value.code == 0
        assert "usage:" in capsys.readouterr().out
        return

    env = os.environ.copy()
    src = str(REPO / "packages/ge-core/src")
    previous = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src if not previous else src + os.pathsep + previous
    env["GE_API_TEST_DATABASE_URL"] = _DATABASE_URL
    completed = subprocess.run(
        [sys.executable, str(REPO / relative), "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
    )
    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout


def test_one_process_holds_each_plugins_snapshot(isolated_script_imports) -> None:
    """One process holds each plugin's snapshot, none under the bare name."""
    review = load(REPO / "packages/plugins/code-review/generator/generate.py")
    score = load(REPO / "packages/plugins/run-analysis/evals/generator/score.py")
    builder = load(
        REPO / "packages/plugins/benchmark-builder/evals/generator/generate.py"
    )
    built = load(
        REPO / "packages/plugins/benchmark-builder/evals/generator/snapshot.py"
    )
    assert review.snapshot is not score.snapshot
    assert review.snapshot is not built
    assert score.snapshot is not built
    assert hasattr(score.snapshot, "fetch_inputs")
    assert hasattr(review.snapshot, "build_case_repo")
    assert not hasattr(review.snapshot, "fetch_inputs")
    # A sibling test registers its own checks module under that bare name.
    # The clash is one of these loaded files sitting there.
    loaded = (
        review,
        review.snapshot,
        score,
        score.snapshot,
        score.generate,
        score.collect_report,
        builder,
        built,
    )
    loaded_files = {
        Path(module.__file__).resolve()
        for module in loaded
        if getattr(module, "__file__", None)
    }
    for stem in _BARE_STEMS:
        bare = sys.modules.get(stem)
        found = getattr(bare, "__file__", None)
        assert all(bare is not module for module in loaded)
        assert found is None or Path(found).resolve() not in loaded_files


def test_two_snapshot_files_stay_distinct(tmp_path: Path) -> None:
    """Two files named snapshot.py stay different modules and miss the bare name."""
    first = tmp_path / "a" / "snapshot.py"
    second = tmp_path / "b" / "snapshot.py"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("MARKER = 'first'\n")
    second.write_text("MARKER = 'second'\n")
    loaded_first = load(first)
    loaded_second = load(second)
    try:
        assert loaded_first is not loaded_second
        assert loaded_first.MARKER == "first"
        assert loaded_second.MARKER == "second"
        assert sys.modules.get("snapshot") is not loaded_first
        assert sys.modules.get("snapshot") is not loaded_second
    finally:
        sys.modules.pop(loaded_first.__name__, None)
        sys.modules.pop(loaded_second.__name__, None)
