#!/usr/bin/env python3
"""Classify and run only test files touched by a push."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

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


def read_paths(path_file: Path) -> list[str]:
    paths = json.loads(path_file.read_text(encoding="utf-8"))
    return list(dict.fromkeys(path for path in paths if isinstance(path, str) and path))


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


def unsupported_paths(paths: list[str]) -> list[str]:
    return [path for path in paths if test_kind(path) == "unsupported_playwright"]


def report_unsupported(paths: list[str]) -> int:
    unsupported = unsupported_paths(paths)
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
    paths_file.write_text("[]\n", encoding="utf-8")
    updates = updates_file.read_text(encoding="utf-8").splitlines()
    if not updates:
        return 1
    changed: list[str] = []
    try:
        for update in updates:
            _local_ref, local_sha, _remote_ref, remote_sha = update.split()
            if local_sha == ZERO_SHA:
                continue
            base = (
                _remote_base(remote_name, local_sha)
                if remote_sha == ZERO_SHA
                else remote_sha
            )
            changed.extend(_diff_paths(base, local_sha))
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError):
        return 1
    application_paths = list(
        dict.fromkeys(path for path in changed if not _is_metadata(path))
    )
    paths_file.write_text(json.dumps(application_paths) + "\n", encoding="utf-8")
    return 0


def production_gate(paths: list[str]) -> tuple[str, str]:
    production = [path for path in paths if test_kind(path) is None]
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
        ".githooks/",
    )
    if any(path.startswith("packages/ge-core/") for path in production) and all(
        path.startswith(allowed_core) for path in production
    ):
        return "contracts check-py", "full Python"
    allowed_focused = (*allowed_core[:4], *allowed_core[5:], "web/")
    if any(path.startswith("packages/ge-core/") for path in production) or not all(
        path.startswith(allowed_focused) for path in production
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
    if any(path.startswith(("cli/", ".githooks/")) for path in production):
        targets.append("test-cli")
        label = (
            "repository tooling"
            if any(path.startswith(".githooks/") for path in production)
            else "CLI"
        )
    if any(path.startswith("packages/ge-criteria/") for path in production):
        targets.append("test-criteria")
        label = "criteria"
    if any(path.startswith("packages/ge-adapter-apex/") for path in production):
        targets.append("test-adapter-apex")
        label = "APEX adapter"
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
    paths = read_paths(args.paths_file)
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
        return report_unsupported(paths)
    if args.production:
        for path in paths:
            if test_kind(path) is None:
                print(path)
        return 0
    if not paths or any(test_kind(path) is None for path in paths):
        return 1
    if not args.classify:
        if unsupported_status := report_unsupported(paths):
            return unsupported_status
        execute(paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
