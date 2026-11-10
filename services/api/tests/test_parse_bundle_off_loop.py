"""No async code parses Compose on the event loop (review, PR 1700)."""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SOURCES = (
    REPO / "packages" / "ge-core" / "src",
    REPO / "services" / "api" / "src",
    REPO / "services" / "worker" / "src",
    REPO / "cli" / "src",
)
# A one-shot CLI entry has nothing else on its loop to stall.
ON_LOOP_ALLOWED = {"ge_api/cli.py _main"}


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


def test_no_async_function_parses_compose_on_the_loop():
    """256 steps of 64 KiB Compose took 16-21 s to check, and the step count has no
    cap, so async code reaches a Compose parser only through a worker thread."""
    functions = [
        (path.relative_to(source).as_posix(), node)
        for source in SOURCES
        for path in sorted(source.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    parsing = {"parse_bundle", "parse_bounded_compose"}
    while True:
        reaching = {
            fn.name
            for _, fn in functions
            if isinstance(fn, ast.FunctionDef) and _calls(fn) & parsing
        }
        if reaching <= parsing:
            break
        parsing |= reaching
    inline = [
        f"{where}:{fn.lineno} {fn.name} -> {sorted(_calls(fn) & parsing)}"
        for where, fn in functions
        if isinstance(fn, ast.AsyncFunctionDef)
        and _calls(fn) & parsing
        and f"{where} {fn.name}" not in ON_LOOP_ALLOWED
    ]
    assert inline == []
