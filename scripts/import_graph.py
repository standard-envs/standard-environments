"""First-party imports in a tracked tree: the module each file is, the names each file
imports, and the files whose imports reach a given one, for choosing tests by them."""

from __future__ import annotations

import ast
import functools
import importlib.util
import os
import subprocess
from pathlib import Path


def python_test_root(path: str) -> str:
    """The `tests` folder a test file or test helper belongs to."""
    prefix, _separator, _remainder = path.partition("/tests/")
    return f"{prefix}/tests"


def dotted_names(path: str) -> list[str]:
    """The names *path* is imported by: its dotted name under `src/`, and a `scripts/`
    file also by its bare name; none for a file that is neither."""
    parts = Path(path).with_suffix("").parts
    script = len(parts) >= 2 and parts[-2] == "scripts"
    if "src" in parts[:-1]:
        dotted = parts[parts.index("src") + 1 :]
    elif script:
        dotted = parts[-2:]
    else:
        return []
    dotted = dotted[:-1] if dotted[-1] == "__init__" else dotted
    return [*([parts[-1]] if script else []), *([".".join(dotted)] if dotted else [])]


def _tracked_python(tree: str) -> list[str]:
    """Every tracked `.py` file in *tree*, raising when git cannot list them."""
    listed = subprocess.run(
        ["git", "-C", tree, "ls-files", "-z", "--", "*.py"],
        check=True,
        capture_output=True,
    ).stdout
    return [os.fsdecode(name) for name in listed.split(b"\0") if name]


@functools.cache
def module_files(tree: str) -> dict[str, tuple[str, ...]]:
    """Tracked first-party modules by dotted name, each `scripts/` file also by its bare
    name; a name two files share (a script and its eval snapshot) maps to both."""
    try:
        listed = _tracked_python(tree)
    except subprocess.CalledProcessError:
        return {}
    modules: dict[str, list[str]] = {}
    for path in listed:
        for name in dotted_names(path):
            modules.setdefault(name, []).append(path)
    return {name: tuple(paths) for name, paths in modules.items()}


@functools.cache
def package_map(tree: str) -> dict[str, str]:
    """Each tracked module file with its dotted name, a top-level package's own name
    included, for resolving relative imports."""
    return {
        path: dotted_names(path)[-1]
        for paths in module_files(tree).values()
        for path in paths
    }


def imported(source: str, package: str) -> set[str]:
    """Dotted names *source* imports anywhere, a `from` naming its submodules and a
    literal `import_module` its module, relative ones resolved against *package*."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")[: len(package.split(".")) - node.level + 1]
            parts = [*(base if node.level else []), *(node.module or "").split(".")]
            stem = ".".join(part for part in parts if part)
            names.add(stem)
            names.update(f"{stem}.{alias.name}".lstrip(".") for alias in node.names)
        elif isinstance(node, ast.Call) and _loads_by_name(node.func):
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                names.add(_absolute(first.value, node))
    return names


def _absolute(name: str, call: ast.Call) -> str:
    """*name* as a loader finds it: a relative one resolved against the literal
    package argument, left as written when there is none."""
    anchor = call.args[1] if len(call.args) > 1 else None
    anchor = anchor or next(
        (k.value for k in call.keywords if k.arg == "package"), None
    )
    if name.startswith(".") and isinstance(anchor, ast.Constant):
        if not isinstance(anchor.value, str):
            return name
        try:
            return importlib.util.resolve_name(name, anchor.value)
        except (ImportError, TypeError, ValueError):
            return name
    return name


#: Calls that load or find a module by its dotted name, as tests of plugins do.
NAME_LOADERS = frozenset({"import_module", "__import__", "find_spec"})


def _loads_by_name(func: ast.expr) -> bool:
    """Whether *func* is `importlib.import_module`, `__import__` or `find_spec`."""
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name in NAME_LOADERS


def read(tree: str, path: str) -> str:
    """A tracked file's text, or nothing when it is still indexed after a delete."""
    try:
        return Path(tree, path).read_text(errors="ignore")
    except OSError:
        return ""


def package_of(package: dict[str, str], path: str) -> str:
    """The package *path*'s relative imports resolve against."""
    dotted = package.get(path, "")
    return dotted if path.endswith("__init__.py") else dotted.rpartition(".")[0]


@functools.cache
def import_names(tree: str, roots: tuple[str, ...]) -> dict[str, frozenset[str]]:
    """Each tracked Python file under *roots* with the dotted names it imports; a
    file not in the pushed tree is not there."""
    try:
        listed = _tracked_python(tree)
    except subprocess.CalledProcessError:
        return {}
    package = package_map(tree)
    return {
        path: frozenset(imported(read(tree, path), package_of(package, path)))
        for path in listed
        if path.startswith(roots)
    }


@functools.cache
def importers(tree: str, roots: tuple[str, ...]) -> dict[str, frozenset[str]]:
    """Each tracked Python file with the files importing it: importing `a.b.c` runs
    `a` and `a.b` too, and a test helper is imported by its bare name."""
    imports = import_names(tree, roots)
    modules = module_files(tree)
    helpers = {
        (python_test_root(path), Path(path).stem): path
        for path in imports
        if "/tests/" in path
    }
    reverse: dict[str, set[str]] = {}
    for path, names in imports.items():
        for name in names:
            parts = name.split(".")
            targets = {
                target
                for end in range(1, len(parts) + 1)
                for target in modules.get(".".join(parts[:end]), ())
            }
            if helper := helpers.get((python_test_root(path), parts[0])):
                targets.add(helper)
            for target in targets - {path}:
                reverse.setdefault(target, set()).add(path)
    return {path: frozenset(found) for path, found in reverse.items()}


def importers_of_deleted(tree: str, path: str, roots: tuple[str, ...]) -> set[str]:
    """The files still importing a module *path* deleted, by the name it had."""
    gone = dotted_names(path)
    return {
        file
        for file, names in import_names(tree, roots).items()
        for name in names
        if any(name == old or name.startswith(f"{old}.") for old in gone)
    }


def reaching(tree: str, path: str, roots: tuple[str, ...]) -> set[str]:
    """*path* and every file under *roots* whose imports reach it through any chain of
    first-party files; a deleted module is reached through what still imports it."""
    reverse = importers(tree, roots)
    reached = {path}
    pending = [path]
    if not Path(path).exists():
        pending = sorted(importers_of_deleted(tree, path, roots))
        reached |= set(pending)
    while pending:
        for importer in reverse.get(pending.pop(), ()):
            if importer not in reached:
                reached.add(importer)
                pending.append(importer)
    return reached
