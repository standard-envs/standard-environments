"""Harbor's LangGraph agent gets beside the triage graph every ge_core file it reads."""

from __future__ import annotations

import ast
from importlib.resources import files
from pathlib import Path

from at_support import GRAPH

from ge_core.harbor.langgraph_project import GE_CORE_FILES


def ge_core_reads(sources: list[Path]) -> set[str]:
    """The ge_core files these Python sources import (`from ge_core.x`, `from ge_core import x`) or open by name."""
    found: set[str] = set()
    for source in sources:
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "ge_core":
                parts = (node.module or "").split(".")[1:]
                found.update([f"{parts[0]}.py"] if parts else [f"{alias.name}.py" for alias in node.names])
            elif isinstance(node, ast.Import):
                found.update(f"{a.name.split('.')[1]}.py" for a in node.names if a.name.startswith("ge_core."))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "joinpath"
                and isinstance(node.func.value, ast.Call)
                and [ast.literal_eval(arg) for arg in node.func.value.args[:1]] == ["ge_core"]
            ):
                found.update(ast.literal_eval(arg) for arg in node.args)
    return found


def test_the_graph_reads_only_ge_core_files_the_staging_copies() -> None:
    """A new `ge_core` import in the graph, or in a staged ge_core module, fails here until it joins `GE_CORE_FILES`."""
    graph = ge_core_reads(sorted(GRAPH.rglob("*.py")))
    # `__init__.py` names `config` only under TYPE_CHECKING, which never executes.
    modules = [name for name in GE_CORE_FILES if name.endswith(".py") and name != "__init__.py"]
    staged = [Path(str(files("ge_core").joinpath(name))) for name in modules]
    assert {"linear_shapes.py", "sensitive-key-policy.json"} <= graph
    assert (graph | ge_core_reads(staged)) - set(GE_CORE_FILES) == set()
