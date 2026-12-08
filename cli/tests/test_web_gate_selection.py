"""Which web tests the pre-push gate runs for a push that changes `web/`."""

import subprocess
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate

VITEST = ["pnpm", "--dir", "web", "exec", "vitest"]
FULL = [*VITEST, "run"]
RELATED = [*VITEST, "related", "--run"]
# Every way a web test opens files itself, and two tests that open none.
TESTS = {
    "a.test.ts": 'import { a } from "./a";\n',
    "actual.test.ts": 'const fs = await vi.importActual<object>("node:fs");\n',
    "bare-actual.test.ts": 'await vi.importActual<Record<string, unknown>>("fs");\n',
    "globs.test.ts": 'const pages = import.meta.glob("./*.ts");\n',
    "lints.test.ts": 'import { ESLint } from "eslint";\n',
    "loads.test.ts": 'import { createRequire } from "node:module";\n',
    "names-fs.test.ts": 'const kind = "fs";\n',
    "reads.test.ts": 'import { existsSync } from "node:fs";\n',
    "requires.test.ts": 'const fs = require("fs/promises");\n',
    "snapshots.test.ts": 'await expect(text).toMatchFileSnapshot("./a.d.mts");\n',
    "spawns.test.ts": 'const child = await import("node:child_process");\n',
    "types.test.ts": 'import ts from "typescript";\n',
}
NAMES = [name.removesuffix(".test.ts") for name in TESTS]
OPENS_FILES = sorted(f"src/{name}.test.ts" for name in set(NAMES) - {"a", "names-fs"})


def _write(tree: Path, files: dict[str, str]) -> None:
    """Write *files* under *tree*."""
    for name, text in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)


def _git(tree: Path, *command: str) -> str:
    """Run git in *tree* as a fixed test author."""
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(
        ["git", *identity, *command],
        cwd=tree,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout with one web source and the web tests above."""
    tests = {f"web/src/{name}": text for name, text in TESTS.items()}
    _write(tmp_path, {"web/src/a.ts": "export const a = 1;\n", **tests})
    (tmp_path / "web/node_modules").mkdir()
    monkeypatch.chdir(tmp_path)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    return tmp_path


def _vitest_runs(monkeypatch: pytest.MonkeyPatch, paths: list[str]) -> list[list[str]]:
    """The vitest commands the gate would run for *paths*."""
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", lambda command, **_: commands.append(command))
    monkeypatch.setattr(gate, "_run_shared_contracts", lambda _completion: None)
    gate.execute_gate(paths)
    return [command for command in commands if command[:5] == VITEST]


def test_a_web_source_change_runs_related_tests_and_tests_that_open_files(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One `vitest related` run takes the source and every test no import leads to."""
    assert _vitest_runs(monkeypatch, ["web/src/a.ts"]) == [
        [*RELATED, "src/a.ts", *OPENS_FILES]
    ]


def test_changed_web_tests_and_tests_naming_an_outside_file_join_the_run(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed test and a reader of a changed outside file run once, in that run."""
    _write(
        tree,
        {
            "web/src/names.test.ts": 'const file = "services/api/openapi.yaml";\n',
            "services/api/openapi.yaml": "openapi: 3.1.0\n",
        },
    )
    paths = ["web/src/a.ts", "web/src/a.test.ts", "services/api/openapi.yaml"]
    assert _vitest_runs(monkeypatch, paths) == [
        [*RELATED, "src/a.ts", "src/a.test.ts", "src/names.test.ts", *OPENS_FILES]
    ]


def test_a_mixed_push_passes_outside_modules_the_web_can_import(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero's sources reach web tests by import alone, so `related` gets them too."""
    outside = ["services/zero/src/queries.ts", "packages/core/policy.json"]
    _write(tree, {name: "{}\n" for name in outside})
    _write(tree, {"docs/note.md": "# note\n"})
    runs = _vitest_runs(monkeypatch, ["web/src/a.ts", *outside, "docs/note.md"])
    assert runs == [
        [
            *RELATED,
            "src/a.ts",
            "../services/zero/src/queries.ts",
            "../packages/core/policy.json",
            *OPENS_FILES,
        ]
    ]


@pytest.mark.parametrize(
    "setting",
    [
        "web/package.json",
        "web/pnpm-lock.yaml",
        "web/pnpm-workspace.yaml",
        "web/vitest.config.mts",
        "web/vitest.setup.ts",
        "web/tsconfig.json",
        "web/zero-runtime-aliases.mjs",
        "web/next.config.ts",
        "web/scripts/tool.mjs",
        "web/scripts/package.json",
        "web/components.json",
        "web/tsconfig.build.json",
    ],
)
def test_a_web_path_outside_web_src_keeps_the_full_suite(
    tree: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """A build or test setting, and the JSON that configures it, runs the full suite."""
    _write(tree, {setting: "{}\n"})
    assert _vitest_runs(monkeypatch, ["web/src/a.ts", setting]) == [FULL]


def test_a_data_json_outside_web_src_runs_related_tests(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A JSON data file reaches its tests by import or through a module that reads it,
    so the gate sends it to `vitest related` with each file-opening module (STA-483)."""
    _write(
        tree,
        {
            "web/rest-inventory.json": "{}\n",
            "web/scripts/rest-inventory.mjs": (
                'import { readFileSync } from "node:fs";\n'
                'export const read = () => readFileSync("rest-inventory.json");\n'
            ),
            "web/scripts/rest-inventory.test.mjs": (
                'import { mkdtempSync } from "node:fs";\n'
                'import { read } from "./rest-inventory.mjs";\n'
            ),
        },
    )
    _git(tree, "add", "-A")
    assert _vitest_runs(monkeypatch, ["web/rest-inventory.json"]) == [
        [
            *RELATED,
            "rest-inventory.json",
            "scripts/rest-inventory.mjs",
            *OPENS_FILES,
            "scripts/rest-inventory.test.mjs",
        ]
    ]


def _pushed_paths(
    tree: Path, source: str, operation: str, edits: dict[str, str]
) -> list[str]:
    """What the hook collects for a push that deletes or renames *source*."""
    body = "{}\n" if source.endswith(".json") else "export const old = 1;\n" * 4
    _write(tree, {source: body})
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "base")
    base = _git(tree, "rev-parse", "HEAD")
    _git(tree, "update-ref", "refs/remotes/origin/main", base)
    _git(tree, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    if operation == "delete":
        _git(tree, "rm", "-q", source)
    else:
        renamed = Path(source).name.replace("old", "new")
        _git(tree, "mv", source, str(Path(source).with_name(renamed)))
    _write(tree, edits)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", operation)
    head = _git(tree, "rev-parse", "HEAD")
    updates = tree / ".git/updates"
    updates.write_text(f"refs/heads/topic {head} refs/heads/topic {base}\n")
    manifest = tree / ".git/paths.json"
    assert gate.collect_paths("origin", updates, manifest) == 0
    paths, _groups = gate.read_manifest(manifest)
    assert source in paths
    return paths


@pytest.mark.parametrize(
    "source",
    ["web/src/old.ts", "services/zero/src/old.ts", "services/zero/src/old.mts"],
)
@pytest.mark.parametrize("operation", ["delete", "rename"])
def test_a_deleted_or_renamed_module_keeps_the_full_suite(
    tree: Path, monkeypatch: pytest.MonkeyPatch, operation: str, source: str
) -> None:
    """No import graph leads from a missing file, so the pushed paths run everything."""
    paths = _pushed_paths(tree, source, operation, {"web/src/a.ts": "const a = 2;\n"})
    monkeypatch.setattr(gate, "touched_surfaces", lambda *_a, **_k: ([], True, []))
    assert _vitest_runs(monkeypatch, paths) == [FULL]


@pytest.mark.parametrize("operation", ["delete", "rename"])
def test_a_deleted_or_renamed_data_json_keeps_the_full_suite(
    tree: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A data JSON that left the tree is still read at run time, so nothing narrows."""
    paths = _pushed_paths(
        tree, "web/old-inventory.json", operation, {"web/src/a.ts": "const a = 2;\n"}
    )
    assert _vitest_runs(monkeypatch, paths) == [FULL]


def test_a_deleted_web_test_keeps_the_narrow_run(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removed test has nothing left to run and changes no other test."""
    assert _vitest_runs(monkeypatch, ["web/src/a.ts", "web/src/gone.test.ts"]) == [
        [*RELATED, "src/a.ts", *OPENS_FILES]
    ]


@pytest.mark.parametrize("operation", ["delete", "rename"])
def test_a_deleted_or_renamed_web_test_alone_runs_the_full_suite(
    tree: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A test that left the tree is a web change, which never passes on nothing."""
    paths = _pushed_paths(tree, "web/src/old.test.ts", operation, {})
    assert _vitest_runs(monkeypatch, paths) == [FULL]


def test_a_renamed_web_test_is_still_linted_beside_the_full_suite(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `make` target lints a test-only push, so the gate keeps linting the file."""
    paths = _pushed_paths(tree, "web/src/old.test.ts", "rename", {})
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", lambda command, **_: commands.append(command))
    monkeypatch.setattr(gate, "_run_shared_contracts", lambda _completion: None)
    gate.execute_gate(paths)
    lint = ["pnpm", "--dir", "web", "exec", "eslint", "--", "src/new.test.ts"]
    assert lint in commands
    assert FULL in commands


def test_a_deleted_web_test_beside_a_changed_one_runs_the_full_suite(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no changed module to narrow by, a removal runs everything."""
    _write(tree, {"web/src/kept.test.ts": 'import { a } from "./a";\n'})
    paths = ["web/src/gone.test.ts", "web/src/kept.test.ts"]
    assert _vitest_runs(monkeypatch, paths) == [FULL]


# A helper no changed file imports, and the only test that reaches its data.
HELPED = {
    "web/src/helper.ts": 'import { readFileSync } from "node:fs";\n'
    'export const read = (name: string) => readFileSync(name, "utf8");\n',
    "web/src/helped.test.ts": 'import { read } from "./helper";\n',
}


@pytest.mark.parametrize("suffix", ["json", "md", "css"])
def test_data_read_through_an_imported_helper_reaches_its_tests(
    tree: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """No import leads to the data, so `related` also gets the module that reads."""
    _write(tree, {f"web/src/data.{suffix}": "1\n", **HELPED})
    _git(tree, "add", "-A")
    assert _vitest_runs(monkeypatch, [f"web/src/data.{suffix}"]) == [
        [*RELATED, f"src/data.{suffix}", "src/helper.ts", *OPENS_FILES]
    ]


def test_a_changed_reader_module_is_passed_once(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The changed module is already a `related` input."""
    _write(tree, HELPED)
    _git(tree, "add", "-A")
    assert _vitest_runs(monkeypatch, ["web/src/helper.ts"]) == [
        [*RELATED, "src/helper.ts", *OPENS_FILES]
    ]


def test_reader_modules_come_from_the_whole_tree_without_vitest_configs(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vitest runs every test for the config or its imports, so neither goes along."""
    _write(
        tree,
        {
            "services/zero/src/launch.ts": 'import cp from "node:child_process";\n',
            "web/scripts/tool.mjs": 'import fs from "node:fs";\n',
            "web/src/plain.ts": 'export const kind = "fs";\n',
            "services/zero/tests/launch.test.ts": 'import fs from "node:fs";\n',
            "web/vitest.config.mts": 'import module from "node:module";\n'
            'import { aliases } from "./aliases.mjs";\n',
            "web/aliases.mjs": 'import path from "node:module";\n',
        },
    )
    _git(tree, "add", "-A")
    assert _vitest_runs(monkeypatch, ["web/src/a.ts"]) == [
        [
            *RELATED,
            "src/a.ts",
            "../services/zero/src/launch.ts",
            "scripts/tool.mjs",
            *OPENS_FILES,
        ]
    ]
