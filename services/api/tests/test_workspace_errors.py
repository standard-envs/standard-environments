"""Workspace HTTP errors preserve their contract without coupling route modules."""

import ast
import sys
from functools import cache
from pathlib import Path

import httpx
import pytest

import ge_api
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

SOURCE = Path(ge_api.__file__).parent
UNKNOWN_ROUTER_IMPORT = "<unresolved ge_api router import>"


@cache
def _module_sources() -> dict[str, Path]:
    """Index API source files by importable module name."""
    sources: dict[str, Path] = {}
    for source in SOURCE.rglob("*.py"):
        relative = source.relative_to(SOURCE).with_suffix("")
        parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
        module = "ge_api" if not parts else f"ge_api.{'.'.join(parts)}"
        if relative.name != "__init__" or module not in sources:
            sources[module] = source
    return sources


@cache
def _module_source(module: str) -> Path | None:
    """Find an API module's source file in this package."""
    return _module_sources().get(module)


@cache
def _api_imports(module: str) -> set[str]:
    """Return API imports, including unresolved dynamic router imports."""
    source = _module_source(module)
    if source is None:
        return set()
    source_text = source.read_text(encoding="utf-8")
    router_module = module == "ge_api.routers" or module.startswith("ge_api.routers.")
    if (
        "ge_api" not in source_text
        and "from ." not in source_text
        and not (
            router_module
            and ("import_module" in source_text or "__import__" in source_text)
        )
    ):
        return set()
    package = module if source.name == "__init__.py" else module.rpartition(".")[0]
    package_parts = package.split(".")
    imports: set[str] = set()
    pending: list[ast.AST] = list(ast.parse(source_text).body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Lambda):
            pending.extend(ast.iter_child_nodes(node.args))
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(node.decorator_list)
            pending.extend(ast.iter_child_nodes(node.args))
            pending.extend(getattr(node, "type_params", ()))
            if node.returns is not None:
                pending.append(node.returns)
            continue
        if isinstance(node, ast.ClassDef):
            pending.extend(node.decorator_list)
            pending.extend(node.bases)
            pending.extend(node.keywords)
            pending.extend(node.body)
            continue
        if isinstance(node, ast.Import):
            imports.update(
                alias.name for alias in node.names if alias.name.startswith("ge_api.")
            )
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package_parts[: len(package_parts) - node.level + 1]
                suffix = node.module.split(".") if node.module else []
                base = ".".join([*parts, *suffix])
            else:
                base = node.module or ""
            if base == "ge_api" or base.startswith("ge_api."):
                imports.add(base)
                imports.update(
                    candidate
                    for alias in node.names
                    if (candidate := f"{base}.{alias.name}").startswith("ge_api.")
                    and _module_source(candidate) is not None
                )
        elif (
            isinstance(node, ast.Call)
            and (
                getattr(node.func, "attr", None) in {"import_module", "__import__"}
                or getattr(node.func, "id", None) in {"import_module", "__import__"}
            )
            and node.args
        ):
            target = node.args[0]
            if (
                isinstance(target, ast.Constant)
                and isinstance(target.value, str)
                and target.value.startswith("ge_api.")
            ):
                imports.add(target.value)
            elif (
                any(
                    isinstance(part, ast.Constant)
                    and isinstance(part.value, str)
                    and "ge_api.routers" in part.value
                    for part in ast.walk(target)
                )
                or module == "ge_api.routers"
                or module.startswith("ge_api.routers.")
            ):
                imports.add(UNKNOWN_ROUTER_IMPORT)
        pending.extend(ast.iter_child_nodes(node))
    return imports


def _imports_module(start: str, target: str) -> bool:
    """Check whether this API module can import a target through its dependencies."""
    parts = start.split(".")
    pending = [".".join(parts[:index]) for index in range(1, len(parts) + 1)]
    discovered = set(pending)
    while pending:
        module = pending.pop()
        if module in (target, UNKNOWN_ROUTER_IMPORT):
            return True
        for imported in _api_imports(module):
            if imported not in discovered:
                discovered.add(imported)
                pending.append(imported)
    return False


@pytest.mark.parametrize("router", ["task_qa", "prompt_workspaces"])
def test_workspace_routers_import_without_each_other(router: str) -> None:
    """Neither route imports the other, directly or through API helpers."""
    sibling = "prompt_workspaces" if router == "task_qa" else "task_qa"
    sibling_name = f"ge_api.routers.{sibling}"
    assert not _imports_module(f"ge_api.routers.{router}", sibling_name)


def test_workspace_router_import_scan_follows_parent_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A package initializer can import a sibling router before this module loads."""
    import_graph = {
        "ge_api": {"ge_api.routers"},
        "ge_api.routers": {"ge_api.routers.jobs"},
        "ge_api.routers.task_qa": set(),
        "ge_api.routers.jobs": {"ge_api.routers.prompt_workspaces"},
    }

    def imports(module: str) -> set[str]:
        """Return the test graph's imports for one module."""
        return import_graph.get(module, set())

    monkeypatch.setattr(sys.modules[__name__], "_api_imports", imports)
    assert _imports_module("ge_api.routers.task_qa", "ge_api.routers.prompt_workspaces")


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
