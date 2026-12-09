"""Workspace HTTP errors preserve their contract without coupling route modules."""

import ast
import sys
from functools import cache
from pathlib import Path

import httpx
import pytest

from ge_api.services.prompt_workspaces import (
    WorkspaceInvalid,
    WorkspaceNotFound,
    WorkspaceRefused,
)
from ge_api.services.task_tree import (
    TaskTreeError,
    TaskTreeNotFound,
    TaskTreeUnavailable,
)
from ge_api.workspace_errors import workspace_error
from scripts.repo_scans import scanned_files
from scripts.surface_map import (
    UNRESOLVED_DYNAMIC_IMPORT,
)
from scripts.surface_map import (
    imported as source_imports,
)

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "services/api/src/ge_api"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/src/ge_api/**/*.py",)


@cache
def _module_sources() -> dict[str, Path]:
    """Index API source files by importable module name."""
    sources: dict[str, Path] = {}
    for source in scanned_files(REPO, SCANS, untracked=True):
        relative = source.relative_to(SOURCE).with_suffix("")
        parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
        module = "ge_api" if not parts else f"ge_api.{'.'.join(parts)}"
        if relative.name != "__init__" or module not in sources:
            sources[module] = source
    return sources


@cache
def _api_imports(module: str) -> set[str]:
    """Return source-backed imports and unresolved loaders in an API module."""
    sources = _module_sources()
    source = sources.get(module)
    if source is None:
        return set()
    source_text = source.read_text(encoding="utf-8")
    if not any(
        token in source_text
        for token in ("ge_api", "from .", "importlib", "__import__", "find_spec")
    ):
        return set()
    package = module if source.name == "__init__.py" else module.rpartition(".")[0]
    # Reuse the shared syntax extractor and retain only imports backed by API sources.
    imports = source_imports(ast.parse(source_text), package)
    return {
        imported
        for imported in imports
        if imported == UNRESOLVED_DYNAMIC_IMPORT
        or (
            (imported == "ge_api" or imported.startswith("ge_api."))
            and imported in sources
        )
    }


def _workspace_router_importers() -> dict[str, set[str]]:
    """Find API source modules importing either workspace router."""
    targets = {
        "ge_api.routers.task_qa",
        "ge_api.routers.prompt_workspaces",
    }
    importers = {target: set() for target in targets}
    # Any transitive path must end in a direct edge to a workspace router.
    for module, source in _module_sources().items():
        if module == "ge_api.main":
            continue
        source_text = source.read_text(encoding="utf-8")
        if not any(target.rsplit(".", 1)[-1] in source_text for target in targets) and (
            "ge_api.routers" not in source_text
        ):
            continue
        imports = _api_imports(module)
        for target in targets:
            name = target.rsplit(".", 1)[-1]
            if (
                target in imports
                or ("ge_api.routers" in imports and f".{name}" in source_text)
                or (
                    UNRESOLVED_DYNAMIC_IMPORT in imports
                    and (
                        "ge_api.routers" in source_text
                        or module.startswith("ge_api.routers.")
                    )
                )
            ):
                importers[target].add(module)
    return importers


def test_workspace_routers_have_no_api_helper_importers() -> None:
    """Only app assembly imports the independent workspace routers."""
    assert _workspace_router_importers() == {
        "ge_api.routers.task_qa": set(),
        "ge_api.routers.prompt_workspaces": set(),
    }


def test_workspace_router_import_scan_finds_transitive_helper_edges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A helper import is found even when a router package loads it transitively."""
    routers = tmp_path / "routers"
    services = tmp_path / "services"
    routers.mkdir()
    services.mkdir()
    package = routers / "__init__.py"
    package.write_text("from ge_api.routers import jobs\n", encoding="utf-8")
    jobs = routers / "jobs.py"
    jobs.write_text("from ge_api.services import helper\n", encoding="utf-8")
    helper = services / "helper.py"
    helper.write_text(
        "from ge_api.routers import prompt_workspaces\n", encoding="utf-8"
    )
    prompt_workspaces = routers / "prompt_workspaces.py"
    prompt_workspaces.write_text("ROUTE = True\n", encoding="utf-8")
    sources = {
        "ge_api.routers": package,
        "ge_api.routers.jobs": jobs,
        "ge_api.routers.prompt_workspaces": prompt_workspaces,
        "ge_api.services.helper": helper,
    }
    monkeypatch.setattr(sys.modules[__name__], "_module_sources", lambda: sources)
    _api_imports.cache_clear()
    try:
        assert _workspace_router_importers()["ge_api.routers.prompt_workspaces"] == {
            "ge_api.services.helper"
        }
    finally:
        _api_imports.cache_clear()


def test_workspace_import_scan_resolves_aliased_dynamic_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared import resolver follows a literal dynamic-import alias."""
    jobs = tmp_path / "jobs.py"
    jobs.write_text(
        "from importlib import import_module as load\n"
        "load('ge_api.routers.prompt_workspaces')\n",
        encoding="utf-8",
    )
    sibling = tmp_path / "prompt_workspaces.py"
    sibling.write_text("ROUTE = True\n", encoding="utf-8")
    sources = {
        "ge_api.routers.jobs": jobs,
        "ge_api.routers.prompt_workspaces": sibling,
    }
    monkeypatch.setattr(sys.modules[__name__], "_module_sources", lambda: sources)
    _api_imports.cache_clear()
    try:
        assert "ge_api.routers.prompt_workspaces" in _api_imports("ge_api.routers.jobs")
    finally:
        _api_imports.cache_clear()


def test_workspace_import_scan_sees_a_concatenated_relative_router_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative name built from pieces can still load the sibling router."""
    jobs = tmp_path / "jobs.py"
    jobs.write_text(
        "import importlib\n"
        "importlib.import_module('.' + 'prompt_workspaces', package=__package__)\n",
        encoding="utf-8",
    )
    sibling = tmp_path / "prompt_workspaces.py"
    sibling.write_text("ROUTE = True\n", encoding="utf-8")
    sources = {
        "ge_api.routers.jobs": jobs,
        "ge_api.routers.prompt_workspaces": sibling,
    }
    monkeypatch.setattr(sys.modules[__name__], "_module_sources", lambda: sources)
    _api_imports.cache_clear()
    try:
        assert (
            "ge_api.routers.jobs"
            in _workspace_router_importers()["ge_api.routers.prompt_workspaces"]
        )
    finally:
        _api_imports.cache_clear()


def test_workspace_import_scan_finds_a_relative_computed_sibling_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative computed loader in a router module can reach its sibling."""
    jobs = tmp_path / "jobs.py"
    jobs.write_text(
        "import importlib\n"
        "importlib.import_module('.prompt_workspaces', package=__package__)\n",
        encoding="utf-8",
    )
    sibling = tmp_path / "prompt_workspaces.py"
    sibling.write_text("ROUTE = True\n", encoding="utf-8")
    sources = {
        "ge_api.routers.jobs": jobs,
        "ge_api.routers.prompt_workspaces": sibling,
    }
    monkeypatch.setattr(sys.modules[__name__], "_module_sources", lambda: sources)
    _api_imports.cache_clear()
    try:
        assert (
            "ge_api.routers.jobs"
            in _workspace_router_importers()["ge_api.routers.prompt_workspaces"]
        )
    finally:
        _api_imports.cache_clear()


def test_workspace_import_scan_fails_closed_for_computed_helper_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unresolved loader in a module-level helper can load the sibling router."""
    jobs = tmp_path / "jobs.py"
    jobs.write_text(
        "import importlib\n"
        "\ndef load_sibling():\n"
        "    importlib.import_module(f'ge_api.routers.{target_name()}')\n"
        "\nload_sibling()\n",
        encoding="utf-8",
    )
    sibling = tmp_path / "prompt_workspaces.py"
    sibling.write_text("ROUTE = True\n", encoding="utf-8")
    sources = {
        "ge_api.routers.jobs": jobs,
        "ge_api.routers.prompt_workspaces": sibling,
    }
    monkeypatch.setattr(sys.modules[__name__], "_module_sources", lambda: sources)
    _api_imports.cache_clear()
    try:
        assert _workspace_router_importers()["ge_api.routers.prompt_workspaces"] == {
            "ge_api.routers.jobs"
        }
    finally:
        _api_imports.cache_clear()


@pytest.mark.parametrize(
    ("error", "expected_status", "detail"),
    [
        (WorkspaceNotFound("unavailable"), 404, "unavailable"),
        (WorkspaceRefused("stale revision"), 409, "stale revision"),
        (WorkspaceInvalid("invalid path"), 422, "invalid path"),
        (TaskTreeNotFound("no visible task"), 404, "no visible task"),
        (TaskTreeUnavailable("unreadable manifest"), 409, "unreadable manifest"),
        (TaskTreeError("unreadable tree"), 409, "unreadable tree"),
        (httpx.ConnectError("private transport details"), 502, "GitHub did not answer"),
        (
            httpx.HTTPStatusError(
                "private response details",
                request=httpx.Request("GET", "https://example.invalid"),
                response=httpx.Response(403),
            ),
            502,
            "GitHub answered 403",
        ),
    ],
)
def test_workspace_errors_preserve_status_and_hide_transport_details(
    error: Exception, expected_status: int, detail: str
) -> None:
    """Domain refusals stay actionable; transport details stay private."""
    response = workspace_error(error)
    assert response.status_code == expected_status
    assert response.detail == detail
