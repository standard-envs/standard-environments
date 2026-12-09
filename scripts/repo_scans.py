"""What a repository-scanning guard reads, stated once as its `SCANS` literal.

A guard lists files only through `scanned_files(REPO, SCANS, untracked=...)`, or
`walked_files` for cases built at import, where no process may start; the pre-push
selector reads the same literal and matches a changed path with the same
`scan_matches`, so the two cannot disagree. Stdlib only: the hook runs the selector
on a bare interpreter.

Grammar:

- `SCANS` is one module-level literal: a tuple of patterns, or a dict of named
  tuples a guard scans separately (`SCANS["locks"]`); the selector takes their
  union, matching each tuple on its own.
- A pattern is a repo-relative POSIX path anchored at the root, split on `/`.
- Each segment matches as `fnmatch.fnmatchcase` (`*`, `?`, `[seq]`, `[!seq]`),
  case-sensitive, and never crosses `/`.
- `**` as a whole segment spans zero or more segments at the start or middle, and
  one or more at the end: `docs/**` holds `docs/a` and `docs/a/b`, never `docs`.
- `!pattern` excludes; the last pattern matching a path decides, as in gitignore.
- A group may instead name a repo JSON file and a top-level key holding a list of
  such patterns (`{"json": "okf/coverage-policy.json", "key": "required"}`), so a
  guard reading those globs states them once; the selector also matches the file.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path

#: Path methods and module functions that list a folder.
SCAN_METHODS = frozenset({"rglob", "glob", "iterdir", "walk"})
SCAN_FUNCTIONS = {"os": {"walk", "scandir", "listdir"}, "glob": {"glob", "iglob"}}
#: The keys of a group that names its patterns in a JSON file.
JSON_SOURCE = frozenset({"json", "key"})


def _segments_match(pattern: Sequence[str], parts: Sequence[str]) -> bool:
    """Whether path *parts* match the *pattern* segments."""
    if not pattern:
        return not parts
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        if not rest:
            return bool(parts)
        return any(_segments_match(rest, parts[at:]) for at in range(len(parts) + 1))
    return (
        bool(parts) and fnmatchcase(parts[0], head) and _segments_match(rest, parts[1:])
    )


def scan_matches(scans: Sequence[str], path: str) -> bool:
    """Whether repo-relative *path* is in *scans*; the last matching pattern decides."""
    parts = path.split("/")
    for pattern in reversed(scans):
        excluded = pattern.startswith("!")
        if _segments_match(pattern.removeprefix("!").split("/"), parts):
            return not excluded
    return False


def patterns(repo: Path, group: Sequence[str] | Mapping[str, str]) -> Sequence[str]:
    """*group*'s patterns: itself, or the list a JSON source names. Raises when the file
    or key is missing or the value is not a list of strings, never answering none."""
    if not isinstance(group, Mapping):
        return group
    value = json.loads((repo / group["json"]).read_text())[group["key"]]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{group['json']} {group['key']!r} is not a list of patterns")
    return value


def _git(repo: Path, *args: str) -> bytes:
    """Run git at *repo*, past any repository a hook exports, and return its output;
    a failure raises."""
    # Imported here: the selector loads this module on a bare interpreter.
    from ge_core.runner_contract import _REPOSITORY_ENV

    env = {
        name: value for name, value in os.environ.items() if name not in _REPOSITORY_ENV
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, env=env
    ).stdout


def scanned_files(
    repo: Path, scans: Sequence[str] | Mapping[str, str], *, untracked: bool
) -> list[Path]:
    """The entries Git lists at checkout root *repo* that are on disk (a link too) and
    *scans* select, sorted; *untracked* adds unignored ones. Raises when Git cannot."""
    selected = patterns(repo, scans)
    top = Path(os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").strip()))
    if top.resolve() != repo.resolve():
        raise RuntimeError(f"{repo} is not a Git checkout's root (that is {top})")
    others = ("--others", "--exclude-standard") if untracked else ()
    listed = _git(repo, "ls-files", "-z", "--cached", *others).split(b"\0")
    return sorted(
        {
            repo / name
            for name in map(os.fsdecode, listed)
            if name and scan_matches(selected, name) and os.path.lexists(repo / name)
        }
    )


def walked_files(repo: Path, scans: Sequence[str]) -> list[Path]:
    """`scanned_files`' answer with no process, for a case list pytest builds at import:
    the files under each positive pattern's literal folder that *scans* select."""
    found: set[Path] = set()
    for pattern in scans:
        if pattern.startswith("!"):
            continue
        folder: list[str] = []
        for segment in pattern.split("/")[:-1]:
            if any(char in segment for char in "*?["):
                break
            folder.append(segment)
        if not folder:
            raise ValueError(f"{pattern!r} names no literal folder to walk")
        for path in repo.joinpath(*folder).rglob("*"):
            if (path.is_symlink() or path.is_file()) and scan_matches(
                scans, path.relative_to(repo).as_posix()
            ):
                found.add(path)
    return sorted(found)


def _is_group(value: object) -> bool:
    """Whether *value* is a group of the grammar: a string tuple or a JSON source."""
    if isinstance(value, dict):
        strings = all(isinstance(item, str) for item in value.values())
        return value.keys() == JSON_SOURCE and strings
    return isinstance(value, tuple) and all(isinstance(item, str) for item in value)


def declared_scans(
    module: ast.Module,
) -> tuple[tuple[str, ...] | dict[str, str], ...] | None:
    """Each group *module*'s last top-level `SCANS` assigns, or None when it assigns
    none or a literal outside the grammar: string tuples and JSON sources."""
    value: ast.expr | None = None
    for node in module.body:
        assigned: ast.expr | None
        if isinstance(node, ast.Assign):
            targets, assigned = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, assigned = [node.target], node.value
        else:
            continue
        if any(isinstance(item, ast.Name) and item.id == "SCANS" for item in targets):
            value = assigned
    if value is None:
        return None
    try:
        scans = ast.literal_eval(value)
    except (ValueError, TypeError, SyntaxError, RecursionError):
        return None
    named = isinstance(scans, dict) and scans.keys() != JSON_SOURCE
    groups = tuple(scans.values()) if named else (scans,)
    return groups if all(_is_group(group) for group in groups) else None


def _assigned(module: ast.Module) -> dict[str, list[ast.expr]]:
    """Every value each name is bound to in *module*: by assignment or loop, or as a
    parameter of a function the module calls or defaults; imports are not followed."""
    functions = {
        node.name: node.args
        for node in ast.walk(module)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    bound: list[tuple[ast.expr | str, ast.expr]] = []
    for node in ast.walk(module):
        if isinstance(node, ast.Assign):
            bound += [(target, node.value) for target in node.targets]
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value:
            bound.append((node.target, node.value))
        elif isinstance(node, ast.For | ast.comprehension):
            bound.append((node.target, node.iter))
        elif isinstance(node, ast.arguments):
            names = [arg.arg for arg in [*node.posonlyargs, *node.args]]
            bound += zip(
                names[len(names) - len(node.defaults) :], node.defaults, strict=True
            )
            kwonly = zip(node.kwonlyargs, node.kw_defaults, strict=True)
            bound += [(arg.arg, value) for arg, value in kwonly if value]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            arguments = functions.get(node.func.id)
            if arguments is None:
                continue
            names = [arg.arg for arg in [*arguments.posonlyargs, *arguments.args]]
            bound += zip(names, node.args, strict=False)
            bound += [(word.arg, word.value) for word in node.keywords if word.arg]
    values: dict[str, list[ast.expr]] = {}
    for target, value in bound:
        if isinstance(target, str):
            values.setdefault(target, []).append(value)
            continue
        for name in ast.walk(target):
            if isinstance(name, ast.Name):
                values.setdefault(name.id, []).append(value)
    return values


def _climbed(node: ast.expr) -> int | None:
    """How many folders *node* climbs from the module's `__file__` by `.parent`,
    `.parents[n]` or `dirname`, or None when it is not `__file__`'s path."""
    if isinstance(node, ast.Name):
        return 0 if node.id == "__file__" else None
    depth, step = None, 1
    if isinstance(node, ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if isinstance(func, ast.Attribute) and name in {"resolve", "absolute"}:
            depth, step = _climbed(func.value), 0
        elif name in {"Path", "abspath", "realpath", "dirname"} and node.args:
            depth, step = _climbed(node.args[0]), int(name == "dirname")
    elif isinstance(node, ast.Attribute) and node.attr == "parent":
        depth = _climbed(node.value)
    elif (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
    ):
        depth, step = _climbed(node.value.value), node.slice.value + 1
    return None if depth is None else depth + step


def _rooted(node: ast.expr, values: dict[str, list[ast.expr]], seen: set[str]) -> bool:
    """Whether *node* starts from the repository: a folder above the test's own, a
    non-stdlib module's `__file__`, the working folder, or a name bound to one."""
    climbed = _climbed(node)
    if climbed is not None:
        # The test's own folder holds its fixtures, which the selector reaches by name.
        return climbed > 1
    if isinstance(node, ast.Name):
        if node.id in seen:
            return False
        seen.add(node.id)
        return any(_rooted(value, values, seen) for value in values.get(node.id, ()))
    if isinstance(node, ast.Constant):
        return node.value in {".", "./"}
    if isinstance(node, ast.BinOp):
        return _rooted(node.left, values, seen)
    if isinstance(node, ast.Attribute) and node.attr == "__file__":
        owner = node.value
        return not (isinstance(owner, ast.Name) and owner.id in sys.stdlib_module_names)
    if isinstance(node, ast.Attribute):
        return _rooted(node.value, values, seen)
    if isinstance(node, ast.Subscript | ast.Starred):
        return _rooted(node.value, values, seen)
    if isinstance(node, ast.Call):
        func, args = node.func, node.args
        if isinstance(func, ast.Attribute) and (
            func.attr in {"cwd", "getcwd"} or _rooted(func.value, values, seen)
        ):
            return True
        return bool(args) and _rooted(args[0], values, seen)
    return False


def _scan_root(call: ast.Call) -> ast.expr | None:
    """The folder *call* lists, when it is a folder scan or `scanned_files`."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    owner = func.value if isinstance(func, ast.Attribute) else None
    library = owner.id if isinstance(owner, ast.Name) else ""
    if name == "scanned_files" or name in SCAN_FUNCTIONS.get(library, ()):
        return call.args[0] if call.args else None
    return owner if name in SCAN_METHODS else None


def scans_undeclared(module: ast.Module) -> bool:
    """Whether *module* declares no `SCANS` yet lists repository files: a folder scan
    or `scanned_files` rooted at the repository, or a `git ls-files` argument list."""
    roots: list[ast.expr] = []
    for node in ast.walk(module):
        if isinstance(node, ast.List | ast.Tuple) and any(
            isinstance(item, ast.Constant) and item.value == "ls-files"
            for item in node.elts
        ):
            return declared_scans(module) is None
        if isinstance(node, ast.Call) and (root := _scan_root(node)) is not None:
            roots.append(root)
    if not roots or declared_scans(module) is not None:
        return False
    values = _assigned(module)
    return any(_rooted(root, values, set()) for root in roots)
