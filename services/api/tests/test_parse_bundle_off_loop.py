"""No async code runs `parse_bundle` on the event loop (review, PR 1700)."""

from __future__ import annotations

import ast
from pathlib import Path

GE_API = Path(__file__).resolve().parents[1] / "src" / "ge_api"


def _called_name(call: ast.Call) -> str | None:
    """The bare or attribute name a call goes to."""
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)


def _calls(function: ast.AST) -> set[str]:
    """Every name *function* calls directly; one passed to `to_thread` is no call."""
    return {
        name
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and (name := _called_name(node))
    }


def test_no_async_function_parses_a_bundle_on_the_loop():
    """256 steps of 64 KiB Compose took 16-21 s to check, so async code reaches
    `parse_bundle` only through a worker thread, directly or via a module helper."""
    inline = []
    for path in sorted(GE_API.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        parsing = {"parse_bundle"}
        while True:
            reaching = {
                fn.name
                for fn in functions
                if isinstance(fn, ast.FunctionDef) and _calls(fn) & parsing
            }
            if reaching <= parsing:
                break
            parsing |= reaching
        inline += [
            f"{path.relative_to(GE_API)}:{fn.lineno} {fn.name}"
            f" -> {sorted(_calls(fn) & parsing)}"
            for fn in functions
            if isinstance(fn, ast.AsyncFunctionDef) and _calls(fn) & parsing
        ]
    assert inline == []
