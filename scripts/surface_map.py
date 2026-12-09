#!/usr/bin/env python3
"""Map each test to the code it is aimed at, read from the code itself, and pick a
change's tests from that map; the hook refreshes it before every gate."""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.surface_map` it is not.
try:
    import repo_scans
except ModuleNotFoundError:
    from scripts import repo_scans

MAP_NAME = "ge-surface-map.json"
#: A test is aimed at the few files it links to that the fewest other tests link to.
#: 3 selected a median of 10 test files over 44 merges when measured on 2026-11-08;
#: that dated figure is the reason for the value, so it stays beside it.
AIM = 3
#: A source this many tests link to is scaffolding, unless a test is named after it:
#: the 12 such files are test wiring, ports, tables, config, adapters (2026-11-08).
SCAFFOLD = 100
#: A file named with at least this many characters can name a test by substring.
NAME_MINIMUM = 8
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
ROUTE_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "trace", "api_route"}
)
#: Supported imports of functions that load or find a dotted module name.
IMPORT_LOADERS = {
    "builtins": frozenset({"__import__"}),
    "importlib": frozenset({"import_module"}),
    "importlib.util": frozenset({"find_spec"}),
}
NAME_LOADERS = frozenset(name for names in IMPORT_LOADERS.values() for name in names)
UNRESOLVED_DYNAMIC_IMPORT = "<unresolved dynamic import>"
#: Names too common to say which code a test is about.
GENERIC = frozenset(
    {
        "__init__",
        "__post_init__",
        "__call__",
        "__enter__",
        "__exit__",
        "__aenter__",
        "__aexit__",
        "__repr__",
        "__str__",
        "__eq__",
        "__hash__",
        "main",
        "run",
        "get",
        "set",
        "name",
        "id",
        "status",
        "value",
        "data",
        "result",
    }
)
#: Decorators that only say how a method is read; any other may register it.
PLAIN_DECORATORS = frozenset(
    {
        "property",
        "cached_property",
        "staticmethod",
        "classmethod",
        "abstractmethod",
        "override",
        "overload",
        "setter",
        "getter",
        "deleter",
    }
)
EMPTY: dict[str, Any] = {
    "imports": [],
    "words": [],
    "paths": [],
    "handlers": {},
    "scans": None,
    "scans_repo": False,
}
TEST_TREES = frozenset({"cli", "packages", "services"})
IMPORT = "import:"


#: The checkout this script sits in; `mapping` names the tree `pick` maps instead, since
#: the hook runs the root checkout's script on each worktree.
REPO = Path(__file__).resolve().parents[1]
_MAPPED = [REPO]


@contextmanager
def mapping(tree: Path) -> Iterator[None]:
    """Read plugin manifests from *tree* while it is mapped."""
    _MAPPED.append(tree)
    try:
        yield
    finally:
        _MAPPED.pop()


def include_roots() -> tuple[str, ...]:
    """Each folder a plugin manifest's `[skill] include` puts on `sys.path`, in the
    tree being mapped."""
    return _include_roots(_MAPPED[-1].resolve())


@cache
def _include_roots(tree: Path) -> tuple[str, ...]:
    """`include_roots` for *tree*, read once per tree."""
    roots: list[str] = []
    for manifest in sorted((tree / "packages" / "plugins").glob("*/plugin.toml")):
        with suppress(OSError, tomllib.TOMLDecodeError):
            include = (
                tomllib.loads(manifest.read_text()).get("skill", {}).get("include", [])
            )
            folder = manifest.parent.relative_to(tree).as_posix()
            roots += [f"{folder}/{entry.strip('/')}/" for entry in include]
    return tuple(roots)


def dotted_names(path: str) -> list[str]:
    """The names *path* imports under: its dotted module, and a direct script's stem."""
    parts = Path(path).with_suffix("").parts
    script = len(parts) >= 2 and parts[0] == "scripts"
    script_package = (
        len(parts) >= 2
        and parts[-2] == "scripts"
        and ("src" not in parts[:-1] or parts[-3] == "src")
    )
    direct_script = script_package and parts[-1] != "__init__"
    if script:
        dotted = parts
    elif "src" in parts[:-1]:
        dotted = parts[parts.index("src") + 1 :]
    elif script_package:
        dotted = parts[-2:]
    else:
        # A plugin include may sit outside src/: such a path keeps its include names.
        dotted = ()
    dotted = dotted[:-1] if dotted and dotted[-1] == "__init__" else dotted
    included = [
        ".".join(name)
        for root in include_roots()
        if path.startswith(root)
        and (name := Path(path[len(root) :]).with_suffix("").parts)
        and (name := name[:-1] if name[-1] == "__init__" else name)
    ]
    return list(
        dict.fromkeys(
            [
                *([parts[-1]] if direct_script else []),
                *([".".join(dotted)] if dotted else []),
                *included,
            ]
        )
    )


def package_of(path: str) -> str:
    """The package *path*'s relative imports resolve against."""
    names = dotted_names(path)
    dotted = names[-1] if names else ""
    return dotted if path.endswith("__init__.py") else dotted.rpartition(".")[0]


def _absolute(name: str, call: ast.Call) -> str | None:
    """Resolve a relative loader name, or return `None` for a computed package."""
    anchor = call.args[1] if len(call.args) > 1 else None
    anchor = anchor or next(
        (k.value for k in call.keywords if k.arg == "package"), None
    )
    if name.startswith(".") and anchor is not None:
        if not isinstance(anchor, ast.Constant) or not isinstance(anchor.value, str):
            return None
        try:
            return importlib.util.resolve_name(name, anchor.value)
        except (ImportError, TypeError, ValueError):
            return name
    return name


def _name_of(node: ast.expr) -> str:
    """The last name of a `name` or `a.b.name` expression, `""` for anything else."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _loader_names(module: ast.Module) -> set[str]:
    """Return supported dynamic-import names, including explicit import aliases."""
    names = set(NAME_LOADERS)
    for node in ast.walk(module):
        if not isinstance(node, ast.ImportFrom):
            continue
        imported = IMPORT_LOADERS.get(node.module or "", frozenset())
        names.update(
            alias.asname or alias.name for alias in node.names if alias.name in imported
        )
    return names


def _loads_by_name(func: ast.expr, names: set[str]) -> bool:
    """Whether *func* names one of the supported dynamic-import callables."""
    return _name_of(func) in names


def imported(module: ast.Module, package: str) -> set[str]:
    """Dotted names *module* imports anywhere, a `from` naming its submodules and a
    loader call's module, relative ones resolved against *package*."""
    names: set[str] = set()
    loaders = _loader_names(module)
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")[: len(package.split(".")) - node.level + 1]
            parts = [*(base if node.level else []), *(node.module or "").split(".")]
            stem = ".".join(part for part in parts if part)
            names.add(stem)
            names.update(f"{stem}.{alias.name}".lstrip(".") for alias in node.names)
        elif isinstance(node, ast.Call) and _loads_by_name(node.func, loaders):
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                absolute = _absolute(first.value, node)
                names.add(absolute or UNRESOLVED_DYNAMIC_IMPORT)
            else:
                names.add(UNRESOLVED_DYNAMIC_IMPORT)
    return names


def _path_tokens(text: str) -> set[str]:
    """Every `/a` and `/a/b` of a URL, ids dropped as a route's key drops `{id}`."""
    segments = [
        part
        for part in text.partition("?")[0].split("/")
        if part and not part.isdigit() and "{" not in part
    ]
    return {
        *(f"/{part}" for part in segments),
        *(f"/{a}/{b}" for a, b in zip(segments, segments[1:], strict=False)),
    }


def _references(node: ast.AST) -> set[str]:
    """The identifiers *node* mentions."""
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            found.add(child.id)
        elif isinstance(child, ast.Attribute):
            found.add(child.attr)
    return found


def _router_prefixes(module: ast.Module) -> dict[str, str]:
    """Each `APIRouter` variable of *module* and its literal prefix, or `""`."""
    found: dict[str, str] = {}
    for node in ast.walk(module):
        if (
            isinstance(node, ast.Assign | ast.AnnAssign)
            and isinstance(node.value, ast.Call)
            and _name_of(node.value.func) == "APIRouter"
        ):
            prefix = next(
                (
                    str(keyword.value.value)
                    for keyword in node.value.keywords
                    if keyword.arg == "prefix"
                    and isinstance(keyword.value, ast.Constant)
                ),
                "",
            )
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            found.update({_name_of(target): prefix for target in targets})
    return found


def _route_key(url: str) -> str:
    """The `/a/b` key of *url*, its first two literal segments; "" when it has none."""
    literal = [part for part in url.split("/") if part and part[0] != "{"]
    return "/" + "/".join(literal[:2]) if literal else ""


def _handlers(module: ast.Module) -> dict[str, dict[str, list[str]]]:
    """Each route handler of a router module: its `/a/b` keys, its whole routes and the
    names it uses."""
    prefixes = _router_prefixes(module)
    if not prefixes:
        return {}
    aliases = {
        alias.asname: alias.name.rpartition(".")[2]
        for node in ast.walk(module)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }
    handlers: dict[str, dict[str, list[str]]] = {}
    for node in ast.walk(module):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        routes: set[str] = set()
        for decorator in node.decorator_list:
            first = (
                decorator.args[0]
                if isinstance(decorator, ast.Call) and decorator.args
                else None
            )
            if (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr in ROUTE_METHODS
                and isinstance(first, ast.Constant)
                and isinstance(first.value, str)
            ):
                prefix = prefixes.get(_name_of(decorator.func.value), "")
                routes.add(f"{decorator.func.attr} {prefix + first.value}")
        keys = {_route_key(route.partition(" ")[2]) for route in routes} - {""}
        if keys:
            # A review asked to follow local helpers too. On 43 replayed merges that
            # moved 6, one from 9 test files to 34, the largest from 127 to 152, all for
            # tests that only pass through a helper, which the gate does not aim at.
            uses = _references(node)
            handlers[node.name] = {
                "keys": sorted(keys),
                "routes": sorted(routes),
                "uses": sorted(
                    uses | {aliases[name] for name in uses & aliases.keys()}
                ),
            }
    return handlers


def extract(source: str, package: str) -> dict[str, Any]:
    """What one file says: the modules it imports, the names it mentions, the URL
    pieces in its strings, its route handlers, and its `SCANS` or undeclared scan."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return EMPTY
    tokens: set[str] = set()
    for node in ast.walk(module):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith("/")
        ):
            tokens |= _path_tokens(node.value)
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                str(part.value) if isinstance(part, ast.Constant) else "{}"
                for part in node.values
            )
            if text.removeprefix("{}").startswith("/"):
                tokens |= _path_tokens(text)
    return {
        "imports": sorted(imported(module, package)),
        "words": sorted(set(WORD.findall(source))),
        "paths": sorted(tokens),
        "handlers": _handlers(module),
        "scans": repo_scans.declared_scans(module),
        "scans_repo": repo_scans.scans_undeclared(module),
    }


def is_test(path: str) -> bool:
    """Whether *path* is a runnable test module under a tests folder."""
    name = Path(path).name
    return "/tests/" in f"/{path}" and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def test_root(path: str) -> str:
    """The tests folder holding *path*."""
    return f"{path.partition('/tests/')[0]}/tests"


def test_roots(tree: Path) -> list[Path]:
    """The Python test roots the gate selects from, each run as its own session."""
    roots = [
        tree / "cli/tests",
        *sorted(tree.glob("*/*/tests")),
        *sorted(tree.glob("packages/plugins/*/tests")),
    ]
    return [
        root
        for root in dict.fromkeys(roots)
        if root.is_dir() and root.relative_to(tree).parts[0] in TEST_TREES
    ]


def is_source(path: str) -> bool:
    """Whether *path* is first-party code a test can be aimed at."""
    return (
        path.endswith(".py")
        and "/tests/" not in f"/{path}"
        and bool(dotted_names(path))
    )


@dataclass(frozen=True)
class SurfaceMap:
    """Every source and test file of one tree, and how each test links to them."""

    sources: frozenset[str]
    tests: tuple[str, ...]
    links: dict[str, dict[str, str]]
    importers: dict[str, frozenset[str]]
    words: dict[str, frozenset[str]]
    handlers: dict[str, dict[str, dict[str, list[str]]]]
    urls: dict[str, frozenset[str]]
    fixtures: dict[str, frozenset[str]]
    imports: dict[str, frozenset[str]]
    direct: dict[str, frozenset[str]]
    import_sources: dict[str, frozenset[str]]

    def uses(self) -> Counter[str]:
        """How many tests link to each source file."""
        return Counter(source for links in self.links.values() for source in links)

    def aimed(self, uses: Counter[str] | None = None) -> dict[str, frozenset[str]]:
        """Each test's `AIM` rarest links (scaffolding left out unless named for the
        test), plus every source the test is named after on top of `AIM`."""
        counts = uses if uses is not None else self.uses()
        # Named links stay in the `[:AIM]` ranking so a test whose named file is
        # already among its three rarest links keeps three aimed files, not four;
        # the union only adds a named file that rarer imports would have displaced.
        return {
            test: frozenset(
                {source for source, kind in links.items() if kind == "named"}
                | set(
                    sorted(
                        (
                            source
                            for source, kind in links.items()
                            if kind == "named" or counts[source] < SCAFFOLD
                        ),
                        key=lambda s: (counts[s], s),
                    )[:AIM]
                )
            )
            for test, links in self.links.items()
        }


def _helper_links(
    files: dict[str, dict[str, Any]],
    names: dict[str, str],
    helpers: dict[tuple[str, str], str],
    helper_index: dict[tuple[str, str], tuple[str, ...]],
) -> dict[str, set[str]]:
    """Each test-support file with the sources it imports, through other helpers too."""
    direct: dict[str, set[str]] = {}
    uses: dict[str, set[str]] = {}
    for path in helpers.values():
        direct[path] = {names[i] for i in files[path]["imports"] if i in names}
        if UNRESOLVED_DYNAMIC_IMPORT in files[path]["imports"]:
            direct[path].add(UNRESOLVED_DYNAMIC_IMPORT)
        uses[path] = _helpers_used(path, files[path]["imports"], helper_index)
    closed: dict[str, set[str]] = {}
    for path in helpers.values():
        seen, pending, sources = {path}, [path], set()
        while pending:
            current = pending.pop()
            sources |= direct[current]
            for other in uses[current] - seen:
                seen.add(other)
                pending.append(other)
        closed[path] = sources
    return closed


def _helpers_used(
    path: str,
    imports: Iterable[str],
    helper_index: dict[tuple[str, str], tuple[str, ...]],
) -> set[str]:
    """The support files of *path*'s test root that its *imports* name."""
    root = test_root(path)
    found: set[str] = set()
    for name in imports:
        for piece in {name.split(".")[0], name.split(".")[-1]}:
            found.update(helper_index.get((root, piece), ()))
    return found


def _named_sources(test: str, stems: dict[str, list[str]]) -> set[str]:
    """The sources *test*'s name says it is about, the closest when stems repeat."""
    subject = Path(test).stem.removeprefix("test_").removesuffix("_test")
    found: set[str] = set()
    near = set(Path(test).parts)
    for stem, paths in stems.items():
        if stem == "__init__":
            continue
        if subject == stem or (len(stem) >= NAME_MINIMUM and stem in subject):
            best = max(len(near & set(Path(p).parts)) for p in paths)
            found |= {p for p in paths if len(near & set(Path(p).parts)) == best}
    return found


def build(files: dict[str, dict[str, Any]], ghosts: Iterable[str] = ()) -> SurfaceMap:
    """Link every test in *files*; *ghosts* are paths this change deleted, which
    tests that still import them must link to."""
    names: dict[str, str] = {}
    known = [path for path in [*files, *ghosts] if is_source(path)]
    for path in known:
        for name in dotted_names(path):
            names[name] = path
    sources = frozenset(known)
    importers: dict[str, set[str]] = {}
    for path in sources & files.keys():
        for name in files[path]["imports"]:
            if (target := names.get(name)) and target != path:
                importers.setdefault(target, set()).add(path)
    stems: dict[str, list[str]] = {}
    for path in sources:
        stems.setdefault(Path(path).stem, []).append(path)
    route_paths: dict[str, set[str]] = {}
    for path in sources & files.keys():
        for handler in files[path]["handlers"].values():
            for key in handler["keys"]:
                route_paths.setdefault(key, set()).add(path)
    helpers = {
        (test_root(path), path): path
        for path in files
        if "/tests/" in f"/{path}" and not is_test(path)
    }
    helper_index: dict[tuple[str, str], tuple[str, ...]] = {}
    for root, path in helpers:
        helper_index.setdefault((root, Path(path).stem), ())
        helper_index[(root, Path(path).stem)] += (path,)
    helper_sources = _helper_links(files, names, helpers, helper_index)
    conftests: dict[str, tuple[str, ...]] = {}
    for helper in helpers.values():
        if Path(helper).name == "conftest.py":
            folder = str(Path(helper).parent)
            conftests[folder] = (*conftests.get(folder, ()), helper)
    fixtures: dict[str, set[str]] = {}
    for folder, found in conftests.items():
        # A review asked a root conftest's imports to reach its whole suite. That is the
        # fan-out this map removes, by the owner's rule that a test merely running code
        # is not aimed at it; the module's own tests still run because they name it.
        if folder == test_root(next(iter(found))):
            continue
        for helper in found:
            for source in helper_sources[helper]:
                if source == UNRESOLVED_DYNAMIC_IMPORT:
                    continue
                fixtures.setdefault(source, set()).add(folder)
    tests = tuple(sorted(path for path in files if is_test(path)))
    links: dict[str, dict[str, str]] = {}
    direct: dict[str, frozenset[str]] = {}
    imports: dict[str, frozenset[str]] = {}
    import_sources: dict[str, frozenset[str]] = {}
    for test in tests:
        facts = files[test]
        link: dict[str, str] = {}
        statically_imported: set[str] = set()
        unknown_import = UNRESOLVED_DYNAMIC_IMPORT in facts["imports"]
        for key in facts["paths"]:
            for source in route_paths.get(key, ()):
                link[source] = "url"
        for helper in _helpers_used(test, facts["imports"], helper_index):
            for source in helper_sources[helper]:
                if source == UNRESOLVED_DYNAMIC_IMPORT:
                    unknown_import = True
                else:
                    link[source] = "import"
                    statically_imported.add(source)
        test_path = Path(test)
        applicable = tuple(
            helper
            for parent in test_path.parents
            for helper in conftests.get(parent.as_posix(), ())
        )
        unknown_import |= any(
            UNRESOLVED_DYNAMIC_IMPORT in helper_sources[helper] for helper in applicable
        )
        # The files its own imports resolve to, apart from those its helpers reach.
        direct[test] = frozenset(names[i] for i in facts["imports"] if i in names)
        for target in direct[test]:
            link[target] = "import"
        statically_imported.update(direct[test])
        statically_imported.update(
            source
            for helper in applicable
            for source in helper_sources[helper]
            if source != UNRESOLVED_DYNAMIC_IMPORT
        )
        test_imports = set(facts["imports"])
        if unknown_import:
            test_imports.add(UNRESOLVED_DYNAMIC_IMPORT)
        imports[test] = frozenset(test_imports)
        import_sources[test] = frozenset(statically_imported)
        for source in _named_sources(test, stems):
            link[source] = "named"
        links[test] = link
    return SurfaceMap(
        sources=sources,
        tests=tests,
        links=links,
        importers={key: frozenset(value) for key, value in importers.items()},
        words={path: frozenset(facts["words"]) for path, facts in files.items()},
        handlers={path: files[path]["handlers"] for path in sources & files.keys()},
        urls={test: frozenset(files[test]["paths"]) for test in tests},
        fixtures={key: frozenset(value) for key, value in fixtures.items()},
        imports=imports,
        direct=direct,
        import_sources=import_sources,
    )


def _tracked(tree: Path) -> list[str]:
    """Every tracked Python file in *tree*."""
    listed = subprocess.run(
        ["git", "-C", str(tree), "ls-files", "-z", "--", "*.py"],
        check=True,
        capture_output=True,
    ).stdout
    return [os.fsdecode(name) for name in listed.split(b"\0") if name]


def _fingerprint() -> str:
    """Changes whenever this file or `repo_scans` does, so a new extractor rereads
    everything."""
    extractor = Path(__file__).read_bytes() + Path(repo_scans.__file__).read_bytes()
    return hashlib.sha256(extractor).hexdigest()


def _load_cache(path: Path) -> dict[str, Any]:
    """The stored facts, or nothing when absent, damaged or from another extractor."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if type(payload) is not dict or payload.get("fingerprint") != _fingerprint():
        return {}
    entries = payload.get("entries")
    return entries if type(entries) is dict else {}


def _save_cache(path: Path, entries: dict[str, Any]) -> None:
    """Replace the stored facts in one rename; a lost write only costs a reparse."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(
                {"fingerprint": _fingerprint(), "entries": entries},
                output,
                separators=(",", ":"),
            )
        temporary.replace(path)
    except OSError:
        pass
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def cache_path(tree: Path) -> Path:
    """Where this clone keeps the map's parsed facts, shared by all its worktrees."""
    common = subprocess.run(
        [
            "git",
            "-C",
            str(tree),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return Path(common) / MAP_NAME


def read_facts(tree: Path, cache: Path) -> tuple[dict[str, dict[str, Any]], int]:
    """Each tracked file's facts and how many were parsed; unchanged text is reused."""
    stored = _load_cache(cache)
    files: dict[str, dict[str, Any]] = {}
    entries: dict[str, Any] = {}
    parsed = 0
    for path in _tracked(tree):
        # A tracked link can point anywhere, `/dev/zero` included.
        if (tree / path).is_symlink():
            continue
        try:
            data = (tree / path).read_bytes()
        except OSError:
            continue
        package = package_of(path)
        key = hashlib.blake2b(
            data + b"\0" + package.encode(), digest_size=16
        ).hexdigest()
        facts = stored.get(key)
        if facts is None:
            facts = extract(data.decode(errors="ignore"), package)
            parsed += 1
        entries[key] = facts
        files[path] = facts
    if parsed or len(entries) != len(stored):
        _save_cache(cache, entries)
    return files, parsed


@dataclass(frozen=True)
class Change:
    """A source change's *names*, model *classes* and whether the whole file counts."""

    path: str
    names: frozenset[str]
    behaves_differently: bool
    classes: frozenset[str] = frozenset()
    fields: frozenset[str] = frozenset()
    gone: bool = False
    routes: frozenset[str] = frozenset()
    whole: bool = False
    adds_code: bool = False


def _without_docstrings(module: ast.Module) -> ast.Module:
    """*module* with every docstring dropped, so editing one changes nothing."""
    for node in ast.walk(module):
        if (
            isinstance(
                node,
                ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module,
            )
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body = node.body[1:] or [ast.Pass()]
    return module


def _typing_only(node: ast.stmt) -> bool:
    """Whether *node* is an `if TYPE_CHECKING:` block, which never runs."""
    return isinstance(node, ast.If) and _name_of(node.test) == "TYPE_CHECKING"


def _registers(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> bool:
    """Whether a decorator on *node* does something where the definition is written."""
    return any(
        _name_of(item.func if isinstance(item, ast.Call) else item)
        not in PLAIN_DECORATORS
        for item in node.decorator_list
    )


def _reached_unnamed(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether existing code can reach this new method unnamed: Python calls a dunder,
    and a decorator that is not a plain one can register it, as a validator's does."""
    dunder = node.name.startswith("__") and node.name.endswith("__")
    return dunder or _registers(node)


@dataclass(frozen=True)
class _Unit:
    """One function, class header or top-level statement of a file; *reached* is the
    class of a method that existing code would call without naming it."""

    shape: str
    names: frozenset[str]
    function: str
    references: frozenset[str]
    owner: str = ""
    reached: str = ""
    registers: bool = False


def _units(source: str) -> dict[str, _Unit] | None:
    """Every comparable piece of *source*, or `None` when it does not parse."""
    try:
        module = _without_docstrings(ast.parse(source))
    except (SyntaxError, ValueError, RecursionError):
        return None
    units: dict[str, _Unit] = {}

    def free(key: str) -> str:
        """*key*, numbered when an earlier piece has it: a setter repeats its getter."""
        count, found = 1, key
        while found in units:
            count += 1
            found = f"{key}@{count}"
        return found

    def add(prefix: str, body: list[ast.stmt], owner: str | None) -> None:
        """Record the pieces of *body*, a class's methods under the class's name."""
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                own = {node.name} if node.name not in GENERIC else set()
                if not own and owner:
                    own = {owner}
                units[free(prefix + node.name)] = _Unit(
                    ast.dump(node),
                    frozenset(own),
                    node.name,
                    frozenset(_references(node)),
                    reached=owner if owner and _reached_unnamed(node) else "",
                    registers=_registers(node),
                )
            elif isinstance(node, ast.ClassDef):
                header = ast.ClassDef(
                    name=node.name,
                    bases=node.bases,
                    keywords=node.keywords,
                    body=[ast.Pass()],
                    decorator_list=node.decorator_list,
                )
                units[f"{prefix}{node.name}#header"] = _Unit(
                    ast.dump(header),
                    frozenset({node.name}),
                    "",
                    frozenset(_references(header)),
                    registers=_registers(node),
                )
                add(f"{prefix}{node.name}.", node.body, node.name)
            elif isinstance(node, ast.Import | ast.ImportFrom):
                origin = f"{getattr(node, 'level', 0)}:{getattr(node, 'module', '')}"
                for alias in node.names:
                    units[f"{IMPORT}{alias.asname or alias.name}"] = _Unit(
                        f"{origin}:{alias.name}",
                        frozenset({alias.asname or alias.name.split(".")[0]}),
                        "",
                        frozenset(),
                    )
            elif not _typing_only(node):
                bound = {
                    child.id
                    for child in ast.walk(node)
                    if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
                }
                # A review asked to count this, but it moves only `import *` and
                # introspection, no production module uses `import *`, and counting
                # it took the replay's largest selection from 127 test files to 476.
                if bound == {"__all__"}:
                    continue
                if not bound and owner:
                    bound = {owner}
                digest = hashlib.blake2b(ast.dump(node).encode(), digest_size=8)
                label = ",".join(sorted(bound)) or f"statement:{digest.hexdigest()}"
                units[free(prefix + label)] = _Unit(
                    ast.dump(node),
                    frozenset(bound),
                    "",
                    frozenset(_references(node)),
                    owner or "",
                )

    add("", module.body, None)
    return units


def _with_public_callers(
    names: set[str], units: dict[str, _Unit], constants: set[str]
) -> tuple[set[str], set[str]]:
    """*names* plus the code in the file using a private one or a changed constant: both
    are reached only through their users. A generic method counts as its class. Second,
    the classes whose fields were reached."""
    grown = set(names)
    owners: set[str] = set()
    pending = [name for name in names if name.startswith("_") or name in constants]
    while pending:
        used = pending.pop()
        for key, unit in units.items():
            if used in unit.references:
                built = not unit.function and not key.endswith("#header")
                if unit.owner:
                    owners.add(unit.owner)
                for caller in unit.names - grown:
                    grown.add(caller)
                    if caller.startswith("_") or built:
                        pending.append(caller)
    return grown, owners


def _routes(source: str | None) -> set[str]:
    """The method and URL of every route *source* declares."""
    try:
        handlers = _handlers(ast.parse(source or ""))
    except (SyntaxError, ValueError, RecursionError):
        return set()
    return {route for handler in handlers.values() for route in handler["routes"]}


def _reordered(old: dict[str, _Unit], new: dict[str, _Unit]) -> list[str]:
    """Statements that kept their text but moved among the others in their scope."""

    def order(units: dict[str, _Unit], other: dict[str, _Unit]) -> dict[str, list[str]]:
        """The kept statements of each module or class scope, in written order."""
        scopes: dict[str, list[str]] = {}
        for key, unit in units.items():
            definition = key.startswith(IMPORT) or (
                (unit.function or key.endswith("#header")) and not unit.registers
            )
            if key in other and not definition:
                scopes.setdefault(key.rpartition(".")[0], []).append(key)
        return scopes

    then, now = order(old, new), order(new, old)
    return [
        key
        for scope, keys in then.items()
        for key, written in zip(keys, now.get(scope, keys), strict=False)
        if key != written
    ]


def change_in(path: str, before: str | None, after: str | None) -> Change:
    """Compare a file's two versions; new code and comment edits change no behaviour."""
    if before is None:
        # A new initializer runs before every module of its folder a test imports.
        runs = Path(path).name == "__init__.py"
        return Change(path, frozenset(), behaves_differently=runs, adds_code=True)
    old = _units(before)
    new = _units(after) if after is not None else {}
    if old is None or new is None:
        return Change(path, frozenset(), behaves_differently=True, adds_code=True)
    # A dropped import matters only if the file still uses the name or re-exports it.
    used = {name for unit in new.values() for name in unit.references}
    package = Path(path).name == "__init__.py"
    moved = [
        key
        for key, unit in old.items()
        if (
            key not in new
            and (
                after is None
                or package
                or not key.startswith(IMPORT)
                or unit.names & used
            )
        )
        or (key in new and new[key].shape != unit.shape)
    ]
    moved += _reordered(old, new)
    # A field, dunder or registered method added to a class that existed changes it.
    grown = [
        key
        for key, unit in new.items()
        if key not in old
        and (unit.owner or unit.reached)
        and f"{key.rpartition('.')[0]}#header" in old
    ]
    if not moved and not grown:
        # New definitions touch nothing existing; a new bare statement runs at import.
        # Added code selects no test of its own by the gate's approved rule, even where
        # it runs at import: a new route is the usual case and its tests ship with it.
        runs = after is None or any(
            key not in old and not unit.names and not unit.function
            for key, unit in new.items()
        )
        return Change(
            path,
            frozenset(),
            behaves_differently=runs,
            gone=after is None,
            adds_code=any(key not in old for key in new),
        )
    added = {new[key].owner or new[key].reached for key in grown}
    names: set[str] = set(added)
    for key in moved:
        names |= old[key].names
    fields = {name for key in moved if old[key].owner for name in old[key].names}
    classes = {old[key].owner for key in moved if old[key].owner}
    classes |= added
    constants = {
        name
        for key in moved
        if not key.startswith(IMPORT)
        and not key.endswith("#header")
        and not old[key].function
        and not old[key].owner
        for name in old[key].names
    }
    reached, owners = _with_public_callers(names - GENERIC, new or old, constants)
    return Change(
        path,
        frozenset(reached),
        behaves_differently=True,
        classes=frozenset(classes | owners),
        fields=frozenset(fields),
        gone=after is None,
        routes=frozenset(
            _route_key(route.partition(" ")[2])
            for route in _routes(before) - _routes(after)
        )
        - {""},
    )


def changed_since(tree: Path, base: str) -> tuple[str, list[str], list[str]]:
    """Where the checkout left *base*, the files changed since, and those renamed in."""
    git = ["git", "-C", str(tree)]
    start = subprocess.run(
        [*git, "merge-base", base, "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    listed = subprocess.run(
        [*git, "diff", "--name-status", "-z", "--find-renames", start, "HEAD"],
        check=True,
        capture_output=True,
    ).stdout
    fields = iter(os.fsdecode(field) for field in listed.split(b"\0") if field)
    paths: list[str] = []
    moved: list[str] = []
    for status in fields:
        if status.startswith("R"):
            paths.append(next(fields))
            moved.append(next(fields))
            paths.append(moved[-1])
        elif status.startswith("C"):
            next(fields)
            paths.append(next(fields))
        else:
            paths.append(next(fields))
    return start, paths, moved


def _show(tree: Path, revision: str, path: str) -> str | None:
    """A file's text at *revision*, or `None` when it did not exist there."""
    shown = subprocess.run(
        ["git", "-C", str(tree), "show", f"{revision}:{path}"],
        capture_output=True,
        text=True,
        errors="ignore",
    )
    return shown.stdout if shown.returncode == 0 else None


def _source_root(path: str) -> str | None:
    """The package source root containing *path*, or a scripts root."""
    parts = Path(path).parts
    if len(parts) >= 3 and parts[:2] == ("packages", "plugins"):
        return "/".join(parts[:3])
    if "src" in parts:
        return "/".join(parts[: parts.index("src") + 1])
    if parts[0] == "scripts":
        return "scripts"
    if parts[:2] == ("cli", "scripts"):
        return "cli/scripts"
    if parts[:3] == ("services", "api", "scripts"):
        return "services/api/scripts"
    return None


def _unknown_importers(current: SurfaceMap, path: str) -> dict[str, str]:
    """Tests with unresolved imports in the source roots that contain *path*."""
    if path not in current.sources or (root := _source_root(path)) is None:
        return {}
    found: dict[str, str] = {}
    for test in current.tests:
        if UNRESOLVED_DYNAMIC_IMPORT not in current.imports[test]:
            continue
        owner = Path(test_root(test)).parent
        roots = {str(owner / "src")}
        if owner.parts[:2] == ("packages", "plugins"):
            roots.add(owner.as_posix())
        if owner.name in {"cli", "api"}:
            roots.add(str(owner / "scripts"))
            roots.add("scripts")
        roots.update(
            linked_root
            for linked in current.import_sources[test]
            if (linked_root := _source_root(linked))
        )
        if root in roots:
            found[test] = "unknown-import"
    return found


def select(current: SurfaceMap, changes: Iterable[Change]) -> dict[str, dict[str, str]]:
    """For each changed source, the tests aimed at it and how each one links."""
    uses = current.uses()
    aimed = current.aimed(uses)
    chosen: dict[str, dict[str, str]] = {}
    for change in changes:
        found: dict[str, str] = {}
        unknown = (
            _unknown_importers(current, change.path)
            if change.behaves_differently or change.adds_code
            else {}
        )
        if change.behaves_differently:
            # A review asked to skip through-users for a file 100 or more tests link to.
            # That is a cap with no dated incident (Code rule 12), and none of the 60
            # merges replayed on 2026-12-09 widened through such a file.
            found = (
                {
                    **_through_users(current, aimed, change),
                    **_through_routes(current, change),
                    **_aimed_at(current, aimed, change.path, change.names),
                    **_through_package(current, change.path),
                }
                or linked(current, change.path)
                or _nearest(current, aimed, change.path)
            )
            # Importers add to the tests the rules above chose, dropping none.
            found = {
                **_importers(current, change.path, change.names, uses, change.whole),
                **found,
            }
            if change.gone:
                found = {**found, **linked(current, change.path)}
        # A test named by no import can still reach new code through a computed loader.
        chosen[change.path] = {**unknown, **found}
    return chosen


def _aimed_at(
    current: SurfaceMap,
    aimed: dict[str, frozenset[str]],
    path: str,
    names: frozenset[str],
) -> dict[str, str]:
    """Tests aimed at *path*; one that only imports it must mention a changed name."""
    found: dict[str, str] = {}
    for test in current.tests:
        if path not in aimed[test]:
            continue
        kind = current.links[test][path]
        if kind == "import" and names and not names & current.words[test]:
            continue
        found[test] = kind
    return found


def _importers(
    current: SurfaceMap,
    path: str,
    names: frozenset[str],
    uses: Counter[str],
    whole: bool,
) -> dict[str, str]:
    """Direct test importers mentioning a changed name, or all for a whole-file change;
    none for scaffolding or a partial change that names nothing."""
    if (not names and not whole) or uses[path] >= SCAFFOLD:
        return {}
    return {
        test: current.links[test][path]
        for test in current.tests
        # Only the file its own import resolved to, never one a helper reached.
        if path in current.direct[test] and (whole or names & current.words[test])
    }


def _through_package(current: SurfaceMap, path: str) -> dict[str, str]:
    """Tests importing anything from a package whose initializer is *path*."""
    if Path(path).name != "__init__.py":
        return {}
    packages = dotted_names(path)
    below = tuple(f"{name}." for name in packages)
    return {
        test: "package"
        for test in current.tests
        if any(
            name in packages or name.startswith(below) for name in current.imports[test]
        )
    }


def _through_routes(current: SurfaceMap, change: Change) -> dict[str, str]:
    """Tests calling a route whose handler uses a changed name of a file it imports."""
    keys: set[str] = set(change.routes)
    for user in current.importers.get(change.path, ()):
        for handler in current.handlers.get(user, {}).values():
            if ((change.names - change.fields) | change.classes) & set(handler["uses"]):
                keys.update(handler["keys"])
    return {test: "route" for test in current.tests if keys & current.urls[test]}


def _through_users(
    current: SurfaceMap, aimed: dict[str, frozenset[str]], change: Change
) -> dict[str, str]:
    """Tests aimed at the files that import the changed file and use a changed name."""
    users = {
        user
        for user in current.importers.get(change.path, ())
        if change.names & current.words[user]
    }
    return {test: "through-user" for test in current.tests if users & aimed[test]}


def _nearest(
    current: SurfaceMap, aimed: dict[str, frozenset[str]], path: str
) -> dict[str, str]:
    """The tests of the closest files importing *path*, one hop up at a time, stopping
    at the first hop that has any: 92 of 237 changed files have no test of their own."""
    seen: set[str] = set()
    frontier = {path}
    while frontier:
        found = {
            folder: "conftest"
            for node in frontier
            for folder in current.fixtures.get(node, ())
        }
        found.update(
            {test: "nearest" for test in current.tests if frontier & aimed[test]}
        )
        if found:
            return found
        seen |= frontier
        frontier = {up for node in frontier for up in current.importers.get(node, ())}
        frontier -= seen
    return {}


def linked(current: SurfaceMap, path: str) -> dict[str, str]:
    """Every test linking to *path*, whatever a change selected from it."""
    return {test: "linked" for test in current.tests if path in current.links[test]}


#: The map of a tree with nothing a test can be aimed at.
NO_MAP = SurfaceMap(frozenset(), (), {}, {}, {}, {}, {}, {}, {}, {}, {})


@dataclass(frozen=True)
class Picked:
    """One tree's map and the tests chosen from it for one change."""

    current: SurfaceMap
    changes: list[Change]
    chosen: dict[str, dict[str, str]]
    parsed: int
    seconds: float


def pick(
    tree: Path,
    base: str | None,
    paths: Iterable[str],
    moved: Iterable[str] = (),
) -> Picked:
    """Remap *tree* and choose the tests for *paths*. With no *base* to compare, and
    for a file *moved* here (its importers changed with it), the whole file counts."""
    with mapping(tree):
        return _pick(tree, base, paths, moved)


def _pick(
    tree: Path,
    base: str | None,
    paths: Iterable[str],
    moved: Iterable[str] = (),
) -> Picked:
    """`pick`, with *tree*'s plugin manifests in force."""
    started = time.perf_counter()
    named = [path for path in paths if is_source(path)]
    if not named:
        return Picked(NO_MAP, [], {}, 0, 0.0)
    try:
        files, parsed = read_facts(tree, cache_path(tree))
    except subprocess.CalledProcessError:
        files, parsed = {}, 0
    current = build(files, [path for path in named if path not in files])
    whole = {path for path in named if not base or path in set(moved)}
    changes = [
        Change(path, frozenset(), behaves_differently=True, whole=True)
        if path in whole
        else change_in(path, _show(tree, str(base), path), _show(tree, "HEAD", path))
        for path in named
    ]
    chosen = select(current, changes)
    return Picked(current, changes, chosen, parsed, time.perf_counter() - started)


def explain(picked: Picked) -> str:
    """What the change touched, the tests it chose and how many it left out."""
    lines = [
        f"map updated in {picked.seconds:.2f}s ({picked.parsed} files re-read)",
    ]
    every: set[str] = set()
    passing: set[str] = set()
    for change in picked.changes:
        tests = picked.chosen.get(change.path, {})
        every |= set(tests)
        passing |= set(linked(picked.current, change.path))
        moved = ", ".join(sorted(change.names)[:6]) or (
            "behaviour changed" if change.behaves_differently else "no behaviour change"
        )
        lines.append(f"{change.path}  [{moved}]  -> {len(tests)} tests")
        lines.extend(f"    {kind:17s}{test}" for test, kind in sorted(tests.items()))
    roots = Counter(test_root(test) for test in every)
    areas = ", ".join(f"{root} ({count})" for root, count in sorted(roots.items()))
    lines.append(f"{len(every)} test files chosen{f' in {areas}' if areas else ''}")
    lines.append(f"{len(passing - every)} tests only pass through this code: left out")
    return "\n".join(lines)


def main() -> int:
    """`--explain BASE` prints HEAD's selection; no arguments refreshes the map."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--explain", metavar="BASE")
    args = parser.parse_args()
    tree = Path.cwd()
    if args.explain:
        base, names, moved = changed_since(tree, args.explain)
        print(explain(pick(tree, base, names, moved)))
        return 0
    started = time.perf_counter()
    files, parsed = read_facts(tree, cache_path(tree))
    current = build(files)
    print(
        f"surface map: {len(current.tests)} tests, {len(current.sources)} sources, "
        f"{parsed} files re-read, {time.perf_counter() - started:.2f}s",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
