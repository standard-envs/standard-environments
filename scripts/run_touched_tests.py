#!/usr/bin/env python3
"""Verify touched PR surfaces and tests from each exact pushed revision."""

from __future__ import annotations

import argparse
import ast
import contextlib
import functools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.run_touched_tests` it is not.
try:
    import repo_scans
    import surface_map
    from compile_graph import compile_graph, reached, reads_graph
    from gate_temp import (
        GATE_ROOT_ENV,
        child_start,
        deliver_held_stops,
        forget_child_in_scopes,
        gate_temp_dir,
        group_alive,
        has_open_scope,
        prune_gate_temp_dirs,
        record_child_in_scopes,
    )
    from import_cache import ImportCache, cached_imports
    from lanes.bounded_suite import test_files
    from polling_parser_install import ensure_parser_installed
    from suite_lock import clone_handoff, make_gate_temp_dir, retake_clone
    from surface_map import test_roots
    from terraform_roots import reads as terraform_reads
except ModuleNotFoundError:
    from scripts import repo_scans, surface_map
    from scripts.compile_graph import compile_graph, reached, reads_graph
    from scripts.gate_temp import (
        GATE_ROOT_ENV,
        child_start,
        deliver_held_stops,
        forget_child_in_scopes,
        gate_temp_dir,
        group_alive,
        has_open_scope,
        prune_gate_temp_dirs,
        record_child_in_scopes,
    )
    from scripts.import_cache import ImportCache, cached_imports
    from scripts.lanes.bounded_suite import test_files
    from scripts.polling_parser_install import ensure_parser_installed
    from scripts.suite_lock import clone_handoff, make_gate_temp_dir, retake_clone
    from scripts.surface_map import test_roots
    from scripts.terraform_roots import reads as terraform_reads

PYTHON_TEST_ROOTS = (
    "packages/",
    "services/",
    "cli/",
)
WEB_SOURCE_TEST_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
)
WEB_SCRIPT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
#: What a web module can import, so what `vitest related` can follow.
WEB_MODULE_SUFFIXES = (*WEB_SCRIPT_SUFFIXES, ".mts", ".cts", ".json", ".css")
#: JSON that configures a package, TypeScript or the components generated into the app;
#: a `web/` file outside `web/src` with one of these names keeps the full suite.
WEB_SETTINGS_JSON = ("package.json", "tsconfig*.json", "components.json")
# Review (STA-483), shown invalid: no other config JSON is tracked under `web/` today,
# its lock file is `pnpm-lock.yaml`, and a future one is a row in the tuple above.
#: A test or module with one of these opens files that no import leads to.
WEB_OPENS_FILES = re.compile(
    r"""["']node:(?:fs|fs/promises|child_process|module)["']"""
    r"|(?:\bfrom|\brequire\(|\bimport\(|\bimportActual(?:<[^()]*>)?\()\s*"
    r"""["'](?:fs|fs/promises|child_process|module|eslint|typescript)["']"""
    r"|\btoMatchFileSnapshot\b|\bimport\.meta\.glob\b"
)
PYTHON_LINT_CONFIGS = frozenset({"ruff.toml", ".ruff.toml", "mypy.ini", "setup.cfg"})
PYTHON_RUNTIME_INPUTS = frozenset({"pyproject.toml", "uv.lock", ".python-version"})
ZERO_SHA = "0" * 40
CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".sh"})
#: Folders of retired scripts that may move into a registered test root as test data.
#: Review (Code rule 9) does not hold: the principal scoped these moves to listed
#: folders on 2026-12-15 (PR 4025), so another folder is one more row.
RETIRED_SCRIPT_ROOTS = ("catalog/mcp",)
#: Pathspecs that leave out the notes, attestations and the generated graph page: each
#: records what a file was, and none runs it.
WITHOUT_RECORDS = (
    ":(exclude)*.md",
    ":(exclude)okf/attestations",
    ":(exclude)okf/diagrams/graph.html",
)
SHARED_MAKEFILE = Path(__file__).resolve().parents[1] / "Makefile"
#: This hook's own scripts, which run whatever tree is pushed.
TOOLING = Path(__file__).resolve().parent
#: This selector's path in a scanned tree; its RETIRED_SCRIPT_ROOTS row names each root.
SELECTOR = Path(__file__).resolve().relative_to(TOOLING.parent).as_posix()
#: The module every polling-guard test reaches the Node parser through, and its package.
PARSER_MODULE = "scripts/polling_guard/javascript.py"
PARSER_PACKAGE = "scripts/polling_guard/parser"
TEMP_GUARD = "cli/tests/test_temp_folder_guard.py"
TEMP_GUARD_DONE = "GE_PRE_PUSH_TEMP_GUARD_DONE"
#: Tests that compare the installed Harbor with what GE records about it.
HARBOR_READERS = (
    "packages/ge-cli-core/tests/test_publishable_files.py",
    "packages/ge-core/tests/test_error_policy.py",
    "packages/ge-core/tests/test_gcp_batch_egress.py",
    "packages/ge-core/tests/test_harbor_pin.py",
    "packages/ge-core/tests/test_harbor_pin_artifacts.py",
    "packages/ge-core/tests/test_harbor_pin_cpus.py",
    "packages/ge-core/tests/test_harbor_pin_criteria.py",
    "packages/ge-core/tests/test_harbor_pin_judge_cache.py",
    "packages/ge-core/tests/test_harbor_pin_multistep.py",
    "packages/ge-core/tests/test_harbor_pin_reasoning.py",
    "packages/ge-core/tests/test_harbor_pin_refusals.py",
    "packages/ge-core/tests/test_harbor_pin_regrade.py",
    "packages/ge-core/tests/test_harness_host_coverage.py",
    "packages/ge-core/tests/test_harness_launch_snapshot.py",
    "packages/ge-core/tests/test_harness_registry_integrity.py",
    "packages/ge-core/tests/test_launch_options.py",
    "packages/ge-core/tests/test_local_runner_environments.py",
    "services/api/tests/test_agents_roster.py",
    "services/api/tests/test_evaluation_config_runner_fields.py",
)
# Read every seeded guide through `load_seed_guides`, so none names the file it reads.
GUIDE_READERS = (
    "services/api/tests/test_call_models_guide.py",
    "services/api/tests/test_docs_seed_content.py",
    "services/api/tests/test_docs_seed_workflow_setup.py",
    "services/api/tests/test_owner_keys_copy.py",
    "services/api/tests/test_sandboxes_triggers_guide.py",
)
GUIDE_FILES = (
    "services/api/src/ge_api/docs_seed.json",
    "services/api/src/ge_api/docs_seed/*.json",
)
# Slash-free guard patterns match basenames, as the repository-wide scans do.
SHARED_GUARD_INPUTS = {
    # The lock decides which Harbor, and which libraries it loads, are installed;
    # a pin move changes it and no Harbor test names it.
    **dict.fromkeys(HARBOR_READERS, ("uv.lock",)),
    **dict.fromkeys(GUIDE_READERS, GUIDE_FILES),
    # Review finding invalid: a guard row selects its test but leaves the path on the
    # hook's `no test surface` line, since a guard sets no source dependency, as
    # `test_unlinked_mapped_source_refuses_despite_guards` asserts.
    # Reads every testpath for imports; a service test or `testpaths` edit runs it, and
    # a package or cli test edit does not, so it adds no worker lane to those.
    "services/worker/tests/test_suite_sibling_imports.py": (
        "services/*/tests/*.py",
        "pyproject.toml",
    ),
    # A new revision is named by no test, and `migrations/HEAD` must move with it.
    "services/api/tests/test_schema_revision.py": (
        "services/api/migrations/versions/*",
    ),
    # Hashes what the facade image is built from; `packages/*` because the digest takes
    # whichever workspace packages the facade's lockfile export names.
    "cli/tests/test_gateway_runtime_pin.py": (
        "services/gateway-runtime/src/*",
        "services/gateway-runtime/pyproject.toml",
        "packages/*/src/*",
        "packages/*/pyproject.toml",
        "images/gateway-runtime/*",
        "uv.lock",
    ),
    # Hashes the LiteLLM proxy image's inputs: its files and the locked FastAPI.
    "cli/tests/test_litellm_proxy_pin.py": (
        "images/litellm-proxy/*",
        "infra/litellm/uv.lock",
    ),
    "packages/ge-core/tests/test_run_plugins.py": (
        "packages/plugins/run-analysis/plugin.toml",
        "packages/plugins/run-analysis/src/*",
        "packages/plugins/skill-refinement/plugin.toml",
    ),
    **dict.fromkeys(
        (
            "packages/ge-core/tests/test_plugin_exec.py",
            "packages/ge-core/tests/test_plugin_exec_integrity.py",
        ),
        (
            "packages/plugins/run-analysis/plugin.toml",
            "packages/plugins/run-analysis/src/*",
        ),
    ),
}


def test_kind(path: str) -> str | None:
    """The suite *path* belongs to, or nothing when the gate does not run it."""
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
    # A shell test is a file the gate runs, so it is a test and not production.
    name = Path(path).name
    if (
        "/tests/" in path
        and path.endswith(".sh")
        and (name.startswith("test_") or name.endswith("_test.sh"))
    ):
        return "shell"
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


def _web_test_texts(tree: str) -> tuple[tuple[str, str], ...]:
    """Read every web test under *tree*, as `test_kind` defines one, on each scan: a
    hook over several pushed trees would otherwise keep every tree's text."""
    tests = (
        (str(test.relative_to(tree)), test)
        for root in ("web/src", "web/scripts")
        for test in sorted(Path(tree, root).rglob("*.test.*"))
    )
    return tuple(
        (name, test.read_text(errors="ignore"))
        for name, test in tests
        if test_kind(name) == "web"
    )


def web_readers(paths: list[str]) -> list[str]:
    """Web tests naming a changed file outside `web/` by its path, its import path (no
    script extension or index name), or its folder as `dir/`, read whole."""
    names: set[str] = set()
    for path in paths:
        if not path.startswith("web/"):
            suffix = Path(path).suffix
            stem = path.removesuffix(suffix) if suffix in WEB_SCRIPT_SUFFIXES else path
            names.update({stem, stem.removesuffix("/index")})
            # Review findings shown invalid: only the file's own folder counts, because
            # every folder above it would select a test naming `cli/` for any change
            # under `cli/`. The lookahead below stops `services/api/src/ge_api/`
            # matching inside `…/docs_seed/`.
            if "/" in path:
                names.add(f"{Path(path).parent}/")
    if not names:
        return []
    # Review finding shown invalid: a dot after the stem still matches, so `queries.ts`
    # also selects a test naming `queries.test.ts`. Over-selection is the accepted
    # direction: an extra test costs seconds, a missed one hides a regression, and
    # the same dot lets a test name the file with its extension.
    named = re.compile(
        "|".join(re.escape(name) + r"(?![\w/-])" for name in sorted(names))
    )
    return [
        test for test, text in _web_test_texts(str(Path.cwd())) if named.search(text)
    ]


def web_file_openers() -> list[str]:
    """Web tests that open files themselves, which a changed source cannot select."""
    texts = _web_test_texts(str(Path.cwd()))
    return [test for test, text in texts if WEB_OPENS_FILES.search(text)]


def _vitest_config_modules() -> set[str]:
    """vitest's config and the modules it imports directly."""
    config = Path("web/vitest.config.mts")
    text = config.read_text(errors="ignore") if config.is_file() else ""
    names = re.findall(r"""\bfrom\s+["'](\.\.?/[^"']+)["']""", text)
    return {str(config), *(os.path.normpath(config.parent / name) for name in names)}


def web_reader_modules() -> list[str]:
    """Modules that open files, whose importers' tests `vitest related` then selects."""
    suffixes = (*WEB_SCRIPT_SUFFIXES, ".mts", ".cts")
    listed = _git_output(["git", "ls-files", "-z", "--", *(f"*{s}" for s in suffixes)])
    settings = _vitest_config_modules()
    return [
        path
        for path in listed.decode().split("\0")
        # `related` runs every test for a Vite config or a vitest config import.
        if path
        and path not in settings
        and not re.search(r"(?:^|/)vite(?:st)?\.config\.[^/]*$", path)
        and ".test." not in Path(path).name  # nothing imports a test
        and Path(path).is_file()
        and WEB_OPENS_FILES.search(Path(path).read_text(errors="ignore"))
    ]


# Web selection stays in this runner: it uses `test_kind` and the test texts that
# `web_readers` reads, so a module of its own would import the runner back.
def related_web_sources(paths: list[str]) -> list[str]:
    """The changed modules for `vitest related`, or none when the full suite must run:
    a non-data `web/` file outside `web/src`, or a module deleted or renamed away."""
    sources: list[str] = []
    for path in paths:
        in_web = path.startswith("web/")
        doc = path.endswith(".md") and not path.startswith("web/src/")
        if test_kind(path) is not None or doc:
            continue
        # A data JSON reaches tests by import or through a module that opens files;
        # settings JSON keeps the full suite (STA-483).
        data = path.endswith(".json") and not any(
            fnmatchcase(Path(path).name, pattern) for pattern in WEB_SETTINGS_JSON
        )
        if in_web and not path.startswith("web/src/") and not data:
            return []
        # Web imports `services/zero` and package data, so those go along.
        if in_web or path.endswith(WEB_MODULE_SUFFIXES):
            if not Path(path).is_file():
                return []
            sources.append(path)
    return sources


# True from the bounded runner's return until the next command retakes the clone lock.
_clone_yielded = False


def run(command: list[str], **options: Any) -> None:
    """Run *command* through `Popen` with *options*, raising on a non-zero exit; `input`
    feeds stdin, and inside a gate scope the runner owns the command's process group."""
    global _clone_yielded
    if _clone_yielded:
        # Only a released lock is retaken: a queued push holds `.turn` while it waits
        # on this gate, so retaking a held lock would deadlock.
        _clone_yielded = False
        retake_clone()
    data = options.pop("input", None)
    # Inside a gate scope the runner owns the command's group: it records it and signals
    # it, so a caller cannot keep a group the gate would then have to guess about.
    isolated = has_open_scope()
    if isolated:
        if options.get("process_group") not in (None, 0) or options.get(
            "start_new_session"
        ):
            raise ValueError("run owns the command's process group in a gate")
        options["process_group"] = 0
    if data is not None:
        options.setdefault("stdin", subprocess.PIPE)
    stopped = False
    group: int | None = None
    child: subprocess.Popen | None = None
    try:
        with child_start() if isolated else contextlib.nullcontext():
            child = subprocess.Popen(command, **options)
            if isolated:
                group = child.pid
                record_child_in_scopes(child.pid)
        if data is not None:
            child.communicate(data)
            code = child.returncode
        else:
            code = child.wait()
    except BaseException:
        if child is not None and child.returncode is None:
            stopped = True
            if isolated and group is not None:
                # A catchable stop first, so a supervisor such as the bounded suite ends
                # its lanes on its own deadline; the folder waits while its group does.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGTERM)
                try:
                    child.wait()
                finally:
                    if child.returncode is None:
                        # A second stop interrupted the wait: end the group here.
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(group, signal.SIGKILL)
                        child.wait()
            else:
                child.kill()
                child.wait()
        # A stop held while the child started lands once it is stopped and recorded.
        deliver_held_stops()
        raise
    finally:
        # A wrapper such as make can exit while a recipe it left behind still runs; the
        # marker goes only when nothing of its group does.
        if (
            child is not None
            and not stopped
            and (group is None or not group_alive(group))
        ):
            forget_child_in_scopes(child.pid)
    if code:
        raise subprocess.CalledProcessError(code, command)


def python_test_role(path: str) -> str | None:
    if test_kind(path) != "python":
        return None
    name = Path(path).name
    if name.startswith("test_") or name.endswith("_test.py"):
        return "runnable"
    return "support"


def python_test_root(path: str) -> str:
    """The tests folder holding *path*."""
    return surface_map.test_root(path)


def in_registered_test_root(path: str) -> bool:
    """Whether *path* sits in a test root the gate runs, not a folder that only holds
    fixtures (a generated eval task's own `tests/`), which CI has no partition for."""
    mine = Path(python_test_root(path)).resolve()
    return mine in {root.resolve() for root in surface_map.test_roots(Path.cwd())}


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


# Review (pre-push), shown invalid: the dependency policy's inputs below and these are
# two facts sharing some members, as `.tftest.hcl` feeds only this one and `uv.lock`
# only that one, so a single list would select a contract for files it never reads.
#: What `terraform test` reads in an infra/ root: code, tests, variables, locks.
TERRAFORM_INPUTS = (
    ".tf",
    ".tf.json",
    ".tftest.hcl",
    ".tftest.json",
    ".tfvars",
    ".tfvars.json",
    ".terraform.lock.hcl",
)
#: Beyond infra/: the Terraform pin, the registry, the script that checks it and lists
#: tested roots, and deploy_decide.py, whose GATEWAY_TREES that check reads.
TERRAFORM_TOOLING = {
    "mise.toml",
    "mise.lock",
    "infra/terraform-roots.toml",
    "scripts/terraform_roots.py",
    "scripts/deploy_decide.py",
}


def _terraform_read_changed(paths: list[str]) -> bool:
    """Whether a path is at or below a file a tested root reads; a tree whose reads
    cannot be listed counts as changed, so the contract's `check` reports why."""
    try:
        reads = terraform_reads(Path.cwd())
    except Exception:
        return True
    # Review (#3227), shown invalid: "a change to a linked read's target is missed".
    # A link cannot land unseen: adding or retargeting one changes the read, a path
    # below it, the files a linked folder replaced or the .tf naming it, so `check`
    # runs and refuses the link before any later push can change its target.
    return any(Path(path).is_relative_to(file) for file in reads for path in paths)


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
            "bun.lock",
            "bunfig.toml",
            ".bun-version",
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
    # Inputs and tooling first, then files tested roots read (or folders their fileset()
    # lists), so a registry TOML cannot parse selects the contract instead of crashing.
    if any(
        (path.startswith("infra/") and path.endswith(TERRAFORM_INPUTS))
        or path in TERRAFORM_TOOLING
        for path in paths
    ) or _terraform_read_changed(paths):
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
    if parts[:2] == ("packages", "plugins"):
        # A plugin (packages/plugins/<name>/) is not a uv package; its tests sit
        # beside it. A file directly in the folder is in no plugin.
        return f"packages/plugins/{parts[2]}/tests" if len(parts) >= 4 else None
    if len(parts) >= 3 and parts[0] in {"packages", "services"}:
        return f"{parts[0]}/{parts[1]}/tests"
    return None


def plugin_asset_path(path: str) -> bool:
    """Whether *path* is a plugin's non-Python file outside that plugin's `tests/`."""
    parts = Path(path).parts
    if parts[:2] != ("packages", "plugins") or len(parts) < 4:
        return False
    return not path.endswith(".py") and parts[3] != "tests"


def plugin_asset_suites(path: str) -> list[str]:
    """The runnable suites a plugin's non-Python file selects: its plugin's, or for a
    shared component's file each baking plugin's; a plugin's code keeps the map's."""
    if not plugin_asset_path(path):
        return []
    return runnable_plugin_suites(path)


def runnable_plugin_suites(path: str) -> list[str]:
    """`plugin_suites(path)` without a suite folder that is gone or holds no tests."""
    return [
        suite for suite in plugin_suites(path) or [] if _runnable_folder(Path(suite))
    ]


def plugin_suites(path: str) -> list[str] | None:
    """A plugin file's suites, None when it is in no plugin; a file under
    `packages/plugins/shared/<name>/` gets each suite whose [skill] shared names it."""
    # Review (cwd-relative glob, unguarded TOML) does not hold: the hook runs at the
    # repository root, where every path here is relative (`Path(path).is_file()`),
    # and a broken manifest already fails its own plugin's load and suite, so a
    # loud traceback beats selecting around it.
    parts = Path(path).parts
    if parts[:3] != ("packages", "plugins", "shared") or len(parts) < 5:
        suite = python_surface(path)
        return [suite] if suite else None
    return [
        f"{manifest.parent.as_posix()}/tests"
        for manifest in sorted(Path("packages/plugins").glob("*/plugin.toml"))
        if parts[3]
        in tomllib.loads(manifest.read_text()).get("skill", {}).get("shared", [])
    ]


@functools.cache
def _suite_texts(tree: str) -> tuple[tuple[str, str], ...]:
    """Read test modules and support files in each Python test root."""
    return tuple(
        (str(test.relative_to(tree)), test.read_text(errors="ignore"))
        for root in test_roots(Path(tree))
        for test in sorted(root.rglob("*.py"))
    )


def _quoted_parts(parts: tuple[str, ...]) -> str:
    """A path as a test joins it with pathlib: `"infra" / "x"`."""
    return " / ".join(f'"{part}"' for part in parts)


def _folder_readers(path: str) -> list[str]:
    """Test files naming a folder above *path* as a whole (`"infra"`, `"infra/x/"`,
    `ROOT / "infra"`), not one of the other files in it."""
    patterns = [
        re.compile(
            rf'(?:"{re.escape(folder.as_posix())}/?"'
            rf"|{re.escape(_quoted_parts(folder.parts))})"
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
    names = {path, _quoted_parts(parts)}
    if len(parts) == 1:
        names.add(f'"{path}"')
    if len(parts) == 2 and parts[0] == "scripts" and parts[-1] != "__init__.py":
        names.add(Path(path).stem)
    parents = (
        {str(Path(path).parent), _quoted_parts(parts[:-1])} if len(parts) > 1 else set()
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


def _dotted_names(path: str, tree: str | None = None) -> list[str]:
    """Resolve src modules and scripts packages in *tree* (its plugin includes too),
    else this script's checkout; only direct scripts have bare names."""
    with surface_map.mapping(Path(tree) if tree else surface_map.REPO):
        return surface_map.dotted_names(path)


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
        for name in _dotted_names(path, tree):
            modules.setdefault(name, []).append(path)
    return {name: tuple(paths) for name, paths in modules.items()}


def _module_present(tree: str, path: str) -> bool:
    """Require exact Git spelling as well as a file; case aliases are not identities."""
    return Path(tree, path).is_file() and path in _tracked_python_files(tree)


@functools.cache
def _package_map(tree: str) -> dict[str, str]:
    """Each tracked module file with its dotted name, for resolving relative imports."""
    named: dict[str, str] = {}
    for name, paths in _module_files(tree).items():
        for path in paths:
            # A top-level package's `__init__.py` has only a bare name; a dotted wins.
            if "." in name or path not in named:
                named[path] = name
    return named


@functools.cache
def _imported(source: str, package: str) -> frozenset[str]:
    """Dotted names *source* imports anywhere, relative to *package* where relative."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return frozenset()
    return frozenset(surface_map.imported(module, package))


def _imports_for(source: str, package: str) -> frozenset[str]:
    """Reuse pure extraction through the active selection's persistent cache."""
    return cached_imports(source, package, _imported)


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
            # Every `scripts/` folder shares this name, so `_launcher_reads` narrows it.
            entries.add(f"@named:scripts.{Path(constant).stem}")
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
def _launcher_reads(
    tree: str,
) -> tuple[tuple[str, frozenset[str], frozenset[str]], ...]:
    """Each test file that starts a child Python, with every first-party file its child
    imports and the ones it starts by name; a scan of the test's file sees neither."""
    modules = _module_files(tree)
    package = _package_map(tree)
    reached: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    imports: dict[str, frozenset[str]] = {}

    # Review (STA-482), shown invalid: ge-core's tests that run run-analysis's
    # `ra_report.py` by file name are still selected by the hook's other rules, and a
    # fallback to every same-named file would bring back the 413-file over-selection.
    def allowed(name: str, path: str, home: str) -> bool:
        """Whether *name* may resolve to *path*: a script the test names by file is the
        repo root's or one in the test's own package *home*, never another package's."""
        return not name.startswith("@named:") or path.startswith(("scripts/", home))

    def closure(entries: set[str], home: str) -> frozenset[str]:
        """Every tracked file the *entries* import, their parent packages included."""
        files: set[str] = set()
        pending = list(entries)
        while pending:
            entry = pending.pop()
            if entry.startswith("@script:"):
                continue
            name = entry.removeprefix("@named:")
            if name.endswith(".*"):
                marker = entry[: len(entry) - len(name)]
                pending.extend(marker + n for n in modules if n.startswith(name[:-1]))
                continue
            parts = name.split(".")
            for end in range(1, len(parts) + 1):
                for path in modules.get(".".join(parts[:end]), ()):
                    if path in files or not allowed(entry, path, home):
                        continue
                    files.add(path)
                    # Launchers share most of their closures, so each file parses once.
                    if path not in imports:
                        imports[path] = _imports_for(
                            _read(tree, path), _package(package, path)
                        )
                    pending.extend(imports[path])
        return frozenset(files)

    def started(entries: set[str], home: str) -> frozenset[str]:
        """The file each of the *entries* names, without the packages above it."""
        files: set[str] = set()
        for entry in entries:
            name = entry.removeprefix("@named:")
            if name.endswith(".*"):
                files.update(
                    path
                    for module, paths in modules.items()
                    if module.startswith(name[:-1])
                    for path in paths
                    if allowed(entry, path, home)
                )
                continue
            parts = name.split(".")
            for end in range(len(parts), 0, -1):
                if found := modules.get(".".join(parts[:end])):
                    files.update(p for p in found if allowed(entry, p, home))
                    break
        return frozenset(files)

    for test, text in _suite_texts(tree):
        if "sys.executable" in text:
            entries = _child_entries(text)
            scripts = frozenset(e for e in entries if e.startswith("@script:"))
            home = python_test_root(test).removesuffix("tests")
            reached[test] = (
                closure(entries, home) | scripts,
                started(entries, home) | scripts,
            )
    return tuple(
        (test, files, named) for test, (files, named) in reached.items() if files
    )


def _launchers(path: str, *, started_only: bool) -> list[str]:
    """Tests whose child Python imports *path*, or with *started_only* starts it."""
    marker = f"@script:{Path(path).name}" if path.startswith("scripts/") else None
    found = [
        reader
        for test, files, named in _launcher_reads(str(Path.cwd()))
        if path in (named if started_only else files)
        or (marker is not None and marker in files)
        for reader in (
            [test] if python_test_role(test) == "runnable" else helper_readers(test)
        )
    ]
    return list(dict.fromkeys(found))


def launchers_reading(path: str) -> list[str]:
    """Test files whose child Python processes import *path*, however far down."""
    return _launchers(path, started_only=False)


def launchers_starting(path: str) -> list[str]:
    """Test files whose child Python starts *path*; the rest only pass through it."""
    return _launchers(path, started_only=True)


def tests_reaching(path: str) -> list[str]:
    """The tests a changed file under tests/ reaches, or its test root when nothing
    names it (a plugin loaded by entry point, a fixture found by a glob)."""
    return helper_readers(path) or [python_test_root(path)]


def _runnable_folder(folder: Path) -> list[str]:
    """*folder* as a pytest target, or nothing when it is gone or holds no tests."""
    return [str(folder)] if root_has_runnable_tests(str(folder)) else []


def fixture_readers(path: str) -> list[str]:
    """The tests that read a fixture under `tests/`, else its root when that can run."""
    return helper_readers(path) or _runnable_folder(Path(python_test_root(path)))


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


def _test_import_names(path: str) -> tuple[str, ...]:
    """A test's bare, root-relative and repository-qualified module names."""
    module = Path(path).with_suffix("")
    relative = module.relative_to(python_test_root(path))
    if module.name == "__init__":
        module, relative = module.parent, relative.parent
    names = (Path(path).stem, ".".join(relative.parts), ".".join(module.parts))
    return tuple(dict.fromkeys(name for name in names if name))


@functools.cache
def _import_names(tree: str) -> dict[str, frozenset[str]]:
    """Each tracked Python file under the test roots and `scripts/` with the dotted
    names it imports; a file not in the pushed tree is not there."""
    try:
        names = _git_output(["git", "-C", tree, "ls-files", "-z", "--", "*.py"])
    except subprocess.CalledProcessError:
        return {}
    paths = [
        path
        for path in map(os.fsdecode, filter(None, names.split(b"\0")))
        if path.startswith((*PYTHON_TEST_ROOTS, "scripts/"))
    ]
    package = {
        path: _test_import_names(path)[-1]
        for path in paths
        if test_kind(path) == "python"
    } | _package_map(tree)
    return {
        path: frozenset(_imports_for(_read(tree, path), _package(package, path)))
        for path in paths
    }


@functools.cache
def _importers(tree: str) -> dict[str, frozenset[str]]:
    """Build import and explicit pytest plugin edges, including parent packages."""
    imports = _import_names(tree)
    modules = _module_files(tree)
    helpers: dict[tuple[str, str], set[str]] = {}
    for path in imports:
        if test_kind(path) == "python":
            *local, qualified = _test_import_names(path)
            # A full path resolves from any suite; the other names only in their own.
            helpers.setdefault(("", qualified), set()).add(path)
            for name in local:
                helpers.setdefault((python_test_root(path), name), set()).add(path)
    importers: dict[str, set[str]] = {}
    plugin_importers = _pytest_plugin_importers(tree)
    for target, paths in plugin_importers.items():
        importers.setdefault(target, set()).update(paths)
    for path, imported in imports.items():
        root = python_test_root(path)
        for name in imported:
            parts = name.split(".")
            targets: set[str] = set()
            for end in range(1, len(parts) + 1):
                prefix = ".".join(parts[:end])
                targets.update(modules.get(prefix, ()))
                targets.update(helpers.get((root, prefix), ()))
                targets.update(helpers.get(("", prefix), ()))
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
    names = set(_dotted_names(path, tree))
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


@functools.cache
def _stray_import_names(tree: str) -> dict[str, frozenset[str]]:
    """Each tracked Python file `_import_names` leaves out (`infra/`, `images/` and
    the like) with the dotted names it imports."""
    scanned = _import_names(tree)
    package = _package_map(tree)
    return {
        path: frozenset(_imports_for(_read(tree, path), _package(package, path)))
        for path in _tracked_python_files(tree)
        if path not in scanned
    }


def _importers_of_deleted(tree: str, path: str, *, stray: bool = False) -> set[str]:
    """The files still importing a module *path* deleted, by the name it had; *stray*
    also reads the tracked Python outside the test roots and `scripts/`."""
    gone = _dotted_names(path, tree)
    local: tuple[str, ...] = ()
    root = None
    if python_test_role(path) == "runnable":
        *names, qualified = _test_import_names(path)
        local, gone = tuple(names), [*gone, qualified]
        root = python_test_root(path)
    if not gone:
        return set()
    imports = _import_names(tree) | (_stray_import_names(tree) if stray else {})
    return {
        file
        for file, imported in imports.items()
        for name in imported
        if any(
            name == old or name.startswith(f"{old}.")
            for old in (
                *gone,
                *(local if root and python_test_root(file) == root else ()),
            )
        )
    }


def _gone_unread(tree: str, path: str) -> bool:
    """Whether Python module *path* left *tree* with nothing to break: no tracked Python
    file imports its old name, and none but a record (`WITHOUT_RECORDS`) names it."""
    if not path.endswith(".py") or Path(tree, path).exists():
        return False
    if _importers_of_deleted(tree, path, stray=True):
        return False
    names = [name for name in _dotted_names(path, tree) if "." in name]
    # A module outside any package has only a bare name, too short to search for.
    if not names:
        return False
    # The file name finds every path form, `cd pkg && python name.py` included; a name
    # built at run time is not seen, since its quoted stem also matches table names.
    needles = [Path(path).name, *names]
    named = subprocess.run(
        [
            # Whole words only, so `pkg.foo` is not found inside `pkg.foo_bar`.
            *("git", "-C", tree, "grep", "-l", "-I", "-F", "-w"),
            *(part for needle in needles for part in ("-e", needle)),
            *("--", ".", *WITHOUT_RECORDS),
        ],
        check=False,
        capture_output=True,
    )
    # git grep exits 1 for no match; anything else (a match, an error) keeps it refused.
    return named.returncode == 1


def _named_by(tree: str, needles: list[str], where: str) -> list[str] | None:
    """Tracked files under *where* naming a needle as a whole word, records and this
    selector aside; None when the search fails."""
    named = subprocess.run(
        [
            *("git", "-C", tree, "grep", "-l", "-z", "-I", "-F", "-w"),
            *(part for needle in needles for part in ("-e", needle)),
            *("--", where, *WITHOUT_RECORDS),
            f":(exclude){SELECTOR}",
        ],
        check=False,
        capture_output=True,
    )
    if named.returncode == 1:
        return []
    if named.returncode:
        return None
    return list(map(os.fsdecode, filter(None, named.stdout.split(b"\0"))))


def _retired_readers(tree: str, path: str) -> list[str] | None:
    """The tests naming retired script *path*'s old place, or None if it is outside a
    retired folder, on disk, imported, named outside test roots or in its folder."""
    root = next(
        (root for root in RETIRED_SCRIPT_ROOTS if path.startswith(f"{root}/")), None
    )
    if root is None or Path(tree, path).exists():
        return None
    if _importers_of_deleted(tree, path, stray=True):
        return None
    target = Path(path)
    # The folder, or the file with its folder, with slashes or as quoted pathlib parts,
    # and the folder's dotted name, in an import or `-m` by full module path.
    places = (Path(root).parts, target.parts[-2:])
    needles = [form for at in places for form in ("/".join(at), _quoted_parts(at))]
    # Review (os.path.join) does not hold: the principal approved these spellings on
    # 2026-12-15 (PR 4025), and both runbooks list the ones it misses.
    named = _named_by(tree, [".".join(places[0]), *needles], ".")
    # A file left in the folder reaches the script by name or stem, however launched.
    if named is None or _named_by(tree, [target.name, target.stem], root) != []:
        return None
    readers: list[str] = []
    for file in named:
        if "/tests/" not in file or not in_registered_test_root(file):
            return None
        role = python_test_role(file)
        if role == "runnable":
            found = [file]
        else:
            found = helper_readers(file) if role else fixture_readers(file)
        if not found:
            return None
        readers.extend(found)
    return readers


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


def runnable_test_readers(path: str) -> list[str]:
    """The surviving runnable importers and pytest plugin readers of one test file."""
    return list(
        dict.fromkeys(
            target
            for target in [*import_readers(path), *_pytest_plugin_readers(path)]
            if target != path and Path(target).exists()
        )
    )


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


# Trees of files no test imports and the test that runs them: a generator's output,
# rebuilt and compared, or migrations, applied and reversed. The next is a row.
GENERATED_TREES = {
    "packages/plugins/run-analysis/evals/tasks/": (
        "packages/plugins/run-analysis/tests/test_eval_generator.py"
    ),
    "services/zero/src/search-words.generated.ts": (
        "services/api/tests/test_generate_search_words.py"
    ),
    "scripts/search-words.generated.json": (
        "services/api/tests/test_generate_search_words.py"
    ),
}
OWNED_TREES = {
    **GENERATED_TREES,
    "services/api/migrations/": "services/api/tests/test_migrations.py",
    "services/zero/src/": ("packages/ge-core/tests/test_build_hosted_image_script.py"),
}


def _tree_owners(path: str) -> list[str]:
    """The test owning a file no test imports, else a plugin file's own suite."""
    owners = [
        test
        for tree, test in OWNED_TREES.items()
        if path.startswith(tree) and Path(test).is_file()
    ]
    if (
        owners
        or not (path.startswith("packages/plugins/") and path.endswith(".py"))
        or "/tests/" in path
    ):
        return owners
    return [] if surface_map.is_source(path) else runnable_plugin_suites(path)


@functools.cache
def _declared_scanners(tree: str) -> dict[str, tuple[Any, ...]]:
    """Each tracked runnable test's `SCANS` groups, read from the test itself, since a
    literal needs no map and a documentation-only selection reads no import cache."""
    found: dict[str, tuple[Any, ...]] = {}
    for test in _tracked_python_files(tree):
        source = Path(tree, test)
        if python_test_role(test) != "runnable" or not source.is_file():
            continue
        text = source.read_text(errors="replace")
        # Only a top-level statement declares `SCANS`, and it starts a line.
        if not (text.startswith("SCANS") or "\nSCANS" in text):
            continue
        with contextlib.suppress(SyntaxError, ValueError):
            if groups := repo_scans.declared_scans(ast.parse(text)):
                found[test] = groups
    return found


@functools.cache
def _undeclared_scanners(tree: str) -> list[str]:
    """The runnable tests listing repository files with no `SCANS`, from the surface
    map's cached facts of *tree*."""
    root = Path(tree)
    with surface_map.mapping(root):
        try:
            files, _ = surface_map.read_facts(root, surface_map.cache_path(root))
        except subprocess.CalledProcessError:
            # Review finding invalid: an unreadable map selects no fallback test, as
            # `pick` and this file's other Git readers fall back to empty; raising would
            # add a refusal (Code 14), and a source change already stops as unmapped.
            files = {}
    return [
        test
        for test, facts in files.items()
        if python_test_role(test) == "runnable" and facts["scans_repo"]
    ]


@functools.cache
def _source_patterns(tree: str, source: str, key: str) -> tuple[str, ...]:
    """A JSON source's patterns and the file itself; every path when it cannot be read,
    so the guard runs and reports the fault rather than the push stopping here."""
    try:
        globs = repo_scans.patterns(Path(tree), {"json": source, "key": key})
    except (OSError, ValueError, KeyError, TypeError):
        return ("**",)
    return (*globs, source)


def _shared_guard_readers(path: str) -> list[str]:
    """Select guards whose registry row or `SCANS` covers a path, and each test that
    lists repository files with neither for a path in its own package tree."""
    rows = [
        guard
        for guard, patterns in SHARED_GUARD_INPUTS.items()
        if Path(guard).is_file()
        and any(
            fnmatchcase(path if "/" in pattern else Path(path).name, pattern)
            for pattern in patterns
        )
    ]
    tree = str(Path.cwd())
    scans = [
        guard
        for guard, groups in _declared_scanners(tree).items()
        if any(
            repo_scans.scan_matches(
                _source_patterns(tree, group["json"], group["key"])
                if isinstance(group, dict)
                else group,
                path,
            )
            for group in groups
        )
    ]
    # A fallback test's own package is under cli/, packages/ or services/.
    undeclared = _undeclared_scanners(tree) if python_surface(path) else []
    # Review finding invalid (#3799: reach past the guard's package, or refuse an
    # undeclared scan): the STA-708 ruling keeps this to its own package, a scan beyond
    # it declares `SCANS`, and a refusal would add a check (Code 14).
    trees = [
        test
        for test in undeclared
        if test not in SHARED_GUARD_INPUTS
        and path.startswith(surface_map.test_root(test).removesuffix("tests"))
    ]
    return list(dict.fromkeys([*rows, *scans, *trees]))


NODE_INSTALL = ("pnpm", "install", "--frozen-lockfile")

# Self-contained JavaScript packages outside web/: a path prefix and the commands, run
# from their package for pnpm or Bun and the repository root otherwise.
NODE_PACKAGES: dict[str, tuple[tuple[str, ...], ...]] = {
    "landing/": (
        NODE_INSTALL,
        ("pnpm", "run", "check"),
        ("pnpm", "test"),
    ),
    "services/zero/": (
        ("npm", "--prefix", "services/zero", "ci", "--ignore-scripts"),
        ("npm", "--prefix", "services/zero", "run", "type-check"),
        # Review finding (no database slot needed) leaves the lock: the serial
        # suite takes minutes of node work, and the slot caps heavy runs sharing
        # the machine.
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
    # Motion renders web's components, and its imports resolve from web's packages.
    "motion/": (
        ("make", "web/node_modules"),
        NODE_INSTALL,
        ("pnpm", "run", "typecheck"),
        ("pnpm", "test"),
    ),
}


# Files outside a package's prefix that its checks read and no compiler lists: landing
# copies the app's brand mark and sector hues as text.
NODE_PACKAGE_INPUTS: dict[str, tuple[str, ...]] = {
    "landing/": (
        "web/src/components/brand-mark.tsx",
        "web/src/components/analyze-board/board-theme.ts",
    ),
}

# Each package's tsconfig, whose `tsc --listFilesOnly` names the files outside the
# package's prefix that it compiles, and the install that puts that tsc in place.
NODE_PACKAGE_GRAPHS: dict[str, tuple[str, tuple[str, ...]]] = {
    "motion/": ("motion/tsconfig.json", NODE_INSTALL),
}


def _node_manager(prefix: str) -> str:
    """Choose Bun for a Bun-only lock, otherwise keep the legacy pnpm default."""
    if (
        not Path(prefix, "pnpm-lock.yaml").is_file()
        and Path(prefix, "bun.lock").is_file()
    ):
        return "bun"
    return "pnpm"


def _node_command(manager: str, command: tuple[str, ...]) -> tuple[str, ...]:
    """Resolve the registry's pnpm commands for the selected manager."""
    if manager == "pnpm":
        return command
    match command:
        case ("pnpm", "exec", tool, "--", *args):
            # Bun strips the first separator before it invokes the local binary.
            return ("bun", "run", tool, "--", "--", *args)
        case ("pnpm", "exec", *args):
            return ("bun", "run", *args)
        case ("pnpm", "test", *args):
            return ("bun", "run", "test", *args)
        case ("pnpm", *args):
            return ("bun", *args)
        case _:
            return command


def _compiles(prefix: str, paths: list[str]) -> bool:
    """Whether *prefix*'s compile graph holds a changed path that can alter it; a
    missing graph, or a deleted path in a folder the graph reaches, selects it."""
    changed = [p for p in paths if reads_graph(p)]
    # A pushed tree from before the package existed has nothing of it to break.
    if prefix not in NODE_PACKAGE_GRAPHS or not changed or not Path(prefix).is_dir():
        return False
    tsconfig, install = NODE_PACKAGE_GRAPHS[prefix]
    graph = compile_graph(
        str(Path.cwd().resolve()),
        tsconfig,
        _node_command(_node_manager(prefix), install),
    )
    return graph is None or any(
        p in graph or (not Path(p).exists() and reached(p, graph)) for p in changed
    )


def node_packages(paths: list[str]) -> list[str]:
    """The NODE_PACKAGES prefixes that own, or read, one of the changed paths."""
    return [
        prefix
        for prefix in NODE_PACKAGES
        if any(
            p.startswith(prefix) or p in NODE_PACKAGE_INPUTS.get(prefix, ())
            for p in paths
        )
        or _compiles(prefix, paths)
    ]


def run_node_packages(paths: list[str]) -> None:
    """Install each touched package's lockfile, then run its checks.

    Always installs: an existing node_modules may predate the lockfile being checked."""
    for prefix in node_packages(paths):
        manager = _node_manager(prefix)
        for command in NODE_PACKAGES[prefix]:
            if command[0] == "pnpm":
                run(list(_node_command(manager, command)), cwd=prefix)
            else:
                run(list(command))


def _import_cache() -> ImportCache:
    """The lazy persistent import cache every selection of one tree shares."""
    return ImportCache(
        lambda: surface_map.cache_path(Path.cwd()).with_name("ge-import-cache.json"),
        lambda: Path(__file__).read_bytes() + Path(surface_map.__file__).read_bytes(),
    )


def touched_surfaces(
    paths: list[str],
    *,
    changes: tuple[tuple[str, ...], ...] = (),
    base: str | None = None,
    report: Callable[[surface_map.Picked], None] | None = None,
) -> tuple[list[str], bool, list[str]]:
    """Select affected surfaces within one lazy persistent import-cache scope."""
    with _import_cache():
        return _touched_surfaces(paths, changes=changes, base=base, report=report)


def _touched_surfaces(
    paths: list[str],
    *,
    changes: tuple[tuple[str, ...], ...] = (),
    base: str | None = None,
    report: Callable[[surface_map.Picked], None] | None = None,
) -> tuple[list[str], bool, list[str]]:
    """Select owning application suites and individual shared-file readers."""
    picked = surface_map.pick(
        Path.cwd(),
        base,
        paths,
        [change[2] for change in changes if change[0].startswith("R")],
    )
    if report is not None:
        report(picked)

    def map_readers(path: str) -> list[str]:
        """The tests this change chose from the map for *path*."""
        return sorted(picked.chosen.get(path, ()))

    @functools.cache
    def plugin_readers(path: str) -> list[str]:
        """Discover explicit plugin readers for present or removed modules."""
        if path.endswith(".py") and (
            path in _pytest_plugin_importers(str(Path.cwd()))
            or not _module_present(str(Path.cwd()), path)
        ):
            return _pytest_plugin_readers(path)
        return []

    def reached(path: str) -> bool:
        """Whether a test names, owns or imports *path*, whatever this change chose
        from it; the import walk only answers yes or no, since a hub reaches 600."""
        return bool(
            picked.chosen.get(path)
            or surface_map.linked(picked.current, path)
            or _suites_naming(path)
            or launchers_reading(path)
            or plugin_readers(path)
            or _tree_owners(path)
            or import_readers(path)
        )

    def admitted(path: str) -> bool:
        """Whether a test reaches *path* or a plugin's data asset names its suite; a
        plugin's code still fails closed when nothing runs."""
        return bool(
            reached(path)
            or plugin_asset_suites(path)
            or (plugin_asset_path(path) and Path(path).suffix not in CODE_SUFFIXES)
        )

    # Git's own `D` record: the old side of a rename or copy carries `R` or `C`.
    deleted = {change[1] for change in changes if change[0] == "D" and len(change) == 2}

    def deleted_unread(path: str) -> bool:
        """Whether the push's record lists *path* as deleted and nothing still imports
        or names it; a legacy manifest records no status, so it admits none."""
        return path in deleted and _gone_unread(str(Path.cwd()), path)

    python_roots: list[str] = []
    web = False
    unknown: list[str] = []
    for path in paths:
        if test_kind(path) is not None or _is_okf_note(path):
            # A guard row may cover tests, as the seed-reader guard's covers web tests.
            python_roots.extend(_shared_guard_readers(path))
            if python_test_role(path) == "runnable":
                python_roots.extend(runnable_test_readers(path))
            # Git rule 11: a changed path selects the tests that name it. A shell
            # test and an OKF note name nothing by import, so the text scan does it.
            if test_kind(path) == "shell" or _is_okf_note(path):
                python_roots.extend(_suites_naming(path))
            continue
        if Path(path).name in PYTHON_LINT_CONFIGS:
            continue
        guards = _shared_guard_readers(path)
        python_roots.extend(guards)
        owners = _tree_owners(path)
        python_roots.extend(owners)
        if not owners:
            python_roots.extend(plugin_asset_suites(path))
        if path.endswith(".md"):
            # A web test can read a doc under `web/src` that no import leads to.
            web = web or path.startswith("web/src/")
            # The temp-folder guard in cli/tests reads a doc's code blocks; a doc in
            # a folder also runs the suites that name its path.
            python_roots.append(TEMP_GUARD)
            if "/" in path:
                python_roots.extend(_suites_naming(path))
            if "/tests/" in path and in_registered_test_root(path):
                # A doc under a test root is test data: its readers, else its root.
                python_roots.extend(fixture_readers(path))
            elif (
                "/tests/" in path
                and path.startswith(PYTHON_TEST_ROOTS)
                and not reached(path)
                and not deleted_unread(path)
            ):
                # The Markdown branch runs before the fixture branch: fail closed too.
                unknown.append(path)
            elif path.startswith("packages/plugins/") and python_surface(path) is None:
                # A file beside the plugins is in no plugin; the CLI's tooling reads it.
                python_roots.append("cli/tests")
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
                readers += launchers_starting(path) + map_readers(path)
                plugin = path in _pytest_plugin_importers(str(Path.cwd()))
                if plugin:
                    readers += import_readers(path)
                if plugin or (
                    path.startswith("scripts/")
                    and not _module_present(str(Path.cwd()), path)
                ):
                    readers += _pytest_plugin_readers(path)
            if not (readers or surface_map.linked(picked.current, path)):
                readers = ["cli/tests"]
            python_roots.extend(readers)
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
            # A test names its fixtures; the folder is a root only where the gate runs
            # it, since a generated eval task's own `tests/` is no CI partition.
            python_roots.extend(_suites_naming(path))
            if in_registered_test_root(path):
                python_roots.extend(fixture_readers(path))
            elif not reached(path) and not deleted_unread(path):
                unknown.append(path)
        elif python_surface(path):
            # A file deleted or edited here may be read by a test in another package.
            named = _suites_naming(path)
            # A deleted module crashes every child importing it, however far down.
            present = _module_present(str(Path.cwd()), path)
            launchers = (launchers_starting if present else launchers_reading)(path)
            python_roots.extend(named)
            python_roots.extend(launchers)
            python_roots.extend(plugin_readers(path))
            python_roots.extend(map_readers(path))
            # A module deleted with everything that read it has no test left to select.
            if not admitted(path) and not deleted_unread(path):
                unknown.append(path)
        elif not deleted_unread(path):
            unknown.append(path)

    def rename_admitted(old: str, new: str) -> bool:
        """A surface module's confirmed destination, or a retired script moved into a
        test root as test data, which selects its old place's and new file's readers."""
        if python_surface(old):
            return test_kind(new) is None and admitted(new)
        if python_test_role(new) != "support" or not in_registered_test_root(new):
            return False
        named = _retired_readers(str(Path.cwd()), old)
        readers = fixture_readers(new)
        if named is None or not readers:
            return False
        python_roots.extend([*named, *_suites_naming(old), *readers])
        return True

    renamed = {
        change[1]
        for change in changes
        if change[0].startswith("R")
        and len(change) == 3
        and change[1] in unknown
        and all(path in paths and path.endswith(".py") for path in change[1:])
        and test_kind(change[1]) is None
        and not change[2].startswith("docs/")
        and not _module_present(str(Path.cwd()), change[1])
        and _module_present(str(Path.cwd()), change[2])
        and change[2] not in unknown
        and rename_admitted(change[1], change[2])
    }
    return (
        list(dict.fromkeys(python_roots)),
        web,
        [path for path in unknown if path not in renamed],
    )


def test_label(paths: list[str]) -> str:
    """How many changed files each suite runs, for the hook's selection line."""
    python_count = sum(test_kind(path) == "python" for path in paths)
    web_count = sum(test_kind(path) == "web" for path in paths)
    shell_count = sum(test_kind(path) == "shell" for path in paths)
    labels = []
    if python_count:
        labels.append(f"{python_count} touched Python test files")
    if web_count:
        labels.append(f"{web_count} touched web test files")
    if shell_count:
        labels.append(f"{shell_count} touched shell test files")
    return " + ".join(labels)


def use_gate_temp_dir() -> Path:
    """Point this run and everything it starts (suites, contracts, linters) at the
    gate's own temp folder, never the OS one, and return it."""
    scratch = Path(make_gate_temp_dir())
    os.environ["TMPDIR"] = str(scratch)
    # Recorded once: a gate that stepped into its pushed tree still finds this root,
    # so a nested scope lands where the next gate's prune looks.
    os.environ[GATE_ROOT_ENV] = str(scratch)
    return scratch


def link_zero_packages() -> None:
    """Link the packages the Zero sources the web imports need to web's copies, through
    this hook's Makefile, which an older pushed tree's may lack."""
    run(["make", "-f", str(SHARED_MAKEFILE), "services/zero/node_modules"])


def ensure_web_dependencies() -> str:
    """Install web's packages when missing, link Zero's, and return web's manager."""
    manager = _node_manager("web")
    if not Path("web/node_modules").is_dir():
        run(list(_node_command(manager, NODE_INSTALL)), cwd="web")
    link_zero_packages()
    return manager


def install_polling_parser(targets: list[str]) -> None:
    """Install the polling parser once before the lanes, under the tests' own lock."""
    if not Path(PARSER_MODULE).is_file():
        return
    with _import_cache():
        readers = set(import_readers(PARSER_MODULE))
    if readers.intersection(file for target in targets for file in test_files(target)):
        ensure_parser_installed(Path(PARSER_PACKAGE))


def _checkout_moved(sha: str) -> str:
    """What stops this checkout being the clean tree at *sha*: its HEAD or its
    `git status` entries, or "" when it is that tree."""
    head = _git_output(["git", "rev-parse", "HEAD"]).decode().strip()
    if head != sha:
        return f"HEAD is {head}, not {sha}"
    status = _git_output(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    )
    # Review finding shown invalid: a rename's second entry is its old path, and both
    # are named; the list is whole because a cap with no incident behind it is refused.
    entries = [os.fsdecode(entry) for entry in status.split(b"\0") if entry]
    return f"git status lists {', '.join(entries)}" if entries else ""


@contextmanager
def _pushed_tree(sha: str) -> Iterator[Path]:
    """The tree a gate tests: this checkout when it is *sha* and clean, else a detached
    worktree of *sha* the gate temp folder owns and removes."""
    if not _checkout_moved(sha):
        yield Path.cwd()
        if moved := _checkout_moved(sha):
            # Reached only when the block returned; a failed gate raises and keeps its
            # own error. Review finding shown invalid: merge_check returns codes here,
            # but its commit comes from commit-tree and is never HEAD, so never reused.
            # Also invalid: a step that rewrites a file fails here, as the user ruled.
            raise SystemExit(
                f"pre-push: the checkout changed while the gate read it ({moved}); "
                "re-run the push"
            )
        return
    use_gate_temp_dir()
    with gate_temp_dir("ge-prepush-tree-") as parent:
        tree = parent / "tree"
        run(["git", "worktree", "add", "--detach", "--quiet", str(tree), sha])
        yield tree


@contextmanager
def _working_directory(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def bound_environment(tree: Path) -> dict[str, str]:
    """Name *tree*'s own `.venv` as its project environment, refusing a linked one."""
    venv = tree.resolve() / ".venv"
    if venv.is_symlink():
        raise SystemExit(
            f"pre-push: {venv} is a link to {os.readlink(venv)}; remove the link, "
            f"then run `uv sync` in {venv.parent} with UV_PROJECT_ENVIRONMENT unset"
        )
    return {"UV_PROJECT_ENVIRONMENT": str(venv)}


@contextmanager
def project_environment(tree: Path) -> Iterator[dict[str, str]]:
    """Run the block with *tree*'s `.venv` as the project environment of every `uv`
    command it starts, then give the caller's value back."""
    bound = bound_environment(tree)
    previous = {key: os.environ.get(key) for key in bound}
    os.environ.update(bound)
    try:
        yield bound
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def run_bounded_suite(targets: list[str]) -> None:
    """Run *targets* on the bounded runner with the clone lock, which the runner yields
    for pytest, so the gate's next command retakes it."""
    global _clone_yielded
    # The hook's own runner and lock, so an older pushed tree gets the same bounds.
    clone_args, clone_fds = clone_handoff()
    # The runner releases the lock itself, so no retake before it; a lock owed from an
    # earlier group stays owed.
    owed, _clone_yielded = _clone_yielded, False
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
            *targets,
        ],
        **({"pass_fds": clone_fds} if clone_fds else {}),
    )
    # Review (PR 3509), not changed: a final group's gate_temp_dir cleanup now runs
    # after the runner released the clone lock, a window the old retake covered (3 of
    # 3600 scratch worktree adds lost that race); any agent's own worktree add and
    # remove races the same way, and retaking here brings back the wait this PR removes.
    _clone_yielded = owed or bool(clone_fds)


def execute(
    paths: list[str],
    *,
    python_roots: list[str] | None = None,
    full_web: bool = False,
    web_sources: list[str] | None = None,
    lint_python: bool = True,
    lint_web: bool = True,
    excluded_python: list[str] | None = None,
) -> None:
    """Run selected tests, omitting only checks completed earlier in this gate."""
    python_roots = python_roots or []
    python_files = [path for path in paths if test_kind(path) == "python"]
    python_paths = existing(python_files)
    web_paths = existing([path for path in paths if test_kind(path) == "web"])
    readers = [] if full_web else [t for t in web_readers(paths) if t not in web_paths]
    openers = (
        [t for t in web_file_openers() if t not in {*web_paths, *readers}]
        if web_sources
        else []
    )
    web_manager = (
        ensure_web_dependencies()
        if web_paths or readers or web_sources or full_web
        else "pnpm"
    )
    if python_paths and lint_python:
        run(["uv", "run", "ruff", "check", "--", *python_paths])
        run(["uv", "run", "ruff", "format", "--check", "--", *python_paths])
    # A shell test is a script, so it runs with bash rather than through pytest.
    for path in existing([path for path in paths if test_kind(path) == "shell"]):
        run(["bash", path])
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
    with _import_cache():
        importer_roots = [
            target
            for path in python_files
            if python_test_role(path) == "runnable"
            for target in runnable_test_readers(path)
        ]
    runnable_paths = [
        path
        for path in python_paths
        if python_test_role(path) == "runnable"
        and not any(Path(path).is_relative_to(root) for root in support_roots)
    ]
    candidates = list(
        dict.fromkeys([*python_roots, *support_roots, *importer_roots, *runnable_paths])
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
        print(
            f"pre-push: {len(pytest_targets)} test targets in all: "
            f"{', '.join(pytest_targets)}",
            flush=True,
        )
        install_polling_parser(pytest_targets)
        run_bounded_suite(pytest_targets)
    relative_web_paths = [path.removeprefix("web/") for path in web_paths]
    if lint_web and relative_web_paths:
        lint = _node_command(
            web_manager, ("pnpm", "exec", "eslint", "--", *relative_web_paths)
        )
        run(list(lint), cwd="web")
    if full_web:
        run(
            list(_node_command(web_manager, ("pnpm", "exec", "vitest", "run"))),
            cwd="web",
        )
    elif web_paths or readers or web_sources:
        if readers:
            print(
                f"pre-push: web tests naming a changed file: {', '.join(readers)}",
                flush=True,
            )
        command = ["run"]
        if web_sources:
            modules = [m for m in web_reader_modules() if m not in web_sources]
            print(
                f"pre-push: web tests related to {', '.join(web_sources)}, or to a "
                f"module that opens files: {', '.join(modules)}; and every web test "
                f"that opens files: {', '.join(openers)}",
                flush=True,
            )
            related = [*web_sources, *modules]
            sources = [os.path.relpath(path, "web") for path in related]
            command = ["related", "--run", *sources]
        reader_paths = [path.removeprefix("web/") for path in readers]
        opener_paths = [path.removeprefix("web/") for path in openers]
        # A test file passed to `related` runs even when no source leads to it: vitest
        # counts every given path as affected, with or without `vi.mock`. So these
        # test paths need no second `vitest run`.
        tests = _node_command(
            web_manager,
            (
                "pnpm",
                "exec",
                "vitest",
                *command,
                *relative_web_paths,
                *reader_paths,
                *opener_paths,
            ),
        )
        run(list(tests), cwd="web")


def execute_gate(
    paths: list[str],
    *,
    changes: tuple[tuple[str, ...], ...] = (),
    base: str | None = None,
) -> None:
    """Run affected contracts, language checks and behavioral tests for one tree."""

    chosen: set[str] = set()

    def show(picked: surface_map.Picked) -> None:
        """Print what the push touched, what was chosen and what was left out."""
        for tests in picked.chosen.values():
            chosen.update(tests)
        if picked.changes:
            for line in surface_map.explain(picked).splitlines():
                print(f"pre-push: {line}", flush=True)

    roots, web, unknown = touched_surfaces(
        paths, changes=changes, base=base, report=show
    )
    # A web test that left the tree is a web change, so it never selects nothing.
    web = web or any(test_kind(p) == "web" and not Path(p).is_file() for p in paths)
    if others := [root for root in roots if root not in chosen]:
        print(
            f"pre-push: {len(others)} more by other rules (shared guards, tests "
            f"naming a changed file): {', '.join(others)}",
            flush=True,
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
            with gate_temp_dir("ge-prepush-contracts-") as scratch:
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
    if label := test_label(paths):
        print(f"pre-push: running {label}", flush=True)
    static_targets = targets.split()
    web_sources = related_web_sources(paths) if web else []
    execute(
        paths,
        python_roots=roots,
        full_web=web and not web_sources,
        web_sources=web_sources,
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
        current: list[str],
        changes: tuple[tuple[str, ...], ...] = (),
        base: str | None = None,
    ) -> None:
        """Keep legacy calls unchanged when no structured provenance is available."""
        if gate:
            execute_gate(current, changes=changes, base=base)
        else:
            execute(current)

    if not groups:
        with project_environment(Path.cwd()):
            execute_current(paths)
        return
    for group in groups:
        if isinstance(group, tuple):
            group = PushedGroup(*group)
        if not group.paths:
            continue
        with (
            _pushed_tree(group.sha) as tree,
            _working_directory(tree),
            project_environment(tree),
        ):
            # Renames for rename admission, deletions for a module gone with its readers
            recorded = tuple(
                change for change in group.changes if change[0].startswith(("R", "D"))
            )
            execute_current(group.paths, recorded, group.base)


def selected_tests_for_head(groups: list[PushedGroup], sha: str) -> list[str]:
    """Select the same Python targets the gate will use for one pushed tree."""
    group = next((group for group in groups if group.sha == sha), None)
    if group is None or group.base is None:
        raise ValueError("push has no matching change provenance")
    with _pushed_tree(sha) as tree, _working_directory(tree), project_environment(tree):
        recorded = tuple(
            change for change in group.changes if change[0].startswith(("R", "D"))
        )
        roots, _, _ = touched_surfaces(group.paths, changes=recorded, base=group.base)
        changed_tests = [
            path
            for path in group.paths
            if test_kind(path) == "python" and Path(path).is_file()
        ]
        selected = [
            path
            for target in [*roots, *changed_tests]
            for path in test_files(target)
            if Path(path).is_file()
        ]
    return list(dict.fromkeys(selected))


def main() -> int:
    """What the hook asked for: a classification, a collection, or the gate's run of
    the selected surfaces, each on the tree the push names."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--classify", action="store_true")
    parser.add_argument("--collect", nargs=2, metavar=("REMOTE", "UPDATES_FILE"))
    parser.add_argument("--gate-label", action="store_true")
    parser.add_argument("--gate-targets", action="store_true")
    parser.add_argument("--has-paths", action="store_true")
    parser.add_argument("--label", action="store_true")
    parser.add_argument("--production", action="store_true")
    parser.add_argument("--run-gate", action="store_true")
    parser.add_argument("--selected-tests", metavar="SHA")
    parser.add_argument("paths_file", type=Path)
    args = parser.parse_args()
    if args.collect:
        remote_name, updates_file = args.collect
        return collect_paths(remote_name, Path(updates_file), args.paths_file)
    paths, groups = read_manifest(args.paths_file)
    if args.selected_tests:
        with contextlib.redirect_stdout(sys.stderr):
            selected = selected_tests_for_head(groups, args.selected_tests)
        print(json.dumps(selected))
        return 0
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
        # One bounded pass over the gate's own names: a folder whose owner is gone is
        # leftover, and no other checkout's is ever considered.
        prune_gate_temp_dirs()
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
