"""No async code parses Compose (review, PR 1700) or validates a Harbor task config
(review, PR 1712) on the event loop."""

from __future__ import annotations

import ast
from collections import Counter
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


def _functions() -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Every function in the sources, with the path it is defined in."""
    return [
        (path.relative_to(source).as_posix(), node)
        for source in SOURCES
        for path in sorted(source.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _validates_task_config(function: ast.AST) -> bool:
    """Whether *function* itself calls a Harbor `TaskConfig.model_validate*`."""
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("model_validate")
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "TaskConfig"
        for node in ast.walk(function)
    )


def test_no_async_function_parses_compose_on_the_loop():
    """256 steps of 64 KiB Compose took 16-21 s to check, and the step count has no
    cap, so async code reaches a Compose parser only through a worker thread."""
    functions = _functions()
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


def test_no_async_function_validates_a_task_config_on_the_loop():
    """Harbor validates every declared step, 0.1-0.2 s for 10,000 (review, PR 1712),
    so async code reaches a `TaskConfig` validation only through a worker thread."""
    functions = _functions()
    defined = Counter(fn.name for _, fn in functions)
    validating = {
        fn.name
        for _, fn in functions
        if isinstance(fn, ast.FunctionDef) and _validates_task_config(fn)
    }
    # Reach follows names defined once: a shared `close` or `add` would tie all callers.
    while True:
        reaching = {
            fn.name
            for _, fn in functions
            if isinstance(fn, ast.FunctionDef)
            and defined[fn.name] == 1
            and _calls(fn) & validating
        }
        if reaching <= validating:
            break
        validating |= reaching
    inline = [
        f"{where}:{fn.lineno} {fn.name} -> {sorted(_calls(fn) & validating)}"
        for where, fn in functions
        if isinstance(fn, ast.AsyncFunctionDef)
        and (_calls(fn) & validating or _validates_task_config(fn))
        and f"{where} {fn.name}" not in ON_LOOP_ALLOWED
    ]
    assert inline == []
