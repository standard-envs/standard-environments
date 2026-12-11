"""Harbor's LangGraph agent gets beside the triage graph every ge_cli_core file it reads."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from importlib.resources import files
from pathlib import Path

from at_support import GRAPH

from ge_core.harbor.langgraph_project import GE_CLI_CORE_FILES


def import_time_nodes(tree: ast.Module) -> list[ast.AST]:
    """The nodes that importing the module runs: never a function body or an
    `if TYPE_CHECKING` block."""
    nodes: list[ast.AST] = []
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes.append(node)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            pending.extend(node.orelse)
        else:
            pending.extend(ast.iter_child_nodes(node))
    return nodes


def package_reads(package: str, sources: list[Path], *, import_time: bool = False) -> set[str]:
    """The files of *package* these sources import (`from package.x`, `from package import x`)
    or open by name; `import_time` counts only what importing each one runs."""
    found: set[str] = set()
    for source in sources:
        tree = ast.parse(source.read_text())
        nodes: Iterable[ast.AST] = import_time_nodes(tree) if import_time else ast.walk(tree)
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == package:
                parts = (node.module or "").split(".")[1:]
                found.update([f"{parts[0]}.py"] if parts else [f"{alias.name}.py" for alias in node.names])
            elif isinstance(node, ast.Import):
                found.update(f"{a.name.split('.')[1]}.py" for a in node.names if a.name.startswith(f"{package}."))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "joinpath"
                and isinstance(node.func.value, ast.Call)
                and [ast.literal_eval(arg) for arg in node.func.value.args[:1]] == [package]
            ):
                found.update(ast.literal_eval(arg) for arg in node.args)
    return found


def test_the_graph_reads_only_ge_cli_core_files_the_staging_copies() -> None:
    """A new `ge_cli_core` import in the graph, or in a staged module, fails here until it joins
    `GE_CLI_CORE_FILES`; any `ge_core` read fails, since the staging copies none."""
    sources = sorted(GRAPH.rglob("*.py"))
    graph = package_reads("ge_cli_core", sources)
    # Importing the package runs only its initializer's top level, so only those reads count.
    modules = [name for name in GE_CLI_CORE_FILES if name.endswith(".py") and name != "__init__.py"]
    staged = [Path(str(files("ge_cli_core").joinpath(name))) for name in modules]
    init = [Path(str(files("ge_cli_core").joinpath("__init__.py")))]
    assert {"linear_shapes.py", "sensitive-key-policy.json"} <= graph
    reads = graph | package_reads("ge_cli_core", staged) | package_reads("ge_cli_core", init, import_time=True)
    assert reads - set(GE_CLI_CORE_FILES) == set()
    assert package_reads("ge_core", [*sources, *staged, *init]) == set()


def test_import_time_reads_skip_type_checking_blocks_and_function_bodies(tmp_path: Path) -> None:
    """Only the top-level import counts for an initializer; the other scan also sees the guarded and the lazy ones."""
    source = tmp_path / "init.py"
    source.write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from ge_core.guarded import x\n"
        "from ge_core import eager\n"
        "def lazy():\n    from ge_core import deferred\n"
    )
    assert package_reads("ge_core", [source], import_time=True) == {"eager.py"}
    assert package_reads("ge_core", [source]) == {"guarded.py", "eager.py", "deferred.py"}
