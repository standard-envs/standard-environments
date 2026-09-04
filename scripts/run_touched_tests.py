#!/usr/bin/env python3
"""Classify and run only test files touched by a push."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PYTHON_TEST_ROOTS = (
    "packages/",
    "services/",
    "cli/",
)
WEB_SOURCE_TEST_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
)
API_PLAYWRIGHT_TESTS = frozenset(
    {
        "web/e2e/api-harness.spec.ts",
        "web/e2e/fork-authoring.spec.ts",
    }
)
ZERO_SHA = "0" * 40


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
    if path in API_PLAYWRIGHT_TESTS:
        return "playwright_api"
    if path.startswith("web/e2e/") and path.endswith(".spec.ts"):
        return "playwright"
    if path.startswith("web/") and ".spec." in Path(path).name:
        return "unsupported_playwright"
    return None


def read_manifest(path_file: Path) -> tuple[list[str], list[tuple[str, list[str]]]]:
    payload: Any = json.loads(path_file.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        paths = list(
            dict.fromkeys(path for path in payload if isinstance(path, str) and path)
        )
        return paths, []
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("unsupported touched-test manifest")
    grouped: dict[str, list[str]] = {}
    for raw_group in payload.get("groups", []):
        if not isinstance(raw_group, dict) or not isinstance(raw_group.get("sha"), str):
            raise ValueError("invalid touched-test manifest group")
        sha = raw_group["sha"]
        raw_paths = raw_group.get("paths", [])
        if not isinstance(raw_paths, list):
            raise ValueError("invalid touched-test path group")
        paths = [path for path in raw_paths if isinstance(path, str) and path]
        grouped.setdefault(sha, []).extend(paths)
    groups = [(sha, list(dict.fromkeys(paths))) for sha, paths in grouped.items()]
    paths = list(dict.fromkeys(path for _sha, group in groups for path in group))
    return paths, groups


def existing(paths: list[str]) -> list[str]:
    return [path for path in paths if Path(path).is_file()]


def run(command: list[str]) -> None:
    subprocess.run(command, check=True)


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


def _path_exists_at_sha(sha: str, path: str) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{sha}:{path}"],
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def unsupported_paths(
    paths: list[str], groups: list[tuple[str, list[str]]]
) -> list[str]:
    if not groups:
        return [
            path
            for path in paths
            if Path(path).is_file() and test_kind(path) == "unsupported_playwright"
        ]
    return list(
        dict.fromkeys(
            path
            for sha, group in groups
            for path in group
            if test_kind(path) == "unsupported_playwright"
            and _path_exists_at_sha(sha, path)
        )
    )


def report_unsupported(paths: list[str], groups: list[tuple[str, list[str]]]) -> int:
    unsupported = unsupported_paths(paths, groups)
    if not unsupported:
        return 0
    print(
        f"unsupported Playwright test path: {', '.join(unsupported)}",
        file=sys.stderr,
    )
    return 2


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


def _diff_paths(base: str, head: str) -> list[str]:
    payload = _git_output(
        ["git", "diff", "--name-status", "-z", "--find-renames", base, head]
    )
    fields = payload.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    paths: list[str] = []
    index = 0
    while index < len(fields):
        status = fields[index].decode("ascii")
        index += 1
        path_count = 2 if status.startswith(("R", "C")) else 1
        if index + path_count > len(fields):
            raise RuntimeError("truncated NUL-delimited git diff")
        paths.extend(os.fsdecode(path) for path in fields[index : index + path_count])
        index += path_count
    return paths


def _is_metadata(path: str) -> bool:
    return (
        path in {".gitignore", ".gitattributes"}
        or path.endswith(".md")
        or path.startswith("docs/")
    )


def collect_paths(remote_name: str, updates_file: Path, paths_file: Path) -> int:
    paths_file.write_text('{"version": 1, "groups": []}\n', encoding="utf-8")
    updates = updates_file.read_text(encoding="utf-8").splitlines()
    if not updates:
        return 1
    grouped: dict[str, list[str]] = {}
    try:
        for update in updates:
            _local_ref, local_sha, _remote_ref, remote_sha = update.split()
            if local_sha == ZERO_SHA:
                continue
            if len(local_sha) != 40 or any(
                character not in "0123456789abcdef" for character in local_sha
            ):
                raise ValueError("invalid local object id")
            base = (
                _remote_base(remote_name, local_sha)
                if remote_sha == ZERO_SHA
                else remote_sha
            )
            changed = [
                path for path in _diff_paths(base, local_sha) if not _is_metadata(path)
            ]
            grouped.setdefault(local_sha, []).extend(changed)
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError):
        return 1
    groups = [
        {"sha": sha, "paths": list(dict.fromkeys(paths))}
        for sha, paths in grouped.items()
    ]
    paths_file.write_text(
        json.dumps({"version": 1, "groups": groups}) + "\n", encoding="utf-8"
    )
    return 0


def production_gate(paths: list[str]) -> tuple[str, str]:
    production = [path for path in paths if test_kind(path) is None]
    gate_tooling = (".githooks/", ".github/workflows/")
    gate_scripts = {"scripts/run_touched_tests.py"}
    if production and all(path.startswith("web/") for path in production):
        return "lint-web test-web", "web verification"
    allowed_core = (
        "services/api/",
        "services/worker/",
        "services/orchestrator/",
        "cli/",
        "packages/ge-core/",
        "packages/ge-criteria/",
        "packages/ge-adapter-apex/",
        "packages/ge-okf/",
        "okf/",
        *gate_tooling,
    )
    if any(path.startswith("packages/ge-core/") for path in production) and all(
        path.startswith(allowed_core) for path in production
    ):
        return "contracts check-py", "full Python"
    allowed_focused = (
        *allowed_core[:4],
        *allowed_core[5:],
        "web/",
    )
    if any(path.startswith("packages/ge-core/") for path in production) or not all(
        path.startswith(allowed_focused) or path in gate_scripts for path in production
    ):
        return "contracts check", "full Python + web"
    targets = ["contracts", "lint-py", "type-py"]
    label = ""
    if any(path.startswith("services/api/") for path in production):
        targets.extend(("test-api", "test-worker", "test-orchestrator"))
        label = "API + worker + orchestrator"
    else:
        if any(path.startswith("services/worker/") for path in production):
            targets.append("test-worker")
            label = "worker"
        if any(path.startswith("services/orchestrator/") for path in production):
            targets.append("test-orchestrator")
            label = "orchestrator"
    if any(
        path.startswith(("cli/", *gate_tooling)) or path in gate_scripts
        for path in production
    ):
        targets.append("test-cli")
        label = (
            "repository tooling"
            if any(
                path.startswith(gate_tooling) or path in gate_scripts
                for path in production
            )
            else "CLI"
        )
    if any(path.startswith("packages/ge-criteria/") for path in production):
        targets.append("test-criteria")
        label = "criteria"
    if any(path.startswith("packages/ge-adapter-apex/") for path in production):
        targets.append("test-adapter-apex")
        label = "APEX adapter"
    has_okf = any(path.startswith(("packages/ge-okf/", "okf/")) for path in production)
    has_gate_tooling = any(path.startswith(gate_tooling) for path in production)
    if has_okf:
        targets.append("test-okf")
        label = "OKF + repository tooling" if has_gate_tooling else "OKF"
    has_web = any(path.startswith("web/") for path in production)
    if has_web:
        targets.extend(("lint-web", "test-web"))
    gate_label = (
        f"{label} Python + web test" if has_web and label else f"{label} Python test"
    )
    return " ".join(targets), gate_label


def test_label(paths: list[str]) -> str:
    python_count = sum(test_kind(path) == "python" for path in paths)
    web_count = sum(test_kind(path) == "web" for path in paths)
    playwright_count = sum(
        test_kind(path) in {"playwright", "playwright_api", "unsupported_playwright"}
        for path in paths
    )
    labels = []
    if python_count:
        labels.append(f"{python_count} touched Python test files")
    if web_count:
        labels.append(f"{web_count} touched web test files")
    if playwright_count:
        labels.append(f"{playwright_count} touched Playwright files")
    return " + ".join(labels)


def ensure_web_dependencies() -> None:
    if not Path("web/node_modules").is_dir():
        run(["pnpm", "--dir", "web", "install", "--frozen-lockfile"])


def ensure_playwright_browser() -> None:
    run(["pnpm", "--dir", "web", "exec", "playwright", "install", "chromium"])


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
    with tempfile.TemporaryDirectory(prefix="ge-prepush-tree-") as parent:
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


def execute(paths: list[str]) -> None:
    python_files = [path for path in paths if test_kind(path) == "python"]
    python_paths = existing(python_files)
    web_paths = existing([path for path in paths if test_kind(path) == "web"])
    playwright_paths = existing(
        [path for path in paths if test_kind(path) == "playwright"]
    )
    api_playwright_paths = existing(
        [path for path in paths if test_kind(path) == "playwright_api"]
    )
    if web_paths or playwright_paths or api_playwright_paths:
        ensure_web_dependencies()
    if playwright_paths or api_playwright_paths:
        ensure_playwright_browser()
    if python_paths:
        run(["uv", "run", "ruff", "check", "--", *python_paths])
        run(["uv", "run", "ruff", "format", "--check", "--", *python_paths])
    support_roots = list(
        dict.fromkeys(
            python_test_root(path)
            for path in python_files
            if python_test_role(path) == "support"
            and Path(python_test_root(path)).is_dir()
            and root_has_runnable_tests(python_test_root(path))
        )
    )
    runnable_paths = [
        path
        for path in python_paths
        if python_test_role(path) == "runnable"
        and python_test_root(path) not in support_roots
    ]
    pytest_targets = [*support_roots, *runnable_paths]
    if pytest_targets:
        run(
            [
                "uv",
                "run",
                "python",
                "scripts/suite_lock.py",
                "--",
                "uv",
                "run",
                "pytest",
                *pytest_targets,
                "-q",
            ]
        )
    if web_paths:
        relative_web_paths = [path.removeprefix("web/") for path in web_paths]
        run(["pnpm", "--dir", "web", "exec", "eslint", "--", *relative_web_paths])
        run(["pnpm", "--dir", "web", "exec", "vitest", "run", *relative_web_paths])
    if playwright_paths:
        relative_paths = [path.removeprefix("web/") for path in playwright_paths]
        run(["pnpm", "--dir", "web", "exec", "eslint", "--", *relative_paths])
        run(
            [
                "pnpm",
                "--dir",
                "web",
                "exec",
                "playwright",
                "test",
                *relative_paths,
                "--config",
                "playwright.config.ts",
                "--project",
                "chromium",
            ]
        )
    if api_playwright_paths:
        relative_paths = [path.removeprefix("web/") for path in api_playwright_paths]
        run(["pnpm", "--dir", "web", "exec", "eslint", "--", *relative_paths])
        run(
            [
                "uv",
                "run",
                "python",
                "services/api/tests/p1_109_playwright.py",
                *relative_paths,
            ]
        )


def execute_groups(paths: list[str], groups: list[tuple[str, list[str]]]) -> None:
    if not groups:
        execute(paths)
        return
    for sha, group_paths in groups:
        if not group_paths:
            continue
        with _pushed_tree(sha) as tree, _working_directory(tree):
            execute(group_paths)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--classify", action="store_true")
    parser.add_argument("--collect", nargs=2, metavar=("REMOTE", "UPDATES_FILE"))
    parser.add_argument("--gate-label", action="store_true")
    parser.add_argument("--gate-targets", action="store_true")
    parser.add_argument("--has-paths", action="store_true")
    parser.add_argument("--label", action="store_true")
    parser.add_argument("--production", action="store_true")
    parser.add_argument("--validate", action="store_true")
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
    if args.validate:
        return report_unsupported(paths, groups)
    if args.production:
        for path in paths:
            if test_kind(path) is None:
                print(path)
        return 0
    if not paths or any(test_kind(path) is None for path in paths):
        return 1
    if not args.classify:
        if unsupported_status := report_unsupported(paths, groups):
            return unsupported_status
        execute_groups(paths, groups)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
