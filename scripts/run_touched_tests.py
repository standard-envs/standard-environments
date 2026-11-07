#!/usr/bin/env python3
"""Verify touched PR surfaces and tests from each exact pushed revision."""

from __future__ import annotations

import argparse
import ast
import contextlib
import functools
import importlib.util
import json
import os
import re
import shlex
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.run_touched_tests` it is not.
try:
    from coverage_map import CoverageMap, load, load_failures, map_path, test_roots
    from import_cache import ImportCache, cached_imports
    from lanes.bounded_suite import test_files
    from suite_lock import clone_handoff, make_gate_temp_dir
except ModuleNotFoundError:
    from scripts.coverage_map import (
        CoverageMap,
        load,
        load_failures,
        map_path,
        test_roots,
    )
    from scripts.import_cache import ImportCache, cached_imports
    from scripts.lanes.bounded_suite import test_files
    from scripts.suite_lock import clone_handoff, make_gate_temp_dir

PYTHON_TEST_ROOTS = (
    "packages/",
    "services/",
    "cli/",
)
WEB_SOURCE_TEST_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
)
PYTHON_LINT_CONFIGS = frozenset({"ruff.toml", ".ruff.toml", "mypy.ini", "setup.cfg"})
PYTHON_RUNTIME_INPUTS = frozenset({"pyproject.toml", "uv.lock", ".python-version"})
ZERO_SHA = "0" * 40
CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".sh"})
SHARED_MAKEFILE = Path(__file__).resolve().parents[1] / "Makefile"
#: This hook's own scripts, which run whatever tree is pushed.
TOOLING = Path(__file__).resolve().parent
TEMP_GUARD = "cli/tests/test_temp_folder_guard.py"
TEMP_GUARD_DONE = "GE_PRE_PUSH_TEMP_GUARD_DONE"
# Slash-free guard patterns match basenames, as the repository-wide scans do.
SHARED_GUARD_INPUTS = {
    # A new revision is named by no test, and the head constant is written by hand.
    "services/api/tests/test_migrations_report.py": (
        "services/api/migrations/versions/*",
    ),
    # Lists every tracked image definition, so no test names the one that changed.
    "cli/tests/test_aikido_dependency_floors.py": (
        "*Dockerfile*",
        "task.toml",
        "bundle.toml",
    ),
    "packages/ge-core/tests/test_storage_removal_guard.py": (
        "Dockerfile*",
        "compose*.yml",
        "compose*.yaml",
        "docker-compose*.yml",
        "docker-compose*.yaml",
        ".env*",
        "Makefile",
        "pyproject.toml",
        "uv.lock",
        "scripts/aws*",
    ),
    "packages/ge-core/tests/test_control_plane_stores_nothing.py": (
        "services/api/src/ge_api/*",
        "services/worker/src/ge_worker/*",
    ),
    "packages/ge-core/tests/test_run_plugins.py": (
        "packages/plugins/run-analysis/plugin.toml",
        "packages/plugins/run-analysis/src/*",
        "packages/plugins/trace-to-skill/plugin.toml",
    ),
    "packages/ge-core/tests/test_plugin_exec.py": (
        "packages/plugins/run-analysis/plugin.toml",
        "packages/plugins/run-analysis/src/*",
    ),
    # These parse every production module as text, so the coverage map names neither.
    "services/api/tests/test_r4b_trust_ingest_boundary.py": (
        "packages/ge-core/src/*",
        "packages/ge-criteria/src/*",
        "packages/ge-adapter-apex/src/*",
        "services/api/src/*",
        "services/worker/src/*",
        "cli/src/*",
    ),
    "services/api/tests/test_row_lock_strength.py": (
        "services/*/src/*",
        "packages/*/src/*",
    ),
}


def test_kind(path: str) -> str | None:
    if (
        path.endswith(".py")
        and path.startswith(PYTHON_TEST_ROOTS)
        and "/tests/" in path
    ):
        return "python"
    if path.startswith("web/src/") and path.endswith(WEB_SOURCE_TEST_SUFFIXES):
        return "web"
    if path.startswith("web/scripts/") and path.endswith(".test.mjs"):
        return "web"
    return None


@dataclass
class PushedGroup:
    """Flat changed paths and their Git change identities for one pushed revision."""

    sha: str
    paths: list[str]
    base: str | None = None
    changes: tuple[tuple[str, ...], ...] = ()


def read_manifest(path_file: Path) -> tuple[list[str], list[PushedGroup]]:
    """Read current provenance or legacy manifests without assuming rename identity."""
    payload: Any = json.loads(path_file.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        paths = list(
            dict.fromkeys(path for path in payload if isinstance(path, str) and path)
        )
        return paths, []
    if not isinstance(payload, dict) or payload.get("version") not in {1, 2}:
        raise ValueError("unsupported touched-test manifest")
    grouped: dict[str, PushedGroup] = {}
    for raw_group in payload.get("groups", []):
        if not isinstance(raw_group, dict) or not isinstance(raw_group.get("sha"), str):
            raise ValueError("invalid touched-test manifest group")
        sha = raw_group["sha"]
        raw_paths = raw_group.get("paths", [])
        if not isinstance(raw_paths, list):
            raise ValueError("invalid touched-test path group")
        paths = [path for path in raw_paths if isinstance(path, str) and path]
        group = PushedGroup(sha, paths)
        if payload["version"] == 2:
            base = raw_group.get("base")
            changes = raw_group.get("changes")
            if not (
                isinstance(base, str)
                and re.fullmatch(r"[0-9a-f]{40}", base)
                and re.fullmatch(r"[0-9a-f]{40}", sha)
                and isinstance(changes, list)
                and all(
                    isinstance(change, list)
                    and len(change) >= 2
                    and all(isinstance(value, str) and value for value in change)
                    and re.fullmatch(r"[ADMTUXB]|[RC](?:100|0?[0-9]{1,2})", change[0])
                    and len(change) == (3 if change[0].startswith(("R", "C")) else 2)
                    for change in changes
                )
            ):
                raise ValueError("invalid touched-test change provenance")
            group.base = base
            group.changes = tuple(tuple(change) for change in changes)
            expected = [
                path
                for change in changes
                for path in change[1:]
                if not _is_metadata(path)
            ]
            if list(dict.fromkeys(paths)) != list(dict.fromkeys(expected)):
                raise ValueError("touched-test paths disagree with change provenance")
        if sha in grouped:
            previous = grouped[sha]
            if (previous.base, previous.changes) != (group.base, group.changes):
                raise ValueError("conflicting touched-test change provenance")
            previous.paths.extend(paths)
        else:
            grouped[sha] = group
    groups = list(grouped.values())
    for group in groups:
        group.paths = list(dict.fromkeys(group.paths))
    paths = list(dict.fromkeys(path for group in groups for path in group.paths))
    return paths, groups


def existing(paths: list[str]) -> list[str]:
    return [path for path in paths if Path(path).is_file()]


def run(command: list[str], **options: Any) -> None:
    """Run *command*, raising on a non-zero exit; *options* go to `subprocess.run`."""
    subprocess.run(command, check=True, **options)


def python_test_role(path: str) -> str | None:
    if test_kind(path) != "python":
        return None
    name = Path(path).name
    if name.startswith("test_") or name.endswith("_test.py"):
        return "runnable"
    return "support"


def python_test_root(path: str) -> str:
    prefix, _separator, _remainder = path.partition("/tests/")
    return f"{prefix}/tests"


def root_has_runnable_tests(root: str) -> bool:
    directory = Path(root)
    return any(
        path.is_file()
        and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        for path in directory.rglob("*.py")
    )


def _git_output(command: list[str]) -> bytes:
    return subprocess.run(command, check=True, capture_output=True).stdout


def _remote_base(remote_name: str, local_sha: str) -> str:
    remote_head = subprocess.run(
        ["git", "symbolic-ref", "-q", f"refs/remotes/{remote_name}/HEAD"],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not remote_head:
        fallback = f"refs/remotes/{remote_name}/main"
        exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", fallback], check=False
        )
        if exists.returncode != 0:
            raise RuntimeError("remote default branch is unavailable")
        remote_head = fallback
    return _git_output(["git", "merge-base", local_sha, remote_head]).decode().strip()


def _diff_changes(base: str, head: str) -> tuple[tuple[str, ...], ...]:
    """Preserve Git statuses and rename/copy pairs without splitting path contents."""
    payload = _git_output(
        ["git", "diff", "--name-status", "-z", "--find-renames", base, head]
    )
    fields = payload.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    changes: list[tuple[str, ...]] = []
    index = 0
    while index < len(fields):
        status = fields[index].decode("ascii")
        index += 1
        path_count = 2 if status.startswith(("R", "C")) else 1
        if index + path_count > len(fields):
            raise RuntimeError("truncated NUL-delimited git diff")
        changes.append(
            (
                status,
                *(os.fsdecode(path) for path in fields[index : index + path_count]),
            )
        )
        index += path_count
    return tuple(changes)


def _diff_paths(base: str, head: str) -> list[str]:
    """Retain the flat path view used by the CI planner."""
    return [path for change in _diff_changes(base, head) for path in change[1:]]


def _is_okf_note(path: str) -> bool:
    """Recognize knowledge notes and verification records as data."""
    return path.startswith("okf/") and (
        path.endswith(".md")
        or (path.startswith("okf/attestations/") and path.endswith((".yaml", ".yml")))
    )


def _is_metadata(path: str) -> bool:
    """Whether a changed path has no test surface: a doc's code blocks are read by the
    temp-folder guard, so only git's own files qualify."""
    return path in {".gitignore", ".gitattributes"}


def collect_paths(remote_name: str, updates_file: Path, paths_file: Path) -> int:
    """Collect exact base/head changes once for each pushed revision."""
    paths_file.write_text('{"version": 2, "groups": []}\n', encoding="utf-8")
    updates = updates_file.read_text(encoding="utf-8").splitlines()
    if not updates:
        return 1
    grouped: dict[str, PushedGroup] = {}
    status = 0
    try:
        for update in updates:
            _local_ref, local_sha, _remote_ref, _remote_sha = update.split()
            if local_sha == ZERO_SHA:
                continue
            if len(local_sha) != 40 or any(
                character not in "0123456789abcdef" for character in local_sha
            ):
                raise ValueError("invalid local object id")
            grouped.setdefault(local_sha, PushedGroup(local_sha, []))
        for local_sha in grouped:
            base = _remote_base(remote_name, local_sha)
            changes = _diff_changes(base, local_sha)
            paths = [
                path
                for change in changes
                for path in change[1:]
                if not _is_metadata(path)
            ]
            grouped[local_sha] = PushedGroup(local_sha, paths, base, changes)
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError):
        status = 1
    paths_file.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [asdict(group) for group in grouped.values()],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return status


def contract_targets(paths: list[str]) -> list[str]:
    """Select contracts from their inputs; gate definitions retain every contract."""
    if any(path in {"Makefile", "scripts/run_touched_tests.py"} for path in paths):
        return ["contracts"]
    targets = ["contracts-okf", "contracts-temp"]
    dependency = any(
        Path(path).name
        in {
            "pyproject.toml",
            "uv.lock",
            "package.json",
            "pnpm-lock.yaml",
            "pnpm-workspace.yaml",
            ".terraform.lock.hcl",
            "mise.toml",
            "mise.lock",
        }
        or path.startswith("scripts/check_dependency_policy")
        or "Dockerfile" in Path(path).name
        or path.endswith((".tf", ".tf.json"))
        for path in paths
    )
    python_config = any(Path(path).name in PYTHON_RUNTIME_INPUTS for path in paths)
    if dependency:
        targets.append("contracts-policy")
    if python_config:
        targets.append("contracts-locks")
    if any(
        path.startswith("infra/litellm/gcp/") or path in {"mise.toml", "mise.lock"}
        for path in paths
    ):
        targets.append("contracts-terraform")
    if python_config or any(
        path.startswith(("services/api/", "packages/"))
        and "/tests/" not in path
        and not path.endswith(".md")
        for path in paths
    ):
        targets.extend(("contracts-openapi", "contracts-schema"))
    return targets


def production_gate(paths: list[str]) -> tuple[str, str]:
    """Keep language checks separate from documentation and shared data inputs."""
    production = [path for path in paths if test_kind(path) is None]
    if not production:
        return "", "touched tests"
    targets = contract_targets(production)
    shared = "Makefile" in production
    # Ruff/mypy check Python; lint-web checks web/, neither shell nor workflows.
    # Shared tooling keeps its reader tests without selecting unrelated linters.
    python = shared or any(
        path.endswith(".py")
        or Path(path).name in PYTHON_RUNTIME_INPUTS | PYTHON_LINT_CONFIGS
        for path in production
    )
    web = shared or any(
        path.startswith("web/") and not path.endswith(".md") for path in production
    )
    if python:
        targets.extend(("lint-py", "type-py"))
    if web:
        targets.append("lint-web")
    return " ".join(targets), "affected static checks"


def python_surface(path: str) -> str | None:
    if path.startswith("cli/"):
        return "cli/tests"
    parts = Path(path).parts
    if len(parts) >= 4 and parts[:2] == ("packages", "plugins"):
        # A plugin (packages/plugins/<name>/) is not a uv package; its tests sit
        # beside it.
        return f"packages/plugins/{parts[2]}/tests"
    if len(parts) >= 3 and parts[0] in {"packages", "services"}:
        return f"{parts[0]}/{parts[1]}/tests"
    return None


@functools.cache
def _suite_texts(tree: str) -> tuple[tuple[str, str], ...]:
    """Read test modules and support files in each Python test root."""
    return tuple(
        (str(test.relative_to(tree)), test.read_text(errors="ignore"))
        for root in test_roots(Path(tree))
        for test in sorted(root.rglob("*.py"))
    )


def _folder_readers(path: str) -> list[str]:
    """Test files naming a folder above *path* as a whole (`"infra"`, `"infra/x/"`,
    `ROOT / "infra"`), not one of the other files in it."""
    patterns = [
        re.compile(
            rf'(?:"{re.escape(folder.as_posix())}/?"'
            rf"|{re.escape(' / '.join(f'"{part}"' for part in folder.parts))})"
            r'(?!\s*/\s*")'
        )
        for folder in list(Path(path).parents)[:-1]
    ]
    found = [
        reached
        for test, text in _suite_texts(str(Path.cwd()))
        if any(pattern.search(text) for pattern in patterns)
        for reached in (
            [test] if python_test_role(test) == "runnable" else helper_readers(test)
        )
    ]
    return list(dict.fromkeys(found))


def _suites_naming(path: str) -> list[str]:
    """Select reader test files; a helper naming *path* selects the tests it reaches."""
    # A test names a file by its path, its pathlib parts, a root file's quoted
    # name, or (for a direct script) its stem.
    parts = Path(path).parts
    names = {path, " / ".join(f'"{part}"' for part in parts)}
    if len(parts) == 1:
        names.add(f'"{path}"')
    if len(parts) == 2 and parts[0] == "scripts" and parts[-1] != "__init__.py":
        names.add(Path(path).stem)
    parents = (
        {str(Path(path).parent), " / ".join(f'"{part}"' for part in parts[:-1])}
        if len(parts) > 1
        else set()
    )
    found = [
        reached
        for test, text in _suite_texts(str(Path.cwd()))
        if any(name in text for name in names)
        or (f'"{parts[-1]}"' in text and any(parent in text for parent in parents))
        # A helper no test imports (a capture script run by hand) adds no tests.
        for reached in (
            [test] if python_test_role(test) == "runnable" else helper_readers(test)
        )
    ]
    return list(dict.fromkeys(found))


def _dotted_names(path: str) -> list[str]:
    """Resolve src modules and scripts packages; only direct scripts have bare names."""
    parts = Path(path).with_suffix("").parts
    script = len(parts) >= 2 and parts[0] == "scripts"
    script_package = (
        len(parts) >= 2 and parts[-2] == "scripts" and "src" not in parts[:-1]
    )
    direct_script = script_package and parts[-1] != "__init__"
    if script:
        dotted = parts
    elif "src" in parts[:-1]:
        dotted = parts[parts.index("src") + 1 :]
    elif script_package:
        dotted = parts[-2:]
    else:
        return []
    dotted = dotted[:-1] if dotted[-1] == "__init__" else dotted
    return [
        *([parts[-1]] if direct_script else []),
        *([".".join(dotted)] if dotted else []),
    ]


@functools.cache
def _tracked_python_files(tree: str) -> tuple[str, ...]:
    """Exact tracked Python paths, including executables without an import name."""
    try:
        listed = _git_output(["git", "-C", tree, "ls-files", "-z", "--", "*.py"])
    except subprocess.CalledProcessError:
        return ()
    return tuple(map(os.fsdecode, filter(None, listed.split(b"\0"))))


@functools.cache
def _module_files(tree: str) -> dict[str, tuple[str, ...]]:
    """Map tracked dotted modules and direct scripts' bare aliases to their files."""
    modules: dict[str, list[str]] = {}
    for path in _tracked_python_files(tree):
        for name in _dotted_names(path):
            modules.setdefault(name, []).append(path)
    return {name: tuple(paths) for name, paths in modules.items()}


def _module_present(tree: str, path: str) -> bool:
    """Require exact Git spelling as well as a file; case aliases are not identities."""
    return Path(tree, path).is_file() and path in _tracked_python_files(tree)


@functools.cache
def _package_map(tree: str) -> dict[str, str]:
    """Each tracked module file with its dotted name, for resolving relative imports."""
    return {
        path: name
        for name, paths in _module_files(tree).items()
        for path in paths
        if "." in name
    }


@functools.cache
def _imported(source: str, package: str) -> frozenset[str]:
    """Dotted names *source* imports anywhere, a `from` naming its submodules and a
    literal `import_module` its module, relative ones resolved against *package*."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return frozenset()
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
    return frozenset(names)


def _imports_for(source: str, package: str) -> frozenset[str]:
    """Reuse pure extraction through the active selection's persistent cache."""
    return cached_imports(source, package, _imported)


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


def _payload_text(node: ast.expr) -> tuple[str, bool]:
    """A `-m` or `-c` argument's text, `*` standing for each value an f-string fills
    in, and whether it was a plain string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, True
    if isinstance(node, ast.JoinedStr):
        parts = (p.value if isinstance(p, ast.Constant) else "*" for p in node.values)
        return "".join(map(str, parts)), False
    return ast.unparse(node), False


def _child_entries(text: str) -> set[str]:
    """Modules a test starts in a child Python: `-m` targets, scripts it names, and
    what its `-c` snippets import."""
    try:
        module = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    entries: set[str] = set()
    assigned = {
        target.id: node.value
        for node in ast.walk(module)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in ast.walk(module):
        constant = node.value if isinstance(node, ast.Constant) else None
        if isinstance(constant, str) and constant.endswith(".py"):
            entries.add(f"scripts.{Path(constant).stem}")
        if not isinstance(node, ast.List | ast.Tuple):
            continue
        for index, executable in enumerate(node.elts):
            if (
                isinstance(executable, ast.Attribute)
                and isinstance(executable.value, ast.Name)
                and executable.value.id == "sys"
                and executable.attr == "executable"
            ):
                arguments = node.elts[index + 1 :]
                offset = 0
                while offset < len(arguments):
                    argument = arguments[offset]
                    if not isinstance(argument, ast.Constant) or not isinstance(
                        argument.value, str
                    ):
                        break
                    option = argument.value
                    if re.fullmatch(
                        r"-(?:B|E|I|O{1,2}|P|s|S|u|b{1,2}|d|q|v{1,2})", option
                    ):
                        offset += 1
                        continue
                    if option in {"-W", "-X"}:
                        if offset + 1 >= len(arguments):
                            break
                        parameter = arguments[offset + 1]
                        if not isinstance(parameter, ast.Constant) or not isinstance(
                            parameter.value, str
                        ):
                            break
                        offset += 2
                        continue
                    if option.startswith(("-W", "-X")) and len(option) > 2:
                        offset += 1
                        continue
                    if option.endswith(".py") and Path(option).name == option:
                        entries.add(f"@script:{option}")
                    break
        for flag, value in zip(node.elts, node.elts[1:], strict=False):
            if not (isinstance(flag, ast.Constant) and flag.value in {"-m", "-c"}):
                continue
            if isinstance(value, ast.Name) and value.id in assigned:
                value = assigned[value.id]
            code, literal = _payload_text(value)
            if flag.value == "-m":
                entries.add(code)
                continue
            found = re.findall(r"\b(?:from|import)\s+([A-Za-z_][\w.]*)", code)
            names = {name.rstrip(".") for name in found}
            entries.update(names)
            if not literal:
                # A built payload (`from ge_api.routers import {router}`) may import
                # any module under the packages it names.
                entries.update(f"{name}.*" for name in names)
    return entries


def _read(tree: str, path: str) -> str:
    """A tracked file's text, or nothing when it is still indexed after a delete."""
    try:
        return Path(tree, path).read_text(errors="ignore")
    except OSError:
        return ""


def _package(package: dict[str, str], path: str) -> str:
    """The package *path*'s relative imports resolve against."""
    dotted = package.get(path, "")
    return dotted if path.endswith("__init__.py") else dotted.rpartition(".")[0]


@functools.cache
def _launcher_reads(tree: str) -> tuple[tuple[str, frozenset[str]], ...]:
    """Each test file that starts a child Python, with the first-party files its child
    imports; coverage in the test's own process cannot see that code run."""
    modules = _module_files(tree)
    package = _package_map(tree)
    reached: dict[str, frozenset[str]] = {}
    imports: dict[str, frozenset[str]] = {}

    def closure(entries: set[str]) -> frozenset[str]:
        """Every tracked file the *entries* import, their parent packages included."""
        files: set[str] = set()
        pending = list(entries)
        while pending:
            name = pending.pop()
            if name.startswith("@script:"):
                continue
            if name.endswith(".*"):
                pending.extend(n for n in modules if n.startswith(name[:-1]))
                continue
            parts = name.split(".")
            for end in range(1, len(parts) + 1):
                for path in modules.get(".".join(parts[:end]), ()):
                    if path in files:
                        continue
                    files.add(path)
                    # Launchers share most of their closures, so each file parses once.
                    if path not in imports:
                        imports[path] = _imports_for(
                            _read(tree, path), _package(package, path)
                        )
                    pending.extend(imports[path])
        return frozenset(files)

    for test, text in _suite_texts(tree):
        if "sys.executable" in text:
            entries = _child_entries(text)
            reached[test] = closure(entries) | frozenset(
                entry for entry in entries if entry.startswith("@script:")
            )
    return tuple((test, files) for test, files in reached.items() if files)


def launchers_reading(path: str) -> list[str]:
    """Test files whose child Python processes import *path*."""
    marker = f"@script:{Path(path).name}" if path.startswith("scripts/") else None
    found = [
        reader
        for test, files in _launcher_reads(str(Path.cwd()))
        if path in files or (marker is not None and marker in files)
        for reader in (
            [test] if python_test_role(test) == "runnable" else helper_readers(test)
        )
    ]
    return list(dict.fromkeys(found))


@functools.cache
def coverage_map() -> CoverageMap | None:
    """This clone's recorded map, or `None` before one is recorded."""
    try:
        return load(map_path())
    except (OSError, subprocess.CalledProcessError):
        return None


@functools.cache
def _tests_changed_since(commit: str, tree: str) -> tuple[str, ...] | None:
    """Runnable test files that differ between *commit* and *tree*'s HEAD, or `None`
    when this clone lacks that commit."""
    try:
        names = _git_output(
            ["git", "-C", tree, "diff", "--name-only", "--diff-filter=d", "-z", commit]
        )
    except subprocess.CalledProcessError:
        return None
    paths = (os.fsdecode(name) for name in names.split(b"\0") if name)
    return tuple(path for path in paths if python_test_role(path) == "runnable")


def tests_reaching(path: str) -> list[str]:
    """The tests a changed file under tests/ reaches, or its test root when nothing
    names it (a plugin loaded by entry point, a fixture found by a glob)."""
    return helper_readers(path) or [python_test_root(path)]


def _runnable_folder(folder: Path) -> list[str]:
    """*folder* as a pytest target, or nothing when it is gone or holds no tests."""
    return [str(folder)] if root_has_runnable_tests(str(folder)) else []


def _conftest_readers(path: str) -> list[str]:
    """Select all test roots for the root conftest, else its own folder."""
    if path == "conftest.py":
        tree = Path.cwd()
        return [
            str(root.relative_to(tree))
            for root in test_roots(tree)
            if root_has_runnable_tests(str(root))
        ]
    return _runnable_folder(Path(path).parent)


def helper_readers(path: str) -> list[str]:
    """Find helper readers; the root conftest selects all runnable test roots."""
    root = python_test_root(path)
    target = Path(path)
    if target.name == "conftest.py":
        return _conftest_readers(path)
    if target.name == "__init__.py":
        needles = [target.parent.name]
    else:
        needles = [target.stem if path.endswith(".py") else target.name]
    seen: set[str] = set()
    found: list[str] = []
    while needles:
        needle = needles.pop()
        if needle in seen:
            continue
        seen.add(needle)
        named = re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)")
        for candidate in sorted(Path(root).rglob("*.py")):
            name = candidate.as_posix()
            if name == path or not named.search(_read(".", name)):
                continue
            if candidate.name == "conftest.py":
                found.extend(_runnable_folder(candidate.parent))
            elif python_test_role(name) == "runnable":
                found.append(name)
            else:
                needles.append(candidate.stem)
    return list(dict.fromkeys(found))


def recorded_readers(path: str) -> list[str]:
    """The test files the map recorded running *path*, whether or not they narrow it."""
    current = coverage_map()
    files = current.files.get(path, ()) if current is not None else ()
    return [test for test in files if Path(test).is_file()]


@functools.cache
def _import_names(tree: str) -> dict[str, frozenset[str]]:
    """Each tracked Python file under the test roots and `scripts/` with the dotted
    names it imports; a file not in the pushed tree is not there."""
    try:
        names = _git_output(["git", "-C", tree, "ls-files", "-z", "--", "*.py"])
    except subprocess.CalledProcessError:
        return {}
    package = _package_map(tree)
    return {
        path: frozenset(_imports_for(_read(tree, path), _package(package, path)))
        for path in map(os.fsdecode, filter(None, names.split(b"\0")))
        if path.startswith((*PYTHON_TEST_ROOTS, "scripts/"))
    }


@functools.cache
def _importers(tree: str) -> dict[str, frozenset[str]]:
    """Build import and explicit pytest plugin edges, including parent packages."""
    imports = _import_names(tree)
    modules = _module_files(tree)
    helpers = {
        (python_test_root(path), Path(path).stem): path
        for path in imports
        if "/tests/" in path
    }
    importers: dict[str, set[str]] = {}
    plugin_importers = _pytest_plugin_importers(tree)
    for target, paths in plugin_importers.items():
        importers.setdefault(target, set()).update(paths)
    for path, imported in imports.items():
        for name in imported:
            parts = name.split(".")
            targets = {
                target
                for end in range(1, len(parts) + 1)
                for target in modules.get(".".join(parts[:end]), ())
            }
            if helper := helpers.get((python_test_root(path), parts[0])):
                targets.add(helper)
            for target in targets - {path}:
                importers.setdefault(target, set()).add(path)
    return {path: frozenset(found) for path, found in importers.items()}


def _pytest_plugins(text: str) -> set[str]:
    """Read literal pytest plugin declarations and -p arguments."""
    if "-p" not in text and "pytest_plugins" not in text:
        return set()
    try:
        module = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    plugins = {
        value.value
        for node in ast.walk(module)
        if isinstance(node, (ast.List, ast.Tuple))
        for flag, value in zip(node.elts, node.elts[1:], strict=False)
        if isinstance(flag, ast.Constant)
        and flag.value == "-p"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, str)
    }
    plugins.update(
        value.value[2:]
        for node in ast.walk(module)
        if isinstance(node, (ast.List, ast.Tuple))
        for value in node.elts
        if isinstance(value, ast.Constant)
        and isinstance(value.value, str)
        and re.fullmatch(r"-p[^\s]+", value.value)
    )
    for node in ast.walk(module):
        declaration: ast.expr | None
        if isinstance(node, ast.Assign):
            targets, declaration = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, declaration = [node.target], node.value
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
            targets, declaration = [node.target], node.value
            if not isinstance(declaration, (ast.List, ast.Tuple)):
                continue
        else:
            continue
        if (
            not any(
                isinstance(target, ast.Name) and target.id == "pytest_plugins"
                for target in targets
            )
            or declaration is None
        ):
            continue
        if isinstance(declaration, ast.Constant) and isinstance(declaration.value, str):
            if declaration.value:
                plugins.update(declaration.value.split(","))
            continue
        values = (
            declaration.elts
            if isinstance(declaration, (ast.List, ast.Tuple))
            else [declaration]
        )
        plugins.update(
            item.value
            for item in values
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        )
    return plugins


# Plugin readers share the selector's tracked-module and import caches;
# keeping the graph together keeps selection and admission consistent.


# Pytest entry-point aliases require manual resolution, not module-name matching.
def _pytest_plugin_sources(tree: str) -> tuple[str, ...]:
    """Include tracked root pytest configuration in plugin discovery."""
    sources = list(_import_names(tree))
    if _module_present(tree, "conftest.py"):
        sources.append("conftest.py")
    try:
        tracked = _git_output(
            ["git", "-C", tree, "ls-files", "-z", "--cached", "--", "pyproject.toml"]
        )
    except subprocess.CalledProcessError:
        tracked = b""
    if tracked and Path(tree, "pyproject.toml").is_file():
        sources.append("pyproject.toml")
    return tuple(sources)


def _pytest_plugin_specs(tree: str, source: str) -> set[str]:
    """Read literal pytest plugin declarations from Python or root addopts."""
    text = _read(tree, source)
    if source != "pyproject.toml":
        return _pytest_plugins(text)
    try:
        options = (
            tomllib.loads(text)
            .get("tool", {})
            .get("pytest", {})
            .get("ini_options", {})
            .get("addopts", [])
        )
        arguments = shlex.split(options) if isinstance(options, str) else options
    except (AttributeError, ValueError):
        return set()
    if not isinstance(arguments, list) or not all(
        isinstance(arg, str) for arg in arguments
    ):
        return set()
    return _pytest_plugins(f"args = {arguments!r}")


@functools.cache
def _pytest_plugin_importers(tree: str) -> dict[str, frozenset[str]]:
    """Link explicit pytest plugin names to importable first-party modules."""
    plugins = {name: list(paths) for name, paths in _module_files(tree).items()}
    for candidate in _tracked_python_files(tree):
        if candidate.startswith("scripts/") and Path(candidate).name != "__init__.py":
            plugins.setdefault(Path(candidate).stem, []).append(candidate)
    importers: dict[str, set[str]] = {}
    for path in _pytest_plugin_sources(tree):
        for plugin in _pytest_plugin_specs(tree, path):
            parts = plugin.split(".")
            for end in range(1, len(parts) + 1):
                for target in plugins.get(".".join(parts[:end]), ()):
                    if target != path:
                        importers.setdefault(target, set()).add(path)
    return {path: frozenset(found) for path, found in importers.items()}


def _pytest_plugin_readers(path: str) -> list[str]:
    """Find explicit plugin readers even when the source file is gone."""
    tree = str(Path.cwd())
    names = set(_dotted_names(path))
    test_root = python_test_root(path) if python_test_role(path) == "runnable" else None
    if test_root:
        names.add(Path(path).stem)
    if path.startswith("scripts/") and Path(path).name != "__init__.py":
        names.add(Path(path).stem)
    readers: list[str] = []
    for source in _pytest_plugin_sources(tree):
        if test_root and (
            "/tests/" not in source or python_test_root(source) != test_root
        ):
            continue
        declared = _pytest_plugin_specs(tree, source)
        if not names.intersection(declared) and not (
            Path(path).name == "__init__.py"
            and any(
                plugin.startswith(f"{name}.") for plugin in declared for name in names
            )
        ):
            continue
        if source in {"conftest.py", "pyproject.toml"}:
            readers.extend(_conftest_readers("conftest.py"))
        elif python_test_role(source) == "runnable":
            readers.append(source)
        elif "/tests/" in source:
            readers.extend(helper_readers(source))
        else:
            readers.extend(import_readers(source))
            readers.extend(launchers_reading(source))
    return list(dict.fromkeys(readers))


def _importers_of_deleted(tree: str, path: str) -> set[str]:
    """The files still importing a module *path* deleted, by the name it had."""
    gone = _dotted_names(path)
    return {
        file
        for file, imported in _import_names(tree).items()
        for name in imported
        if any(name == old or name.startswith(f"{old}.") for old in gone)
    }


def import_readers(path: str) -> list[str]:
    """Find import and plugin readers; root conftest selects all test roots."""
    tree = str(Path.cwd())
    importers = _importers(tree)
    reached = {path}
    pending = [path]
    if not _module_present(tree, path):
        pending = sorted(_importers_of_deleted(tree, path))
        reached |= set(pending)
    while pending:
        for importer in importers.get(pending.pop(), ()):
            if importer not in reached:
                reached.add(importer)
                pending.append(importer)
    found: list[str] = []
    for file in sorted(reached):
        if python_test_role(file) == "runnable":
            found.append(file)
        elif Path(file).name == "conftest.py":
            found.extend(_conftest_readers(file))
    return list(dict.fromkeys(found))


@functools.cache
def _test_module_imports(tree: str) -> tuple[tuple[str, frozenset[str]], ...]:
    """Each test file and helper, conftests aside, with the dotted names it imports."""
    return tuple(
        (test, frozenset(_imports_for(text, "")))
        for test, text in _suite_texts(tree)
        if Path(test).name != "conftest.py"
    )


@functools.cache
def _module_importers(tree: str) -> dict[str, tuple[str, ...]]:
    """Each dotted name with the first-party source files importing it."""
    package = _package_map(tree)
    importers: dict[str, list[str]] = {}
    for path in package:
        for name in _imports_for(_read(tree, path), _package(package, path)):
            importers.setdefault(name, []).append(path)
    return {name: tuple(paths) for name, paths in importers.items()}


def _readers_by_import(path: str, current: CoverageMap) -> list[str]:
    """Test files importing *path*'s module, directly or through a helper, and the
    recorded readers of source files importing it, including package initializers."""
    tree = str(Path.cwd())
    names = {name for name, paths in _module_files(tree).items() if path in paths}
    if not names and path.endswith(".py") and not _module_present(tree, path):
        names = set(_dotted_names(path))
    initializer = Path(path).name == "__init__.py"

    def imports_module(imported: frozenset[str] | set[str]) -> bool:
        """Submodule imports also run their package's initializer."""
        return bool(names & imported) or (
            initializer
            and any(
                name.startswith(f"{package}.") for name in imported for package in names
            )
        )

    found = [
        reached
        for test, imported in _test_module_imports(tree)
        if imports_module(imported)
        for reached in (
            [test] if python_test_role(test) == "runnable" else helper_readers(test)
        )
        if Path(reached).is_file()
    ]
    importers = _module_importers(tree)
    sources = {
        source
        for name, files in importers.items()
        if imports_module({name})
        for source in files
    }
    narrowed = found or any(
        Path(test).is_file()
        for source in sources
        for test in current.files.get(source, ())
    )
    pending = [] if narrowed else list(sources)
    production = _package_map(tree)
    reverse = _importers(tree) if pending else {}
    while pending:
        for source in reverse.get(pending.pop(), ()):
            if source in production and source not in sources:
                sources.add(source)
                pending.append(source)
    found.extend(
        test
        for source in sorted(sources)
        for test in current.files.get(source, ())
        if Path(test).is_file()
    )
    return list(dict.fromkeys(found))


def _mapped_source_readers(path: str) -> list[str]:
    """Recorded or static source links, before newer tests expand the selection."""
    # Static imports and named paths are dependency candidates, not execution proof.
    # Only coverage-map entries record execution; admission does not attest it.
    current = coverage_map()
    if current is None:
        return []
    # Recorded readers intentionally stay narrower than all imports;
    # unchanged helper imports elsewhere do not override the chosen map policy.
    return (
        recorded_readers(path)
        or _readers_by_import(path, current)
        or import_readers(path)
    )


def mapped_readers(
    path: str, *, reader_lookup: Callable[[str], list[str]] | None = None
) -> list[str] | None:
    """The test files the map says ran *path* (none when no test did) and any test in
    their suites changed since; `None`, its owning suite, when there is no map."""
    current = coverage_map()
    if current is None:
        return None
    changed = _tests_changed_since(current.commit, str(Path.cwd()))
    if changed is None:
        return None
    # Whatever changed in the file, its readers run, as testmon does: a test that only
    # reads a constant at import is missed here and reported by the next recording.
    # Review (#1297): the principal chose this over the owning-suite fallback, which
    # ran on most pushes and made a small PR run thousands of tests.
    # A module of models or constants has no function for the map to credit, so its
    # readers come through imports; 131 of 787 source files had no other (2026-10-30).
    readers = (reader_lookup or _mapped_source_readers)(path)
    roots = {python_test_root(test) for test in readers} | {python_surface(path)}
    newer = [test for test in changed if python_test_root(test) in roots]
    # The map is only as new as its last recording, so a newer test elsewhere that
    # imports the file runs too.
    if elsewhere := {test for test in changed if test not in newer}:
        reached = import_readers(path)
        newer += [
            test
            for test in sorted(elsewhere)
            if any(Path(test).is_relative_to(reader) for reader in reached)
        ]
    return list(dict.fromkeys([*readers, *newer]))


def _run_shared_contracts(completion: Path | None = None) -> None:
    """Supplement older Makefiles, sharing only this invocation's guard completion."""
    local = Path("Makefile")
    if SHARED_MAKEFILE.is_file() and (
        not local.is_file() or local.read_bytes() != SHARED_MAKEFILE.read_bytes()
    ):
        run(
            ["make", "-f", str(SHARED_MAKEFILE), "contracts"]
            + ([f"{TEMP_GUARD_DONE}={completion}"] if completion is not None else [])
        )


# A generator's output tree and the test that rebuilds it and compares; a file under the
# tree is owned by that test, since no test names a generated file. The next is a row.
GENERATED_TREES = {
    "packages/plugins/run-analysis/evals/tasks/": (
        "packages/plugins/run-analysis/tests/test_eval_generator.py"
    ),
}


def _generator_owners(path: str) -> list[str]:
    """The existing test that rebuilds the generated tree holding *path*, if any."""
    return [
        test
        for tree, test in GENERATED_TREES.items()
        if path.startswith(tree) and Path(test).is_file()
    ]


def _shared_guard_readers(path: str) -> list[str]:
    """Select existing generic guards whose declared input patterns cover a path."""
    return [
        guard
        for guard, patterns in SHARED_GUARD_INPUTS.items()
        if Path(guard).is_file()
        and any(
            fnmatchcase(path if "/" in pattern else Path(path).name, pattern)
            for pattern in patterns
        )
    ]


# Self-contained JavaScript packages outside web/: a path prefix and the commands, run
# from the repository root, that check everything under it. The next one is a row.
NODE_PACKAGES: dict[str, tuple[tuple[str, ...], ...]] = {
    "landing/": (
        ("pnpm", "--dir", "landing", "install", "--frozen-lockfile"),
        ("pnpm", "--dir", "landing", "run", "check"),
        ("pnpm", "--dir", "landing", "test"),
    ),
    "services/zero/": (
        ("npm", "--prefix", "services/zero", "ci", "--ignore-scripts"),
        ("npm", "--prefix", "services/zero", "run", "type-check"),
        (
            "uv",
            "run",
            "python",
            "scripts/suite_lock.py",
            "--",
            "uv",
            "run",
            "python",
            "scripts/run_zero_tests.py",
        ),
    ),
}


# Files outside a package's prefix that its checks read: the landing favicon is
# generated from the app's brand mark.
NODE_PACKAGE_INPUTS: dict[str, tuple[str, ...]] = {
    "landing/": ("web/src/components/brand-mark.tsx",),
}


def node_packages(paths: list[str]) -> list[str]:
    """The NODE_PACKAGES prefixes that own, or read, one of the changed paths."""
    return [
        prefix
        for prefix in NODE_PACKAGES
        if any(
            p.startswith(prefix) or p in NODE_PACKAGE_INPUTS.get(prefix, ())
            for p in paths
        )
    ]


def run_node_packages(paths: list[str]) -> None:
    """Install each touched package's lockfile, then run its checks.

    Always installs: an existing node_modules may predate the lockfile being checked."""
    for prefix in node_packages(paths):
        for command in NODE_PACKAGES[prefix]:
            run(list(command))


def touched_surfaces(
    paths: list[str], *, changes: tuple[tuple[str, ...], ...] = ()
) -> tuple[list[str], bool, list[str]]:
    """Select affected surfaces within one lazy persistent import-cache scope."""
    with ImportCache(
        lambda: map_path().with_name("ge-import-cache.json"),
        lambda: Path(__file__).read_bytes(),
    ):
        return (
            _touched_surfaces(paths, changes=changes)
            if changes
            else _touched_surfaces(paths)
        )


def _touched_surfaces(
    paths: list[str], *, changes: tuple[tuple[str, ...], ...] = ()
) -> tuple[list[str], bool, list[str]]:
    """Select owning application suites and individual shared-file readers."""

    @functools.cache
    def confirmed_readers(path: str) -> list[str]:
        """Discover a source's readers once for this selection only."""
        return _mapped_source_readers(path)

    @functools.cache
    def plugin_readers(path: str) -> list[str]:
        """Discover explicit plugin readers for present or removed modules."""
        if path.endswith(".py") and (
            path in _pytest_plugin_importers(str(Path.cwd()))
            or not _module_present(str(Path.cwd()), path)
        ):
            return _pytest_plugin_readers(path)
        return []

    @functools.cache
    def admitted_readers(path: str) -> list[str]:
        """Use the same concrete reader evidence for source and rename admission."""
        return list(
            dict.fromkeys(
                [
                    *_suites_naming(path),
                    *launchers_reading(path),
                    *plugin_readers(path),
                    *_generator_owners(path),
                    *confirmed_readers(path),
                ]
            )
        )

    python_roots: list[str] = []
    web = False
    unknown: list[str] = []
    for path in paths:
        if test_kind(path) is not None or _is_okf_note(path):
            continue
        if Path(path).name in PYTHON_LINT_CONFIGS:
            continue
        if path.startswith("docs/"):
            python_roots.append("cli/tests/test_repo_tooling.py")
        guards = _shared_guard_readers(path)
        python_roots.extend(guards)
        owners = _generator_owners(path)
        python_roots.extend(owners)
        if path.endswith(".md"):
            # The temp-folder guard in cli/tests reads a doc's code blocks; a doc in
            # a folder also runs the suites that name its path.
            python_roots.append(TEMP_GUARD)
            if "/" in path:
                python_roots.extend(_suites_naming(path))
            if path.startswith("packages/plugins/"):
                # A plugin's prompts are Markdown; its suite checks the evals that
                # bake them in.
                python_roots.append(python_surface(path) or "cli/tests")
            continue
        if path in {*PYTHON_RUNTIME_INPUTS, "conftest.py"}:
            python_roots.extend(_suites_naming(path))
        elif path.startswith("web/"):
            web = True
            if not path.startswith("web/src/"):
                # Web tooling outside the app's source is read by the temp-folder guard.
                python_roots.append(TEMP_GUARD)
            python_roots.extend(_suites_naming(path))
        elif path in {"Makefile", "mise.toml"} or path.startswith(
            (".githooks/", ".github/", "scripts/", "okf/", "images/", "docs/")
        ):
            python_roots.append(TEMP_GUARD)
            if path.startswith("okf/"):
                python_roots.append("packages/ge-okf/tests")
            readers = _suites_naming(path)
            if path.endswith(".py"):
                readers += launchers_reading(path) + confirmed_readers(path)
                plugin = path in _pytest_plugin_importers(str(Path.cwd()))
                if coverage_map() is None or plugin:
                    readers += import_readers(path)
                if plugin or (
                    path.startswith("scripts/")
                    and not _module_present(str(Path.cwd()), path)
                ):
                    readers += _pytest_plugin_readers(path)
            python_roots.extend(readers or ["cli/tests"])
        elif path.startswith(tuple(NODE_PACKAGES)):
            python_roots.extend(_suites_naming(path))
        elif path.startswith("infra/"):
            # infra/litellm/*.py has no suite of its own, so `lint` covers it; a guard
            # that scans infra/ names the folder rather than the file. Review (#1297):
            # the temp-folder guard needs no entry here, as `production_gate` selects
            # `contracts-temp`, which runs it, for every infra path.
            python_roots.extend(_suites_naming(path))
            python_roots.extend(_folder_readers(path))
        elif path.startswith("ramp-up/public/media/"):
            # The tour's capture scripts run by hand with no suite of their own, so
            # `lint` covers them; a test naming one still runs.
            python_roots.extend(_suites_naming(path))
        elif "/tests/" in path and path.startswith(PYTHON_TEST_ROOTS):
            python_roots.extend(tests_reaching(path))
        elif root := python_surface(path):
            # A file deleted or edited here may be read by a test in another package.
            named = _suites_naming(path)
            launchers = launchers_reading(path)
            python_roots.extend(named)
            python_roots.extend(launchers)
            python_roots.extend(plugin_readers(path))
            mapped = mapped_readers(path, reader_lookup=confirmed_readers)
            if mapped is None:
                # With no map, the owning suite and every test whose imports reach the
                # file run; a computed loader no import scan sees stays in the suite.
                mapped = [*import_readers(path), *recorded_readers(path), root]
            elif not admitted_readers(path):
                unknown.append(path)
            python_roots.extend(mapped)
        else:
            unknown.append(path)
    renamed = {
        change[1]
        for change in changes
        if change[0].startswith("R")
        and len(change) == 3
        and change[1] in unknown
        and all(
            path in paths and path.endswith(".py") and test_kind(path) is None
            for path in change[1:]
        )
        and python_surface(change[1])
        and not change[2].startswith("docs/")
        and not _module_present(str(Path.cwd()), change[1])
        and _module_present(str(Path.cwd()), change[2])
        and change[2] not in unknown
        and admitted_readers(change[2])
    }
    return (
        list(dict.fromkeys(python_roots)),
        web,
        [path for path in unknown if path not in renamed],
    )


def coverage_map_note(paths: list[str]) -> str | None:
    """Which map chose the tests for changed source files, and which it could not."""
    sources = [
        path
        for path in paths
        if test_kind(path) is None
        and not path.endswith(".md")
        and not path.startswith("infra/")
        and python_surface(path)
    ]
    if not sources:
        return None
    current = coverage_map()
    if current is None:
        return (
            "no coverage map recorded (`make coverage-map` records one); source "
            "files select their owning suite and every test whose imports reach them"
        )
    note = f"coverage map {current.commit[:9]} recorded {current.recorded}"
    with contextlib.suppress(ValueError):
        age = datetime.now(UTC) - datetime.fromisoformat(current.recorded)
        note += (
            f" ({age.days} days old)"
            if age.days
            else f" ({age.seconds // 3600} hours old)"
        )
    if unmapped := [path for path in sources if path not in current.files]:
        note += f"; no recorded test ran {unmapped!r}, so tests naming them run"
    return note


def red_tests_note() -> str | None:
    """The tests the last recording saw fail, naming the newly red ones, since a test
    the narrow selection skips is caught there."""
    try:
        failures = load_failures(map_path())
    except (OSError, subprocess.CalledProcessError):
        return None
    if not failures or not failures["failed"]:
        return None
    note = f"main at {failures['commit'][:9]} fails {len(failures['failed'])} tests"
    if not failures["previous"]:
        note += "; no earlier list to compare"
    elif failures["new"]:
        note += f"; {len(failures['new'])} newly red since "
        note += f"{failures['previous'][:9]}: {', '.join(failures['new'])}"
    return note


def test_label(paths: list[str]) -> str:
    python_count = sum(test_kind(path) == "python" for path in paths)
    web_count = sum(test_kind(path) == "web" for path in paths)
    labels = []
    if python_count:
        labels.append(f"{python_count} touched Python test files")
    if web_count:
        labels.append(f"{web_count} touched web test files")
    return " + ".join(labels)


def use_gate_temp_dir() -> Path:
    """Point this run and everything it starts (suites, contracts, linters) at the
    gate's own temp folder, never the OS one, and return it."""
    scratch = Path(make_gate_temp_dir())
    os.environ["TMPDIR"] = str(scratch)
    return scratch


def link_zero_packages() -> None:
    """Link the packages the Zero sources the web imports need to web's copies, through
    this hook's Makefile, which an older pushed tree's may lack."""
    run(["make", "-f", str(SHARED_MAKEFILE), "services/zero/node_modules"])


def ensure_web_dependencies() -> None:
    """Install web's packages when missing, and link Zero's to them."""
    if not Path("web/node_modules").is_dir():
        run(["pnpm", "--dir", "web", "install", "--frozen-lockfile"])
    link_zero_packages()


def _tree_is_represented(sha: str) -> bool:
    head = _git_output(["git", "rev-parse", "HEAD"]).decode().strip()
    if head != sha:
        return False
    status = _git_output(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    )
    return not status


@contextmanager
def _pushed_tree(sha: str) -> Iterator[Path]:
    if _tree_is_represented(sha):
        yield Path.cwd()
        return
    scratch = use_gate_temp_dir()
    with tempfile.TemporaryDirectory(prefix="ge-prepush-tree-", dir=scratch) as parent:
        tree = Path(parent) / "tree"
        run(["git", "worktree", "add", "--detach", "--quiet", str(tree), sha])
        try:
            yield tree
        finally:
            run(["git", "worktree", "remove", "--force", str(tree)])


@contextmanager
def _working_directory(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def execute(
    paths: list[str],
    *,
    python_roots: list[str] | None = None,
    full_web: bool = False,
    lint_python: bool = True,
    lint_web: bool = True,
    excluded_python: list[str] | None = None,
) -> None:
    """Run selected tests, omitting only checks completed earlier in this gate."""
    python_roots = python_roots or []
    python_files = [path for path in paths if test_kind(path) == "python"]
    python_paths = existing(python_files)
    web_paths = existing([path for path in paths if test_kind(path) == "web"])
    if web_paths or full_web:
        ensure_web_dependencies()
    if python_paths and lint_python:
        run(["uv", "run", "ruff", "check", "--", *python_paths])
        run(["uv", "run", "ruff", "format", "--check", "--", *python_paths])
    support_roots = list(
        dict.fromkeys(
            target
            for path in python_files
            if python_test_role(path) == "support"
            and Path(python_test_root(path)).is_dir()
            and root_has_runnable_tests(python_test_root(path))
            for target in tests_reaching(path)
        )
    )
    plugin_roots = [
        target
        for path in python_files
        if python_test_role(path) == "runnable"
        for target in _pytest_plugin_readers(path)
    ]
    runnable_paths = [
        path
        for path in python_paths
        if python_test_role(path) == "runnable"
        and not any(Path(path).is_relative_to(root) for root in support_roots)
    ]
    candidates = list(
        dict.fromkeys([*python_roots, *support_roots, *plugin_roots, *runnable_paths])
    )
    pytest_targets = [
        path
        for path in candidates
        if not any(
            path != root and Path(path).is_relative_to(root) for root in candidates
        )
    ]
    if excluded_python:
        excluded = {Path(path).resolve() for path in excluded_python}
        pytest_targets = list(
            dict.fromkeys(
                file
                for target in pytest_targets
                for file in test_files(target)
                if Path(file).resolve() not in excluded
            )
        )
    if pytest_targets:
        # The hook's own runner and lock, so an older pushed tree gets the same bounds;
        # the clone lock goes with it, so the runner can yield it between chunks.
        clone_args, clone_fds = clone_handoff()
        run(
            [
                *(
                    "uv",
                    "run",
                    "python",
                    str(TOOLING / "lanes/bounded_suite.py"),
                    "gate",
                    "--suite-lock",
                ),
                *clone_args,
                *pytest_targets,
            ],
            **({"pass_fds": clone_fds} if clone_fds else {}),
        )
    if full_web:
        run(["pnpm", "--dir", "web", "exec", "vitest", "run"])
    elif web_paths:
        relative_web_paths = [path.removeprefix("web/") for path in web_paths]
        if lint_web:
            run(["pnpm", "--dir", "web", "exec", "eslint", "--", *relative_web_paths])
        run(["pnpm", "--dir", "web", "exec", "vitest", "run", *relative_web_paths])


def execute_gate(
    paths: list[str], *, changes: tuple[tuple[str, ...], ...] = ()
) -> None:
    """Run affected contracts, language checks and behavioral tests for one tree."""
    roots, web, unknown = (
        touched_surfaces(paths, changes=changes) if changes else touched_surfaces(paths)
    )
    unmapped_code = [path for path in unknown if Path(path).suffix in CODE_SUFFIXES]
    # Scoped-only verification was explicitly requested with the display-read work.
    # Keep unknown code fail-closed until its owning surface is registered.
    if unmapped_code:
        raise ValueError(
            f"pre-push: unmapped code {unmapped_code!r}; add an owning test surface "
            "or a test importing or reading the source before pushing; "
            "repository-wide test suites are disabled"
        )
    targets, label = production_gate(paths)
    # Local make must succeed before shared contracts supplement it, as on main.
    # This fallback supports older Makefiles, not trees missing their build file;
    # substituting the hook tree's Makefile would expand that existing contract.
    local_makefile = Path("Makefile")
    makefile_text = local_makefile.read_text() if local_makefile.is_file() else None
    if makefile_text is not None and any(
        target.startswith("contracts-")
        and not re.search(rf"^{re.escape(target)}:", makefile_text, re.MULTILINE)
        for target in targets.split()
    ):
        targets = " ".join(
            [
                "contracts",
                *(
                    target
                    for target in targets.split()
                    if not target.startswith("contracts")
                ),
            ]
        )
        print(
            "pre-push: older Makefile lacks scoped contracts; retaining full contracts",
            flush=True,
        )
    completed_python: list[str] = []
    if targets:
        print(f"pre-push: running {label} (make {targets})", flush=True)
        # `tsc` reads Zero's sources; a lint-web that makes no link gets the hook's.
        owns_link = makefile_text is not None and re.search(
            r"^lint-web:.*services/zero/node_modules", makefile_text, re.MULTILINE
        )
        if {"lint", "lint-web"}.intersection(targets.split()) and not owns_link:
            link_zero_packages()
        if any(target.startswith("contracts") for target in targets.split()):
            with tempfile.TemporaryDirectory(
                prefix="ge-prepush-contracts-", dir=make_gate_temp_dir()
            ) as scratch:
                completion = Path(scratch) / "temp-guard-passed"
                run(["make", *targets.split(), f"{TEMP_GUARD_DONE}={completion}"])
                _run_shared_contracts(completion)
                if completion.is_file():
                    completed_python.append(TEMP_GUARD)
        else:
            run(["make", *targets.split()])
    if unknown:
        print(f"pre-push: no test surface for {unknown!r}", flush=True)
    if roots or web:
        surfaces = ", ".join(roots + (["web"] if web else []))
        print(
            f"pre-push: testing PR surfaces: {surfaces}",
            flush=True,
        )
    if note := coverage_map_note(paths):
        print(f"pre-push: {note}", flush=True)
    if note := red_tests_note():
        print(f"pre-push: {note}", flush=True)
    if label := test_label(paths):
        print(f"pre-push: running {label}", flush=True)
    static_targets = targets.split()
    execute(
        paths,
        python_roots=roots,
        full_web=web,
        lint_python=not {"lint", "lint-py"}.intersection(static_targets),
        lint_web=not {"lint", "lint-web"}.intersection(static_targets),
        excluded_python=completed_python,
    )
    run_node_packages(paths)


def execute_groups(
    paths: list[str],
    groups: list[PushedGroup] | list[tuple[str, list[str]]],
    *,
    gate: bool = False,
) -> None:
    """Execute each revision with only the change identities collected for its tree."""

    def execute_current(
        current: list[str], changes: tuple[tuple[str, ...], ...] = ()
    ) -> None:
        """Keep legacy calls unchanged when no structured provenance is available."""
        if gate:
            execute_gate(current, changes=changes) if changes else execute_gate(current)
        else:
            execute(current)

    if not groups:
        execute_current(paths)
        return
    for group in groups:
        if isinstance(group, tuple):
            group = PushedGroup(*group)
        if not group.paths:
            continue
        with _pushed_tree(group.sha) as tree, _working_directory(tree):
            renames = tuple(
                change for change in group.changes if change[0].startswith("R")
            )
            execute_current(group.paths, renames)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--classify", action="store_true")
    parser.add_argument("--collect", nargs=2, metavar=("REMOTE", "UPDATES_FILE"))
    parser.add_argument("--gate-label", action="store_true")
    parser.add_argument("--gate-targets", action="store_true")
    parser.add_argument("--has-paths", action="store_true")
    parser.add_argument("--label", action="store_true")
    parser.add_argument("--production", action="store_true")
    parser.add_argument("--run-gate", action="store_true")
    parser.add_argument("paths_file", type=Path)
    args = parser.parse_args()
    if args.collect:
        remote_name, updates_file = args.collect
        return collect_paths(remote_name, Path(updates_file), args.paths_file)
    paths, groups = read_manifest(args.paths_file)
    if args.has_paths:
        return 0 if paths else 1
    if args.label:
        print(test_label(paths))
        return 0
    if args.gate_targets or args.gate_label:
        targets, label = production_gate(paths)
        print(label if args.gate_label else targets)
        return 0
    if args.production:
        for path in paths:
            if test_kind(path) is None:
                print(path)
        return 0
    if args.run_gate:
        args.paths_file.unlink(missing_ok=True)
        use_gate_temp_dir()
        execute_groups(paths, groups, gate=True)
        return 0
    if not paths or any(test_kind(path) is None for path in paths):
        return 1
    if not args.classify:
        use_gate_temp_dir()
        execute_groups(paths, groups)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
