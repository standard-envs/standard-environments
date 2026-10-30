"""No test module or conftest starts a process while pytest imports it.

Every xdist worker imports every selected module, so one `docker image inspect` in a
`skipif` ran once per worker on every push, for `docker` tests the gate deselects.
"""

from __future__ import annotations

import ast
from pathlib import Path

from scripts import coverage_map

REPO = Path(__file__).resolve().parents[2]
#: Calls that start a process: `subprocess.<name>` and `os.<name>`.
SPAWNERS = frozenset({"run", "check_output", "check_call", "call", "Popen", "system"})


def _spawns(node: ast.AST) -> bool:
    """Whether *node* holds a `subprocess.*` or `os.system` call."""
    return any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id in {"subprocess", "os"}
        and call.func.attr in SPAWNERS
        for call in ast.walk(node)
    )


def _import_time_calls(module: ast.Module) -> list[ast.Call]:
    """The calls that run when *module* is imported: outside function bodies and
    `if __name__ == "__main__"`, decorators and argument defaults included."""
    calls: list[ast.Call] = []

    def visit(node: ast.AST) -> None:
        """Collect the calls under *node* that are not deferred to a call."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                for part in [*child.decorator_list, *child.args.defaults]:
                    calls.extend(c for c in ast.walk(part) if isinstance(c, ast.Call))
            elif isinstance(child, ast.If) and "__main__" in ast.unparse(child.test):
                continue
            elif not isinstance(child, ast.Lambda):
                if isinstance(child, ast.Call):
                    calls.append(child)
                visit(child)

    visit(module)
    return calls


def _collected_files() -> list[Path]:
    """Every test module and conftest pytest imports for the gate's test roots."""
    files = [REPO / "conftest.py"]
    for root in coverage_map.test_roots(REPO):
        files.extend(
            path
            for path in sorted(root.rglob("*.py"))
            if path.name == "conftest.py" or path.name.startswith("test_")
        )
    return files


def test_no_test_module_starts_a_process_while_it_is_imported() -> None:
    """A module may define a helper that spawns, never call one at import."""
    found = []
    for path in _collected_files():
        module = ast.parse(path.read_bytes())
        spawning = {
            node.name
            for node in module.body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and _spawns(node)
        }
        for call in _import_time_calls(module):
            name = call.func.id if isinstance(call.func, ast.Name) else None
            if name in spawning or _spawns(call):
                found.append(f"{path.relative_to(REPO)}:{call.lineno}")
    assert found == [], "call it inside the test that needs it: " + ", ".join(found)
