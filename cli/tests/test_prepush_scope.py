"""Pre-push plans exclude unrelated checks while retaining affected owners."""

import ast
import fnmatch
import json
import os
import re
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from cli.tests.test_compile_graph import REAL_COMPILE_GRAPH, _use_graph
from cli.tests.test_pnpm_modules_purge import _workspaces
from scripts import run_touched_tests as gate

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _empty_compile_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every selection here an empty Motion graph, whatever tsc this machine has;
    a test of the graph itself puts `REAL_COMPILE_GRAPH` back."""
    monkeypatch.setattr(
        gate, "compile_graph", lambda root, tsconfig, install: frozenset()
    )


def _commit(repo: Path, files: dict[str, str]) -> str:
    """Write *files* into *repo*, commit them, and return the commit."""
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run(
        [*git, "-c", "commit.gpgsign=false", "commit", "-qm", "c"], check=True
    )
    return subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


VISIBLE = "services/api/src/ge_api/visibility.py"
VISIBILITY = (
    "LIMIT = 1\n\n\nclass Row:\n    name: str\n\n    def key(self):\n"
    "        return 1\n\n\ndef count():\n    return LIMIT\n"
)
ROUNDS = "services/api/tests/test_rounds.py"
ROUNDS_TEXT = (
    "from ge_api.visibility import LIMIT, Row, count\n\n\n"
    "def test_rounds():\n    assert count() == LIMIT and Row().key()\n"
)


def _write(tree: Path, files: dict[str, str]) -> None:
    """Write *files* under *tree*, creating their folders."""
    for name, text in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)


def _facts(files: dict[str, str]) -> dict[str, dict[str, Any]]:
    """The surface map's facts for the Python of *files*, extracted in memory."""
    return {
        path: gate.surface_map.extract(text, gate.surface_map.package_of(path))
        for path, text in files.items()
        if path.endswith(".py")
    }


def _scans_of(guard: str) -> str:
    """The real *guard*'s `SCANS` statement, so a stub declares what the guard reads."""
    text = (ROOT / guard).read_text()
    statement = next(
        node
        for node in ast.parse(text).body
        if isinstance(node, ast.Assign)
        and any(getattr(target, "id", None) == "SCANS" for target in node.targets)
    )
    return f"{ast.get_source_segment(text, statement)}\n"


def _memory_map(
    monkeypatch: pytest.MonkeyPatch,
    tree: Path,
    files: dict[str, str],
    before: dict[str, str] | None = None,
) -> None:
    """Answer the surface map from *files*; *before* is the base text."""
    facts = _facts(files)
    (tree / ".git").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        gate.surface_map, "cache_path", lambda root: Path(root) / ".git" / "facts.json"
    )
    monkeypatch.setattr(
        gate.surface_map, "read_facts", lambda *_args: (facts, len(facts))
    )
    monkeypatch.setattr(
        gate.surface_map,
        "_show",
        lambda _tree, revision, path: (
            files.get(path) if revision == "HEAD" else (before or {}).get(path)
        ),
    )


def _tracked(monkeypatch: pytest.MonkeyPatch, paths: list[str]) -> None:
    """Answer Git's tracked-file listing with *paths*; any other read is a bug."""

    def read(command: list[str]) -> bytes:
        """List *paths* for `ls-files` as its pathspec asks; refuse other reads."""
        if "ls-files" not in command:
            raise RuntimeError(f"the fixture answers no such Git read: {command}")
        specs = command[command.index("--") + 1 :] if "--" in command else []
        assert not any(spec.startswith(":") for spec in specs), specs
        chosen = [
            path
            for path in paths
            if not specs
            or any(
                fnmatch.fnmatchcase(path, spec)
                or path == spec
                or path.startswith(spec.rstrip("/") + "/")
                for spec in specs
            )
        ]
        return b"".join(os.fsencode(f"{path}\0") for path in chosen)

    monkeypatch.setattr(gate, "_git_output", read)


def _name_search(monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    """Answer the deletion's whole-word search from the needles and pathspecs it sends,
    so a dropped `-w` or exclusion changes the result, as Git's would."""
    run = subprocess.run

    def search(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        """Find whole-word needles in *files* outside the excluded pathspecs."""
        if "grep" not in argv:
            return run(argv, **kwargs)
        assert "-w" in argv, argv
        assert "-F" in argv, argv
        needles = [
            argv[index + 1] for index, arg in enumerate(argv[:-1]) if arg == "-e"
        ]
        after = argv[argv.index("--") + 1 :] if "--" in argv else []
        roots = [arg for arg in after if not arg.startswith(":(exclude)")]
        excluded = [
            arg[len(":(exclude)") :] for arg in after if arg.startswith(":(exclude)")
        ]

        def under(name: str) -> bool:
            """Whether a positive pathspec searches *name*."""
            return any(
                root == "." or name == root or name.startswith(root + "/")
                for root in roots
            )

        def drops(name: str, rule: str) -> bool:
            """Whether Git's *rule* covers *name*: a folder at a component boundary."""
            if any(char in rule for char in "*?["):
                return fnmatch.fnmatch(name, rule)
            rule = rule.rstrip("/")
            return name == rule or name.startswith(rule + "/")

        hits = [
            name
            for name, text in files.items()
            if under(name)
            and not any(drops(name, rule) for rule in excluded)
            and any(
                re.search(
                    rf"(?<![A-Za-z0-9_]){re.escape(needle)}(?![A-Za-z0-9_])", text
                )
                for needle in needles
            )
        ]
        return subprocess.CompletedProcess(
            argv,
            0 if hits else 1,
            b"".join(
                os.fsencode(hit) + (b"\0" if "-z" in argv else b"\n") for hit in hits
            ),
            b"",
        )

    monkeypatch.setattr(gate.subprocess, "run", search)


def _no_pick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the selection a map that chose nothing, as an unread tree's does."""
    picked = gate.surface_map.Picked(gate.surface_map.NO_MAP, [], {}, 0, 0.0)
    monkeypatch.setattr(gate.surface_map, "pick", lambda *_args: picked)


def _clear_scans() -> None:
    """Forget every scan a previous selection cached, whatever helpers were added."""
    for helper in vars(gate).values():
        clear = getattr(helper, "cache_clear", None)
        if callable(clear):
            clear()


def _quiet(monkeypatch: pytest.MonkeyPatch, *, naming: bool = True) -> None:
    """Answer the scans with nothing, for a case testing a row or a name scan."""
    if naming:
        monkeypatch.setattr(gate, "_suites_naming", lambda _path: [])
    monkeypatch.setattr(gate, "launchers_starting", lambda _path: [])
    monkeypatch.setattr(gate, "launchers_reading", lambda _path: [])
    monkeypatch.setattr(gate, "import_readers", lambda _path: [])
    monkeypatch.setattr(gate, "_pytest_plugin_importers", lambda _tree: {})
    monkeypatch.setattr(gate, "_pytest_plugin_readers", lambda _path: [])


def _manifest(
    tree: Path, paths: list[str], changes: list[list[str]], sha: str = "a" * 40
) -> Path:
    """Write the version 2 manifest the hook collects for one pushed revision."""
    file = tree / ".manifest.json"
    file.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [
                    {
                        "sha": sha,
                        "paths": paths,
                        "base": "b" * 40,
                        "changes": changes,
                    }
                ],
            }
        )
    )
    return file


def _fixture(
    monkeypatch: pytest.MonkeyPatch,
    tree: Path,
    files: dict[str, str],
    before: dict[str, str] | None = None,
    tracked: list[str] | None = None,
    *,
    run_in: bool = True,
) -> None:
    """Write *files*, answer Git and the map from them, and run in *tree*."""
    _write(tree, files)
    _tracked(monkeypatch, list(files) if tracked is None else tracked)
    _memory_map(monkeypatch, tree, files, before)
    if run_in:
        monkeypatch.chdir(tree)


def _gate_tree(
    monkeypatch: pytest.MonkeyPatch, tree: Path
) -> list[tuple[list[str], dict]]:
    """Run the gate on *tree* with every command captured, no worktree or venv."""
    selected: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(gate, "_pushed_tree", lambda _sha: nullcontext(tree))
    monkeypatch.setattr(gate, "project_environment", lambda _tree: nullcontext({}))
    monkeypatch.setattr(gate, "production_gate", lambda paths: ("", ""))
    monkeypatch.setattr(
        gate, "execute", lambda paths, **kwargs: selected.append((paths, kwargs))
    )
    return selected


@pytest.mark.parametrize(
    "declaration",
    [
        'pytest_plugins = "scripts.lanes.lane_plugin.rss_budget"',
        'pytest_plugins = ["scripts.lanes.lane_plugin.rss_budget"]',
        'pytest_plugins = ("scripts.lanes.lane_plugin.rss_budget",)',
        'pytest_plugins: list[str] = ["scripts.lanes.lane_plugin.rss_budget"]',
    ],
)
def test_pytest_plugin_declarations_select_conftest_suite_after_change_and_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declaration: str
) -> None:
    """A nested pytest plugin links its conftest's suite even when deleted."""
    plugin = "scripts/lanes/lane_plugin/rss_budget.py"
    suite = "services/api/tests/flows"
    files = {
        plugin: "VALUE = 1\n",
        f"{suite}/conftest.py": declaration + "\n",
        f"{suite}/test_flow.py": "def test_flow(): pass\n",
        "services/worker/tests/test_other.py": "def test_other(): pass\n",
    }
    _write(tmp_path, files)
    _no_pick(monkeypatch)
    monkeypatch.chdir(tmp_path)
    for deleted in (False, True):
        _tracked(
            monkeypatch, [path for path in files if not (deleted and path == plugin)]
        )
        if deleted:
            _clear_scans()
        roots, _, _ = gate.touched_surfaces([plugin])
        assert suite in roots
        assert "services/worker/tests/test_other.py" not in roots


def test_a_scripts_module_is_linked_as_a_plugin_by_its_stem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `-p tool` declaration links `scripts/lanes/tool.py` by its bare stem."""
    plugin = "scripts/lanes/tool.py"
    reader = "services/api/tests/test_tool_plugin.py"
    files = {plugin: "VALUE = 1\n", reader: 'pytest_plugins = ["tool"]\n'}
    _fixture(monkeypatch, tmp_path, files)
    assert gate._pytest_plugin_importers(str(tmp_path)) == {plugin: frozenset({reader})}


def test_a_scripts_module_loaded_by_its_stem_keeps_its_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `-p stem` declaration for a scripts/ module still selects its suite."""
    plugin = "scripts/lanes/tool.py"
    reader = "services/api/tests/test_tool_plugin.py"
    other = "services/api/tests/test_other.py"
    files = {plugin: "VALUE = 1\n", reader: 'pytest_plugins = ["tool"]\n'}
    files[other] = "def test_other(): pass\n"
    # The module is gone from Git's listing, as a deleted plugin's is, so only its
    # declared stem names it; discovery by tracked module would hide that.
    _fixture(monkeypatch, tmp_path, files, tracked=[reader, other])
    _no_pick(monkeypatch)
    assert gate._pytest_plugin_readers(plugin) == [reader]


def test_a_mapped_source_file_selects_the_tests_aimed_at_it_not_its_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The counts fix's shape: one API service file runs the one file that calls it."""
    files = {
        VISIBLE: VISIBILITY.replace("return LIMIT", "return LIMIT + 1"),
        ROUNDS: ROUNDS_TEXT,
        "services/api/tests/test_uploads.py": "def test_uploads(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files, tracked=sorted(files))
    roots, _, _ = gate.touched_surfaces([VISIBLE])
    assert roots == ["services/api/tests/test_rounds.py"]


def test_each_selection_remaps_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planning and admission share one map, built afresh for each selection."""
    files = {VISIBLE: VISIBILITY, ROUNDS: ROUNDS_TEXT}
    _fixture(monkeypatch, tmp_path, files)
    calls: list[str] = []
    pick = gate.surface_map.pick

    def counted(*args, **kwargs):
        """Count map builds without replacing them."""
        calls.append("pick")
        return pick(*args, **kwargs)

    monkeypatch.setattr(gate.surface_map, "pick", counted)
    for _ in range(2):
        assert gate.touched_surfaces([VISIBLE])[0] == [ROUNDS]
    assert calls == ["pick", "pick"]


def test_import_scans_parse_each_content_and_package_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Overlapping scans reuse imports while edits and packages stay distinct."""
    source = f"# {tmp_path}\nfrom . import model\n"
    parsed: list[str] = []
    parse = gate.ast.parse

    def counted(text: str, filename: str = "<unknown>", mode: str = "exec") -> ast.AST:
        """Record the source parsed without replacing Python's syntax parser."""
        parsed.append(text)
        return parse(text, filename, mode)

    monkeypatch.setattr(gate.ast, "parse", counted)
    for _ in range(3):
        assert gate._imported(source, "first") == {"first", "first.model"}
    assert gate._imported(source, "second") == {"second", "second.model"}
    changed = source.replace("model", "other")
    assert gate._imported(changed, "first") == {"first", "first.other"}
    assert parsed == [source, source, changed]


@pytest.mark.parametrize(
    "text",
    [
        "import os\n\n\n"
        + VISIBILITY.replace("    return L", "    # tuned\n    return L"),
        VISIBILITY.replace(
            "return 1\n", "return 1\n\n    def size(self):\n        return 2\n"
        ),
        VISIBILITY + "\n\ndef total():\n    return count()\n",
        VISIBILITY + "\n\nCAP = 3\n\n\nclass Col:\n    width: int\n",
        VISIBILITY + "\n\n@router.get('/total')\ndef total():\n    return count()\n",
    ],
)
def test_new_defs_imports_and_comments_select_no_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Purely added code and comments change nothing an existing test can see."""
    files = {VISIBLE: text, ROUNDS: ROUNDS_TEXT}
    _fixture(monkeypatch, tmp_path, files, before={VISIBLE: VISIBILITY})
    roots, _, unknown = gate.touched_surfaces([VISIBLE], base="base")
    assert (roots, unknown) == ([], [])


@pytest.mark.parametrize(
    "text",
    [
        VISIBILITY.replace("LIMIT = 1", "LIMIT = 2"),
        VISIBILITY.replace("    name: str\n", "    name: str\n    size: int\n"),
        VISIBILITY + "\n\nprint(LIMIT)\n",
        VISIBILITY.replace("LIMIT = 1\n\n\n", ""),
        VISIBILITY.replace("def count():", "@cache\ndef count():"),
        VISIBILITY.replace("def count():", "def count(cap=2):"),
        VISIBILITY.replace("    def key", "    @property\n    def key"),
    ],
)
def test_a_change_to_existing_code_selects_the_tests_aimed_at_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """A changed constant, field, decorator or default selects the file's tests."""
    files = {VISIBLE: text, ROUNDS: ROUNDS_TEXT}
    _fixture(monkeypatch, tmp_path, files, before={VISIBLE: VISIBILITY})
    roots, _, _ = gate.touched_surfaces([VISIBLE], base="base")
    assert roots == [ROUNDS]


def test_a_test_that_starts_python_selects_on_what_its_child_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child runs its `-m`, script and `-c` imports; deeper ones pass through."""
    launch = "import subprocess, sys\n\n\ndef test_it():\n    subprocess.run({})\n"
    files = {
        "services/worker/src/ge_worker/main.py": "from ge_api import visibility\n",
        "scripts/warm.py": "import ge_api.visibility\n",
        # An eval snapshot shares the name, and `git ls-files` lists it first.
        "packages/plugins/demo/evals/case/scripts/warm.py": "VALUE = 1\n",
        "services/worker/tests/test_restart.py": launch.format(
            "[sys.executable, '-m', 'ge_worker.main']"
        ),
        "cli/tests/test_warm.py": launch.format("[sys.executable, 'warm.py']"),
        "services/api/scripts/rebuild.py": "from ge_api.visibility import count\n",
        "services/api/tests/test_rebuild.py": launch.format(
            "[sys.executable, 'rebuild.py']"
        ),
        "services/worker/tests/test_snippet.py": launch.format(
            "[sys.executable, '-c', 'from ge_api.visibility import count']"
        ),
        "services/worker/tests/test_inline.py": launch.format(
            "[sys.executable, '-c', 'print(1)']"
        ),
        "services/api/tests/test_router_load.py": (
            "import subprocess, sys\n\n\ndef test_it():\n    name = 'visibility'\n"
            '    program = f"""\nimport sys\nfrom ge_api import {name}\n"""\n'
            "    subprocess.run([sys.executable, '-c', program])\n"
        ),
    }
    files[VISIBLE] = VISIBILITY.replace("return LIMIT", "return LIMIT + 1")
    files[ROUNDS] = ROUNDS_TEXT
    _fixture(monkeypatch, tmp_path, files, tracked=sorted(files))
    roots, _, _ = gate.touched_surfaces([VISIBLE])
    assert roots == [
        "services/api/tests/test_router_load.py",
        "services/worker/tests/test_snippet.py",
        "services/api/tests/test_rounds.py",
    ]
    assert gate.launchers_starting("scripts/warm.py") == ["cli/tests/test_warm.py"]
    assert gate.launchers_starting("services/worker/src/ge_worker/main.py") == [
        "services/worker/tests/test_restart.py"
    ]


def test_a_named_script_is_the_repo_roots_or_the_tests_own_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every `scripts/` folder gives its files one module name, so a `.py` name or glob
    a test passes its child Python is the repo root's or its own package's (STA-482)."""
    launch = (
        "import subprocess, sys\nfrom pathlib import Path\n\n\ndef test_it():\n"
        "    subprocess.run([sys.executable, Path(__file__).parent / {!r}])\n"
    )
    files = {
        "scripts/tally.py": "VALUE = 1\n",
        "packages/plugins/demo/src/scripts/tally.py": "VALUE = 2\n",
        "packages/plugins/other/src/scripts/tally.py": "VALUE = 3\n",
        "cli/tests/test_tally.py": launch.format("tally.py"),
        # Split, or the gate's scan of this file reads a glob of every repo-root script.
        "cli/tests/test_every_script.py": launch.format("*.p" + "y"),
        "packages/plugins/demo/tests/test_tally.py": launch.format(
            "../src/scripts/tally.py"
        ),
    }
    _fixture(monkeypatch, tmp_path, files)
    # Review (STA-482), shown invalid: a name resolves to the root's script and the
    # test's own package's, as approved, so demo's test also starts the root file; that
    # only adds tests, and no package in the repo has a script named like a root one.
    assert gate.launchers_starting("scripts/tally.py") == [
        "cli/tests/test_every_script.py",
        "cli/tests/test_tally.py",
        "packages/plugins/demo/tests/test_tally.py",
    ]
    assert gate.launchers_starting("packages/plugins/demo/src/scripts/tally.py") == [
        "packages/plugins/demo/tests/test_tally.py"
    ]
    assert gate.launchers_starting("packages/plugins/other/src/scripts/tally.py") == []
    assert gate.launchers_reading("packages/plugins/other/src/scripts/tally.py") == []


def test_a_module_deleted_but_still_indexed_does_not_stop_the_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git ls-files` still lists a file deleted from the tree but not the index."""
    files = {
        "services/worker/src/ge_worker/main.py": "from ge_api import visibility\n",
        "services/worker/tests/test_restart.py": (
            "import subprocess, sys\n\n\ndef test_it():\n"
            "    subprocess.run([sys.executable, '-m', 'ge_worker.main'])\n"
        ),
    }
    _fixture(monkeypatch, tmp_path, files, tracked=[VISIBLE, *files])
    roots, _, _ = gate.touched_surfaces([VISIBLE])
    assert "services/worker/tests/test_restart.py" in roots


def test_an_import_time_change_selects_readers_in_every_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader in another package runs too, and no suite runs whole."""
    cross = "services/worker/tests/test_cross.py"
    files = {
        VISIBLE: VISIBILITY.replace("LIMIT = 1", "LIMIT = 2"),
        ROUNDS: ROUNDS_TEXT,
        cross: "from ge_api.visibility import LIMIT\n",
    }
    _fixture(monkeypatch, tmp_path, files, before={VISIBLE: VISIBILITY})
    roots, _, _ = gate.touched_surfaces([VISIBLE], base="base")
    assert roots == [
        "services/api/tests/test_rounds.py",
        "services/worker/tests/test_cross.py",
    ]


def test_committed_deletion_keeps_its_surviving_import_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removed module's import still links the test that imports it."""
    source = "services/api/src/ge_api/gone.py"
    test = "services/api/tests/test_gone.py"
    files = {test: "from ge_api.gone import VALUE\n"}
    _fixture(monkeypatch, tmp_path, files, before={source: "VALUE = 1\n"})
    changes = (("D", source),)
    roots, web, unknown = gate.touched_surfaces([source], changes=changes, base="base")
    assert roots == [test]
    assert web is False
    assert unknown == []


@pytest.mark.parametrize("changed,renamed_test", [(False, False), (True, True)])
def test_rename_manifest_executes_only_the_updated_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
    renamed_test: bool,
) -> None:
    """A pushed rename runs the reader it updated, in the tree its own sha names."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    named = "services/api/tests/test_constants.py"
    renamed = "services/api/tests/test_renamed.py"
    reader = renamed if renamed_test else named
    body = (
        "from ge_api.current_ü import VALUE_1\n\n\ndef test_value():\n"
        f"    assert VALUE_1 == {2 if changed else 1}\n"
    )
    files = {new: f"VALUE_1 = {2 if changed else 1}\n", reader: body}
    before = {old: "VALUE_1 = 1\n"}
    if renamed_test:
        before[named] = "def test_unrelated(): pass\n"
    _fixture(monkeypatch, tmp_path, files, before=before, run_in=False)
    status = "R087" if changed else "R100"
    changes = [[status, old, new]]
    paths = [old, new]
    if renamed_test:
        changes.append(["R087", named, renamed])
        paths += [named, renamed]
    manifest = _manifest(tmp_path, paths, changes, sha="c" * 40)
    selected = _gate_tree(monkeypatch, tmp_path)
    asked: list[str] = []

    def pushed(sha: str):
        """Record the revision whose tree the gate was told to test."""
        asked.append(sha)
        return nullcontext(tmp_path)

    monkeypatch.setattr(gate, "_pushed_tree", pushed)
    paths, groups = gate.read_manifest(manifest)
    gate.execute_groups(paths, groups, gate=True)
    assert selected[0][1]["python_roots"] == [reader]
    assert selected[0][0] == paths
    assert asked == ["c" * 40]


def test_rename_records_keep_their_git_status_and_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Git's status, both rename paths and a path with a tab and newline survive."""
    records = b"R100\0old.py\0new.py\0M\0tab\tname\n.py\0D\0gone.py\0"
    monkeypatch.setattr(gate, "_git_output", lambda _command: records)
    assert gate._diff_changes("base", "head") == (
        ("R100", "old.py", "new.py"),
        ("M", "tab\tname\n.py"),
        ("D", "gone.py"),
    )
    monkeypatch.setattr(gate, "_git_output", lambda _command: b"R100\0old.py\0")
    with pytest.raises(RuntimeError, match="truncated"):
        gate._diff_changes("base", "head")


def test_collect_paths_records_each_groups_base_and_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pushed revision keeps its base, its change records and its paths."""
    updates = tmp_path / "updates"
    manifest = tmp_path / "paths.json"
    sha = "a" * 40
    updates.write_text(f"refs/heads/topic {sha} refs/heads/topic {'0' * 40}\n")
    monkeypatch.setattr(gate, "_remote_base", lambda *_args: "b" * 40)
    monkeypatch.setattr(
        gate,
        "_diff_changes",
        lambda *_args: (("R100", "old.py", "new.py"), ("M", ".gitignore")),
    )
    assert gate.collect_paths("origin", updates, manifest) == 0
    assert json.loads(manifest.read_text()) == {
        "version": 2,
        "groups": [
            {
                "sha": sha,
                "paths": ["old.py", "new.py"],
                "base": "b" * 40,
                "changes": [["R100", "old.py", "new.py"], ["M", ".gitignore"]],
            }
        ],
    }


@pytest.mark.parametrize("operation", ["rename", "copy"])
def test_unmapped_rename_or_copy_still_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """An unlinked replacement keeps admission fail-closed."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    files = {new: "VALUE_1 = 1\n"}
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    status = "R100" if operation == "rename" else "C100"
    manifest = _manifest(tmp_path, [old, new], [[status, old, new]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert new in str(failure.value)
    assert selected == []


def test_a_module_deleted_with_its_readers_is_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing imports or names the gone module but a note, so the push goes on."""
    old = "services/api/src/ge_api/legacy_ü.py"
    kept = {
        "services/api/src/ge_api/__init__.py": "",
        "docs/history.md": "`ge_api.legacy_ü` wrote the floors.\n",
        "infra/sibling.sh": "python -m ge_api.legacy_ü_two\n",
        "okf/attestations/old.yaml": 'details: "Read legacy_ü.py."\n',
    }
    _fixture(monkeypatch, tmp_path, kept, before={old: "VALUE_1 = 1\n"})
    _name_search(monkeypatch, kept)
    manifest = _manifest(tmp_path, [old], [["D", old]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    gate.execute_groups(paths, groups, gate=True)
    assert [chosen for chosen, _kwargs in selected] == [paths]
    assert old in paths
    # The same push with no status record, as a legacy manifest gives it, is refused.
    with pytest.raises(ValueError, match="unmapped code"):
        gate.execute_gate(paths, base=groups[0].base)


def test_a_deleted_module_stays_refused_when_the_name_search_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name search that errors proves nothing, so the deletion is still refused."""
    old = "services/api/src/ge_api/legacy_ü.py"
    _fixture(
        monkeypatch,
        tmp_path,
        {"services/api/src/ge_api/__init__.py": ""},
        before={old: "VALUE_1 = 1\n"},
    )
    run = subprocess.run
    greps: list[list[str]] = []

    def failing_grep(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        """Fail `git grep` as a broken repository would; run every other command."""
        if "grep" in argv:
            greps.append(argv)
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: bad index")
        return run(argv, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", failing_grep)
    manifest = _manifest(tmp_path, [old], [["D", old]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert old in str(failure.value)
    assert greps
    assert selected == []


def test_a_deleted_module_outside_any_package_stays_refused(tmp_path: Path) -> None:
    """A bare top-level name is too short to search for, so only a packaged module
    with nothing left naming it is admitted."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path, {"services/api/src/ge_api/__init__.py": ""})
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert not gate._gone_unread(str(tmp_path), "services/api/src/solo_ü.py")
    assert gate._gone_unread(str(tmp_path), "services/api/src/ge_api/gone_ü.py")


@pytest.mark.parametrize(
    "file,unread",
    [
        ("okf/diagrams/graph.html", True),
        ("okf/diagrams/system-design.html", False),
        ("infra/run.sh", False),
    ],
)
def test_the_generated_graph_page_does_not_hold_a_deleted_module(
    tmp_path: Path, file: str, unread: bool
) -> None:
    """The graph page lists cited source files; another page or a script counts."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(
        tmp_path,
        {"services/api/src/ge_api/__init__.py": "", file: "tables/legacy.py\n"},
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    old = "services/api/src/ge_api/routers/legacy.py"
    assert gate._gone_unread(str(tmp_path), old) is unread
    named = gate._named_by(str(tmp_path), ["legacy.py"], ".")
    assert named == ([] if unread else [file])


@pytest.mark.parametrize(
    "survivor,text",
    [
        ("services/api/src/ge_api/user.py", "from ge_api import legacy_ü\n"),
        ("services/api/src/ge_api/sibling.py", "from . import legacy_ü\n"),
        ("services/api/src/ge_api/__init__.py", "from . import legacy_ü\n"),
        ("infra/tool.py", "from ge_api import legacy_ü\n"),
        ("infra/start.sh", "python -m ge_api.legacy_ü\n"),
        ("infra/run.sh", "python services/api/src/ge_api/legacy_ü.py\n"),
        ("infra/cd.sh", "cd services/api && python src/ge_api/legacy_ü.py\n"),
        ("infra/here.sh", "cd services/api/src/ge_api && python legacy_ü.py\n"),
    ],
)
def test_a_deleted_module_something_still_names_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, survivor: str, text: str
) -> None:
    """A source no test reaches still imports it, or a script still names it."""
    old = "services/api/src/ge_api/legacy_ü.py"
    reader = "services/api/tests/test_constants.py"
    files = {survivor: text, reader: "def test_unrelated(): pass\n"}
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    manifest = _manifest(tmp_path, [old], [["D", old]])
    before = subprocess.run

    def naming(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        """Answer `git grep` from the survivor's text; run any other child for real.

        Matching is this fixture's: `-e` needles as whole words only, without Git's
        pathspecs, since the exclusion of notes is a fact about Git, not the gate."""
        if "grep" not in argv:
            return before(argv, **kwargs)
        words = [argv[index + 1] for index, arg in enumerate(argv[:-1]) if arg == "-e"]
        hit = any(re.search(rf"\b{re.escape(word)}\b", text) for word in words)
        return subprocess.CompletedProcess(argv, 0 if hit else 1, b"", b"")

    monkeypatch.setattr(gate.subprocess, "run", naming)
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert old in str(failure.value)
    assert survivor not in str(failure.value)
    assert selected == []


@pytest.mark.parametrize(
    "destination", ["services/api/tests/test_moved.py", "docs/moved.md"]
)
def test_source_rename_to_a_non_source_still_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    """A runnable test or document cannot admit the production source it replaced."""
    old = "services/api/src/ge_api/legacy_ü.py"
    files = {
        destination: (
            "def test_moved(): pass\n" if destination.endswith(".py") else "moved\n"
        )
    }
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    manifest = _manifest(tmp_path, [old, destination], [["R100", old, destination]])
    _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert old in str(failure.value)


def test_rename_keeps_a_surviving_old_import_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale import remains selected so its missing-module failure is observable."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    stale = "services/api/tests/test_stale.py"
    content = "".join(f"VALUE_{index} = {index}\n" for index in range(20))
    test_body = (
        '\n\ndef test_value():\n    """Read a constant."""\n'
        + "    assert VALUE_1 == 1\n" * 20
    )
    files = {
        new: content,
        "services/api/src/ge_api/__init__.py": "",
        reader: "from ge_api.current_ü import VALUE_1\n" + test_body,
        stale: "from ge_api.legacy_ü import VALUE_1\n",
    }
    _fixture(monkeypatch, tmp_path, files, before={old: content})
    manifest = _manifest(
        tmp_path,
        [old, new, reader, stale],
        [["R100", old, new], ["M", reader], ["A", stale]],
    )
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    gate.execute_groups(paths, groups, gate=True)
    assert selected[0][1]["python_roots"] == [
        "services/api/tests/test_stale.py",
        reader,
    ]
    updated = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; sys.path.insert(0, 'services/api/src'); "
            "runpy.run_path(sys.argv[1])",
            reader,
        ],
        capture_output=True,
        text=True,
    )
    assert updated.returncode == 0, updated.stderr
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; sys.path.insert(0, 'services/api/src'); "
            "runpy.run_path(sys.argv[1])",
            "services/api/tests/test_stale.py",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "ModuleNotFoundError: No module named 'ge_api.legacy_ü'" in result.stderr


@pytest.mark.parametrize("linked", [True, False])
def test_rename_into_shared_tooling_requires_an_actual_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """The shared tooling fallback alone cannot admit a renamed source."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "scripts/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    body = (
        '\n\ndef test_value():\n    """Read a constant."""\n'
        + "    assert VALUE_1 == 1\n" * 20
    )
    files = {
        new: "VALUE_1 = 1\n",
        reader: (
            f"from scripts.current_ü import VALUE_1\n{body}"
            if linked
            else "def test_unrelated(): pass\n"
        ),
    }
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    manifest = _manifest(tmp_path, [old, new], [["R100", old, new]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    if linked:
        gate.execute_groups(paths, groups, gate=True)
        assert selected[0][1]["python_roots"] == [
            "cli/tests/test_temp_folder_guard.py",
            reader,
        ]
    else:
        with pytest.raises(ValueError, match="unmapped code") as failure:
            gate.execute_groups(paths, groups, gate=True)
        assert old in str(failure.value)
        assert selected == []


@pytest.mark.parametrize("version", [0, 1])
def test_legacy_rename_manifests_keep_unknown_source_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Legacy lists and v1 groups have no proven rename identity to discharge."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    files = {
        new: "VALUE_1 = 1\n",
        reader: "from ge_api.current_ü import VALUE_1\n\n\ndef test_value():\n"
        "    assert VALUE_1 == 1\n",
    }
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"})
    manifest = _manifest(tmp_path, [old, new], [["R100", old, new]])
    payload = json.loads(manifest.read_text())
    group = payload["groups"][0]
    legacy = (
        group["paths"]
        if version == 0
        else {"version": 1, "groups": [{"sha": group["sha"], "paths": group["paths"]}]}
    )
    manifest.write_text(json.dumps(legacy))
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert old in str(failure.value)
    assert selected == []


@pytest.mark.parametrize("broken", ["base", "pair", "status", "paths", "conflict"])
def test_malformed_rename_provenance_is_rejected(tmp_path: Path, broken: str) -> None:
    """Partial, mismatched and conflicting v2 provenance cannot change admission."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    manifest = _manifest(
        tmp_path, [old, new, reader], [["R100", old, new], ["M", reader]]
    )
    payload = json.loads(manifest.read_text())
    group = payload["groups"][0]
    if broken == "base":
        del group["base"]
    elif broken == "pair":
        group["changes"][0].pop()
    elif broken == "status":
        group["changes"][0][0] = "R101"
    elif broken == "paths":
        group["paths"].pop()
    else:
        payload["groups"].append({**group, "base": "f" * 40})
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="provenance"):
        gate.read_manifest(manifest)


def test_duplicate_rename_paths_and_groups_execute_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated ref updates retain one revision and one copy of each selected path."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    files = {
        new: "VALUE_1 = 1\n",
        reader: "from ge_api.current_ü import VALUE_1\n\n\ndef test_value():\n"
        "    assert VALUE_1 == 1\n",
    }
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    group = {
        "sha": "a" * 40,
        "paths": [old, new, reader] * 2,
        "base": "b" * 40,
        "changes": [["R100", old, new], ["M", reader]],
    }
    manifest = tmp_path / ".manifest.json"
    manifest.write_text(json.dumps({"version": 2, "groups": [group, group]}))
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    gate.execute_groups(paths, groups, gate=True)
    assert len(selected) == 1
    assert len(paths) == 3
    assert selected[0][1]["python_roots"] == [reader]


def test_copy_provenance_does_not_discharge_a_missing_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy record does not prove that the removed source's identity survives."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    files = {
        new: "VALUE_1 = 1\n",
        reader: "from ge_api.current_ü import VALUE_1\n\n\ndef test_value():\n"
        "    assert VALUE_1 == 1\n",
    }
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    manifest = _manifest(tmp_path, [old, new], [["C100", old, new]])
    _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert old in str(failure.value)


def test_a_pushed_group_hands_the_gate_its_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The map compares each file with its base, so every group passes one."""
    head = "a" * 40
    base = "b" * 40
    calls: list[tuple[list[str], str | None]] = []
    monkeypatch.setattr(gate, "_pushed_tree", lambda _sha: nullcontext(tmp_path))
    monkeypatch.setattr(gate, "project_environment", lambda _tree: nullcontext({}))
    monkeypatch.setattr(
        gate,
        "execute_gate",
        lambda paths, **kwargs: calls.append((paths, kwargs["base"])),
    )
    group = gate.PushedGroup(head, [VISIBLE], base, (("M", VISIBLE),))
    gate.execute_groups([VISIBLE], [group], gate=True)
    assert calls == [([VISIBLE], base)]


@pytest.mark.parametrize(
    "changed,stale_import", [(False, False), (False, True), (True, True)]
)
def test_case_only_rename_keeps_old_imports_and_the_updated_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool, stale_import: bool
) -> None:
    """A case-only rename keeps a reader of the old name beside the updated one."""
    old = "services/api/src/ge_api/constants.py"
    new = "services/api/src/ge_api/Constants.py"
    reader = "services/api/tests/test_updated.py"
    stale = "services/api/tests/test_stale.py"
    files = {
        new: f"VALUE_1 = {2 if changed else 1}\n",
        reader: "from ge_api.Constants import VALUE_1\n"
        f"assert VALUE_1 == {2 if changed else 1}\n",
    }
    if stale_import:
        files[stale] = "from ge_api.constants import VALUE_1\nassert VALUE_1 == 1\n"
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    manifest = _manifest(
        tmp_path, [old, new, reader], [["R100", old, new], ["M", reader]]
    )
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    gate.execute_groups(paths, groups, gate=True)
    roots = [stale, reader] if stale_import else [reader]
    assert selected[0][1]["python_roots"] == roots


def test_rename_cannot_borrow_a_reader_for_an_untracked_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A present untracked replacement cannot discharge its missing source identity."""
    old = "services/api/src/ge_api/legacy_ü.py"
    new = "services/api/src/ge_api/current_ü.py"
    reader = "services/api/tests/test_constants.py"
    files = {
        new: "VALUE_1 = 1\n",
        reader: "from ge_api.current_ü import VALUE_1\n\n\ndef test_value():\n"
        "    assert VALUE_1 == 1\n",
    }
    _fixture(
        monkeypatch,
        tmp_path,
        files,
        before={old: "VALUE_1 = 1\n"},
        tracked=[reader],
    )
    manifest = _manifest(tmp_path, [old, new], [["R100", old, new]])
    _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_gate(paths, changes=groups[0].changes)
    assert old in str(failure.value)


@pytest.mark.parametrize(
    "destination", ["scripts/lanes/current_ü.py", "images/verifier/current_ü.py"]
)
@pytest.mark.parametrize("named_reader", [True, False])
def test_rename_into_tracked_python_tooling_keeps_named_reader_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    destination: str,
    named_reader: bool,
) -> None:
    """Tracked Python tools retain identity without requiring a dotted module name."""
    old = "services/api/src/ge_api/legacy_ü.py"
    reader = "services/api/tests/test_constants.py"
    files = {
        destination: "VALUE_1 = 1\n",
        reader: (
            "from pathlib import Path\n"
            f"assert 'VALUE_1 = 1' in Path({destination!r}).read_text()\n"
            if named_reader
            else "def test_unrelated(): pass\n"
        ),
    }
    _fixture(monkeypatch, tmp_path, files, before={old: "VALUE_1 = 1\n"}, run_in=False)
    paths = [old, destination, reader] if named_reader else [old, destination]
    changes = [["R100", old, destination]] + ([["M", reader]] if named_reader else [])
    manifest = _manifest(tmp_path, paths, changes)
    selected = _gate_tree(monkeypatch, tmp_path)
    manifest_paths, groups = gate.read_manifest(manifest)
    if named_reader:
        gate.execute_groups(manifest_paths, groups, gate=True)
        assert selected[0][1]["python_roots"] == [
            "cli/tests/test_temp_folder_guard.py",
            reader,
        ]
    else:
        with pytest.raises(ValueError, match="unmapped code") as failure:
            gate.execute_groups(manifest_paths, groups, gate=True)
        assert old in str(failure.value)
        assert selected == []


@pytest.mark.parametrize("rename", [True, False])
@pytest.mark.parametrize("reader_kind", ["launcher", "initializer_import", "combined"])
def test_python_tooling_selects_unchanged_cross_suite_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rename: bool,
    reader_kind: str,
) -> None:
    """Tooling selection retains its distinct runnable dependency candidates."""
    old = "services/api/src/ge_api/legacy.py"
    destination = (
        "scripts/moved.py" if reader_kind == "launcher" else "scripts/__init__.py"
    )
    reader = "services/worker/tests/test_reader.py"
    content = "".join(f"VALUE_{index} = {index}\n" for index in range(20))
    body = (
        "import subprocess\nimport sys\nfrom pathlib import Path\n\n"
        "def test_child():\n"
        "    for path in Path('scripts').glob('*.py'):\n"
        "        tool = path.stem\n"
        "        code = f'from scripts import {tool}; assert {tool}.VALUE_1 == 1'\n"
        "        subprocess.run([sys.executable, '-c', code], check=True)\n"
        if reader_kind == "launcher"
        else "import scripts\n\ndef test_import():\n"
        "    if hasattr(scripts, 'VALUE_1'):\n"
        "        assert scripts.VALUE_1 == 1\n"
    )
    extra = (
        {
            "services/worker/tests/test_named.py": "from pathlib import Path\n\n"
            "def test_named():\n"
            "    target = Path('scripts/__init__.py')\n"
            "    if target.exists():\n"
            "        assert 'VALUE_1 = 1\\n' in target.read_text()\n",
            "services/worker/tests/test_launcher.py": (
                "import subprocess\nimport sys\n\ndef test_child():\n"
                '    code = "import scripts; assert '
                "getattr(scripts, 'VALUE_1', 1) == 1\"\n"
                "    subprocess.run([sys.executable, '-c', code], check=True)\n"
            ),
        }
        if reader_kind == "combined"
        else {}
    )
    files = {
        destination: content.replace("VALUE_1 = 1\n", "VALUE_1 = 99\n"),
        "services/api/src/ge_api/__init__.py": "",
        "scripts/stable.py": "VALUE_1 = 1\n",
        reader: body,
        **extra,
    }
    _fixture(
        monkeypatch,
        tmp_path,
        files,
        before={old: content, destination: content},
    )
    paths = [old, destination] if rename else [destination]
    changes = (("R100", old, destination),) if rename else (("M", destination),)
    named = ["services/worker/tests/test_named.py"] if extra else []
    assert gate._suites_naming(destination) == named
    if reader_kind == "launcher":
        assert gate.launchers_reading(destination) == [reader]
    roots, web, unknown = gate.touched_surfaces(paths, changes=changes, base="base")
    assert (web, unknown) == (False, [])
    launchers = ["services/worker/tests/test_launcher.py"] if extra else []
    assert roots == ["cli/tests/test_temp_folder_guard.py", *named, *launchers, reader]


@pytest.mark.parametrize(
    "guard", ["if False:", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:"]
)
def test_static_import_candidates_do_not_attest_runtime_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    """Dead imports retain conservative candidates without claiming execution."""
    source = "services/api/src/ge_api/legacy.py"
    reader = "services/worker/tests/test_reader.py"
    files = {
        # Selecting it must read this text, never run it.
        source: "raise RuntimeError('unexecuted source')\n",
        "services/api/src/ge_api/__init__.py": "",
        reader: f"{guard}\n    from ge_api.legacy import VALUE_1\n\n"
        "def test_unrelated():\n    assert True\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    assert gate.touched_surfaces([source]) == ([reader], False, [])


#: Files beside a source no test links to: guards a source change always runs.
SOURCE_GUARDS = {
    guard: f"{_scans_of(guard)}{body}"
    for guard, body in {
        "services/api/tests/test_r4b_trust_ingest_boundary.py": (
            "def test_boundary(): pass\n"
        ),
        "services/api/tests/test_row_lock_strength.py": "def test_locks(): pass\n",
    }.items()
}


def test_a_declared_scan_selects_its_guard_for_the_paths_it_covers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each group of a guard's `SCANS` selects it, exclusions included."""
    guard = "cli/tests/test_scanner.py"
    scans = '{"tf": ("infra/**/*.tf", "!infra/**/tests/**"), "docs": ("docs/*.md",)}'
    _fixture(monkeypatch, tmp_path, {guard: f"SCANS = {scans}\n"})
    paths = ["infra/a/main.tf", "infra/a/tests/t.tf", "docs/a.md", "docs/a/b.md"]
    selected = [path for path in paths if guard in gate._shared_guard_readers(path)]
    assert selected == ["infra/a/main.tf", "docs/a.md"]


def test_a_json_source_selects_its_guard_for_its_globs_and_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source's globs select the guard, and so does an edit to the source itself."""
    guard = "cli/tests/test_policy.py"
    files = {
        guard: 'SCANS = {"flow": {"json": "okf/policy.json", "key": "required"}}\n',
        "okf/policy.json": json.dumps({"required": ["web/src/app/**"]}),
    }
    _fixture(monkeypatch, tmp_path, files)
    paths = ["web/src/app/page.tsx", "okf/policy.json", "web/src/lib/x.ts"]
    selected = [path for path in paths if guard in gate._shared_guard_readers(path)]
    assert selected == ["web/src/app/page.tsx", "okf/policy.json"]


@pytest.mark.parametrize("policy", [None, "{}", '{"required": "web/**"}', "not json"])
def test_an_unreadable_json_source_selects_its_guard_for_any_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str | None
) -> None:
    """A source the selector cannot read selects its guard, which then reports why."""
    guard = "cli/tests/test_policy.py"
    files = {guard: 'SCANS = {"json": "okf/policy.json", "key": "required"}\n'}
    if policy is not None:
        files["okf/policy.json"] = policy
    _fixture(monkeypatch, tmp_path, files)
    assert gate._shared_guard_readers("services/worker/src/ge_worker/x.py") == [guard]


def test_an_undeclared_scan_selects_its_guard_inside_its_own_package_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test listing repository files with no `SCANS` runs for its package's paths;
    a guard with a registry row keeps only its row."""
    walker = "services/worker/tests/test_walker.py"
    row = "services/worker/tests/test_suite_sibling_imports.py"
    body = 'ROOT = Path(__file__).parents[1]\nFILES = list(ROOT.rglob("*.py"))\n'
    _fixture(monkeypatch, tmp_path, {walker: body, row: body})
    assert gate._shared_guard_readers("services/worker/src/ge_worker/x.py") == [walker]
    assert gate._shared_guard_readers("services/api/src/ge_api/x.py") == []


def _real_readers(
    monkeypatch: pytest.MonkeyPatch, guards: list[str], path: str
) -> list[str]:
    """What this checkout's *guards* select for *path*, the map's facts being theirs
    alone; the scans cached for this checkout are forgotten before and after."""
    facts = _facts({guard: (ROOT / guard).read_text() for guard in guards})
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(gate.surface_map, "cache_path", lambda root: Path(root))
    monkeypatch.setattr(
        gate.surface_map, "read_facts", lambda *_args: (facts, len(facts))
    )
    _clear_scans()
    try:
        return [guard for guard in gate._shared_guard_readers(path) if guard in guards]
    finally:
        _clear_scans()


STORAGE_GUARDS = [
    "packages/ge-core/tests/test_control_plane_stores_nothing.py",
    "packages/ge-core/tests/test_storage_removal_guard.py",
]


@pytest.mark.parametrize(
    ("path", "selected"),
    [
        ("packages/ge-core/src/ge_core/harbor_process.py", STORAGE_GUARDS),
        ("landing/src/pages/index.astro", []),
        ("packages/plugins/run-analysis/src/scripts/ra_report.py", []),
    ],
)
def test_the_storage_guards_scans_select_core_code_and_not_landing_or_plugins(
    monkeypatch: pytest.MonkeyPatch, path: str, selected: list[str]
) -> None:
    """The storage guards' real `SCANS` take a core source, not a landing page or a
    plugin script."""
    assert _real_readers(monkeypatch, STORAGE_GUARDS, path) == selected


@pytest.mark.parametrize(
    ("path", "selected"),
    [
        ("okf/coverage-policy.json", True),
        ("web/src/app/(app)/runs/run-link.ts", True),
        ("web/src/app/(app)/runs/page.tsx", False),
    ],
)
def test_the_coverage_policy_selects_the_tooling_guard(
    monkeypatch: pytest.MonkeyPatch, path: str, selected: bool
) -> None:
    """The tooling guard's real policy source takes the policy file and its globs."""
    guard = "cli/tests/test_repo_tooling.py"
    assert (_real_readers(monkeypatch, [guard], path) == [guard]) is selected


def test_unlinked_mapped_source_refuses_despite_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generic guards do not establish a source dependency."""
    source = "services/api/src/ge_api/unlinked.py"
    files = {
        source: "def value():\n    return 1\n",
        **SOURCE_GUARDS,
        "services/api/tests/test_newer_unrelated.py": "def test_newer(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, web, unknown = gate.touched_surfaces([source])
    assert roots == list(SOURCE_GUARDS)
    assert web is False
    assert unknown == [source]
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    with pytest.raises(ValueError, match="unmapped code"):
        gate.execute_gate([source])
    assert commands == []


@pytest.mark.parametrize(
    "link",
    [
        "from ge_api.unlinked import value\n\n"
        "def test_value():\n    assert value() == 1\n",
        "from pathlib import Path\n\ndef test_source():\n"
        "    assert 'return 1' in "
        "Path('services/api/src/ge_api/unlinked.py').read_text()\n",
    ],
)
def test_actual_source_link_repairs_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    """Importing or reading the source repairs its link."""
    source = "services/api/src/ge_api/unlinked.py"
    files = {
        source: "def value():\n    return 1\n",
        **SOURCE_GUARDS,
        "services/api/tests/test_newer_unrelated.py": "def test_newer(): pass\n",
        "services/api/tests/test_source_link.py": link,
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, web, unknown = gate.touched_surfaces([source])
    assert set(roots) == {*SOURCE_GUARDS, "services/api/tests/test_source_link.py"}
    assert web is False
    assert unknown == []


@pytest.mark.parametrize("linked", [True, False])
def test_new_source_linked_by_a_new_conftest_in_another_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """A nested conftest importing the source runs its folder; no link stops a push."""
    source = "services/api/src/ge_api/added.py"
    folder = "services/worker/tests/flows"
    files = {
        source: "VALUE = 1\n",
        f"{folder}/conftest.py": (
            "from ge_api.added import VALUE\n" if linked else "import json\n"
        ),
        f"{folder}/test_flow.py": "def test_flow(): pass\n",
        "services/worker/tests/test_unrelated.py": "def test_other(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, web, unknown = gate.touched_surfaces([source])
    assert web is False
    assert unknown == ([] if linked else [source])
    if linked:
        assert folder in roots
        assert "services/worker/tests/test_unrelated.py" not in roots
    else:
        assert not any(root.startswith("services/worker/") for root in roots)


def test_a_child_importing_the_file_further_down_only_passes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child runs the file it starts; what that file imports only passes through."""
    hub = "services/api/src/ge_api/hub.py"
    entry = "services/api/src/ge_api/entry.py"
    reader = "services/worker/tests/test_start_entry.py"
    _fixture(
        monkeypatch,
        tmp_path,
        {
            hub: "def value():\n    return 1\n",
            entry: "from ge_api.hub import value\n",
            reader: (
                "import subprocess, sys\n\ndef test_run():\n"
                "    subprocess.run([sys.executable, '-m', 'ge_api.entry'])\n"
            ),
        },
    )
    assert gate.launchers_reading(hub) == [reader]
    assert gate.launchers_starting(hub) == []
    assert gate.launchers_starting(entry) == [reader]
    assert reader not in gate.touched_surfaces([hub])[0]
    assert reader in gate.touched_surfaces([entry])[0]


@pytest.mark.parametrize("linked", [True, False])
def test_support_launcher_requires_a_runnable_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """Only a runnable test reaching a support launcher confirms its child imports."""
    source = "services/api/src/ge_api/launched.py"
    reader = "services/worker/tests/test_launch.py"
    files = {
        source: "def value():\n    return 1\n",
        "services/worker/tests/run_helpers.py": (
            "import subprocess, sys\n\ndef run():\n"
            "    subprocess.run([sys.executable, '-c', "
            "'from ge_api.launched import value'])\n"
        ),
        reader: (
            "from run_helpers import run\n\ndef test_launch():\n    run()\n"
            if linked
            else "def test_other(): pass\n"
        ),
    }
    _fixture(monkeypatch, tmp_path, files)
    assert gate.launchers_reading(source) == ([reader] if linked else [])
    roots, web, unknown = gate.touched_surfaces([source])
    assert roots == ([reader] if linked else [])
    assert web is False
    assert unknown == ([] if linked else [source])


def test_a_constant_reached_only_through_importers_runs_the_nearest_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file no test imports selects the tests of the closest file importing it."""
    source = "services/api/src/ge_api/base.py"
    files = {
        source: "VALUE = 2\n",
        "services/api/src/ge_api/mid.py": "from ge_api.base import VALUE\n",
        "services/api/src/ge_api/top.py": (
            "from ge_api.mid import VALUE\n\ndef value():\n    return VALUE\n"
        ),
        "services/worker/tests/test_top.py": (
            "from ge_api.top import value\n\ndef test_top():\n    assert value() == 1\n"
        ),
        "services/worker/tests/test_unrelated.py": "def test_other(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, web, unknown = gate.touched_surfaces([source])
    assert roots == ["services/worker/tests/test_top.py"]
    assert web is False
    assert unknown == []


@pytest.mark.parametrize("direct", [True, False])
def test_the_nearest_tests_win_over_tests_further_up_the_import_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direct: bool
) -> None:
    """The closest hop that has tests is the only one that runs."""
    source = "services/api/src/ge_api/base.py"
    mid = "services/api/src/ge_api/mid.py"
    top = "services/api/src/ge_api/top.py"
    reader = "services/worker/tests/test_narrow.py"
    broader = "services/worker/tests/test_top.py"
    files = {
        source: "VALUE = 1\n",
        mid: "from ge_api.base import VALUE\n\ndef read():\n    return VALUE\n",
        top: "from ge_api.mid import read\n\ndef value():\n    return read()\n",
        reader: (
            "from ge_api.base import VALUE\n\ndef test_value():\n"
            "    assert VALUE == 1\n"
            if direct
            else "from ge_api.mid import read\n\ndef test_read():\n"
            "    assert read() == 1\n"
        ),
        broader: "from ge_api.top import value\n\ndef test_top():\n    value()\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, web, unknown = gate.touched_surfaces([source])
    assert roots == [reader]
    assert web is False
    assert unknown == []


@pytest.mark.parametrize(
    "text",
    ["", '"""Package marker."""\n', "VALUE = 1\n"],
)
def test_all_package_initializers_require_test_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Package initializers require links regardless of their current contents."""
    source = "services/api/src/ge_api/unlinked/__init__.py"
    files = {
        source: text,
        "services/api/tests/test_other.py": "def test_other(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    assert gate.touched_surfaces([source])[2] == [source]


@pytest.mark.parametrize("base", [None, "base"])
def test_deleted_package_marker_still_requires_test_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    """A missing initializer cannot be classified as an empty package marker."""
    source = "services/api/src/ge_api/unlinked/__init__.py"
    _fixture(monkeypatch, tmp_path, {}, before={source: ""})
    before = subprocess.run
    greps: list[list[str]] = []

    def naming(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        """Find a name as Git's search does for `__init__.py`, and show its needle."""
        if "grep" not in argv:
            return before(argv, **kwargs)
        greps.append(argv)
        needles = [
            argv[index + 1] for index, arg in enumerate(argv[:-1]) if arg == "-e"
        ]
        assert "__init__.py" in needles and "ge_api.unlinked" in needles
        return subprocess.CompletedProcess(argv, 0, b"pkg/__init__.py\n", b"")

    monkeypatch.setattr(gate.subprocess, "run", naming)
    changes = (("D", source),)
    faces = gate.touched_surfaces([source], changes=changes, base=base)
    assert faces[2] == [source]
    assert len(greps) == 1


@pytest.mark.parametrize("base", [None, "base"])
def test_new_empty_initializer_after_recording_requires_test_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    """Adding an empty initializer can change namespace-package import resolution."""
    source = "services/api/src/ge_api/new_package/__init__.py"
    files = {
        source: "",
        "services/api/tests/test_newer_unrelated.py": "def test_newer(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    assert gate.touched_surfaces([source], base=base)[2] == [source]


@pytest.mark.parametrize("base", [None, "base"])
def test_initializer_cleared_after_recording_requires_test_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    """An empty current initializer can have removed meaningful package behavior."""
    source = "services/api/src/ge_api/unlinked/__init__.py"
    files = {source: ""}
    _fixture(monkeypatch, tmp_path, files, before={source: "VALUE = 1\n"})
    assert gate.touched_surfaces([source], base=base)[2] == [source]


#: A test that loads its module by name, as `test_task_scaffold.py` does.
LOADED = 'import importlib\n\nMODULE = importlib.import_module("ge_api.visibility")\n'


def test_tests_importing_a_file_run_and_a_longer_chain_stays_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By name or by a literal dynamic import, a test importing the file runs; a test
    reaching it only through other modules or a helper stays out."""
    files = {
        VISIBLE: VISIBILITY,
        "services/api/src/ge_api/rounds.py": "from ge_api import visibility\n",
        "services/api/tests/rounds_helpers.py": "import ge_api.rounds\n",
        "services/api/tests/test_direct.py": "from ge_api import visibility\n",
        "services/api/tests/test_helped.py": "import rounds_helpers\n",
        "services/api/tests/test_other.py": "import json\n",
        "services/api/tests/flows/conftest.py": "from ge_api import rounds\n",
        "services/api/tests/flows/test_flow.py": "def test_flow(): pass\n",
        "services/api/tests/test_loaded.py": LOADED,
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, _, _ = gate.touched_surfaces(["services/api/src/ge_api/visibility.py"])
    assert roots == [
        "services/api/tests/test_direct.py",
        "services/api/tests/test_loaded.py",
    ]


def test_without_a_map_a_relative_dynamic_import_is_resolved_against_its_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`import_module(".visibility", "ge_api")` imports `ge_api.visibility`."""
    relative = (
        'import importlib\n\nM = importlib.import_module(".visibility", "ge_api")\n'
    )
    files = {
        VISIBLE: VISIBILITY,
        "services/worker/tests/test_relative.py": relative,
        "services/worker/tests/test_other.py": "import json\n",
    }
    _write(tmp_path, files)
    _tracked(monkeypatch, list(files))
    monkeypatch.chdir(tmp_path)
    assert "services/worker/tests/test_relative.py" in gate.import_readers(VISIBLE)
    assert "services/worker/tests/test_other.py" not in gate.import_readers(VISIBLE)


def test_a_deleted_module_in_no_tree_selects_the_map_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deleted file is not in the pushed tree, so the map's import facts name
    the tests that read it, and an unrelated test stays out."""
    files = {
        "services/worker/tests/test_reader.py": "from ge_api import visibility\n",
        "services/worker/tests/test_other.py": "import json\n",
        "services/api/tests/test_rounds.py": "def test_rounds(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, _, _ = gate.touched_surfaces([VISIBLE])
    assert "services/worker/tests/test_reader.py" in roots
    assert "services/worker/tests/test_other.py" not in roots


def test_a_file_no_test_ran_selects_only_the_tests_that_name_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new file is reached only through changed code or new tests, both selected."""
    files = {VISIBLE: VISIBILITY, ROUNDS: ROUNDS_TEXT}
    _fixture(monkeypatch, tmp_path, files)
    (tmp_path / "services/api/src/ge_api/never_run.py").write_text("X = 1\n")
    assert gate.touched_surfaces(["services/api/src/ge_api/never_run.py"])[0] == []


def _empty_map(
    monkeypatch: pytest.MonkeyPatch, files: dict[str, str] | None = None
) -> None:
    """Answer the map and its linked check without building a repository map; the
    tracked tests whose `SCANS` are read, and the map's facts, are those of *files*."""
    if files is not None:
        facts = _facts(files)
        python = tuple(path for path in files if path.endswith(".py"))
        monkeypatch.setattr(gate, "_tracked_python_files", lambda _tree: python)
        monkeypatch.setattr(gate.surface_map, "cache_path", lambda root: Path(root))
        monkeypatch.setattr(
            gate.surface_map, "read_facts", lambda *_args: (facts, len(facts))
        )
    picked = gate.surface_map.Picked(gate.surface_map.NO_MAP, [], {}, 0, 0.0)
    monkeypatch.setattr(gate.surface_map, "pick", lambda *_args: picked)
    monkeypatch.setattr(gate.surface_map, "linked", lambda *_args: True)
    monkeypatch.setattr(gate, "_pytest_plugin_importers", lambda _tree: {})
    monkeypatch.setattr(gate, "_pytest_plugin_readers", lambda _path: [])
    monkeypatch.setattr(gate, "_module_present", lambda *_args: True)
    monkeypatch.setattr(gate, "launchers_starting", lambda _path: [])
    monkeypatch.setattr(gate, "launchers_reading", lambda _path: [])


def test_a_new_migration_selects_the_check_of_the_head_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No test names a new revision, yet the head constant must move with it."""
    report = "services/api/tests/test_migrations_report.py"
    files = {
        report: _scans_of(report),
        "services/api/tests/test_migration_dml_guard.py": "",
        "services/api/tests/test_schema_revision.py": "",
    }
    _write(tmp_path, files)
    monkeypatch.chdir(tmp_path)
    _empty_map(monkeypatch, files)
    roots, _, _ = gate.touched_surfaces(["services/api/migrations/versions/new.py"])
    assert report in roots


def test_a_new_migration_selects_the_check_of_the_head_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision that leaves `migrations/HEAD` behind merges beside another head
    without a conflict, as #1907 did beside #1896 (run 43753669719)."""
    _write(tmp_path, {"services/api/tests/test_schema_revision.py": ""})
    monkeypatch.chdir(tmp_path)
    _empty_map(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["services/api/migrations/versions/new.py"])
    assert "services/api/tests/test_schema_revision.py" in roots


def test_a_new_migration_selects_the_dml_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any migration edit selects the static DML/while-loop guard."""
    guard = "services/api/tests/test_migration_dml_guard.py"
    files = {guard: _scans_of(guard)}
    _write(tmp_path, files)
    monkeypatch.chdir(tmp_path)
    _empty_map(monkeypatch, files)
    roots, _, _ = gate.touched_surfaces(["services/api/migrations/versions/new.py"])
    assert "services/api/tests/test_migration_dml_guard.py" in roots


def test_a_fixture_file_selects_the_tests_in_its_root_that_name_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A data file under tests/ runs the tests that open it, not its whole root."""
    fixture = "services/api/tests/fixtures/hosts.json"
    files = {
        fixture: "{}\n",
        "services/api/tests/test_hosts.py": (
            'HOSTS = Path(__file__).parent / "fixtures" / "hosts.json"\n'
        ),
    }
    _fixture(monkeypatch, tmp_path, files)
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces([fixture])
    assert roots == ["services/api/tests/test_hosts.py"]


def test_a_deleted_source_file_selects_the_tests_that_name_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1260 deleted a Zero source file only a ge-core build test read by path."""
    monkeypatch.chdir(tmp_path)
    reader = tmp_path / "packages/ge-core/tests/test_build_hosted_image_script.py"
    reader.parent.mkdir(parents=True)
    reader.write_text('SOURCES = ["services/zero/src/comparison.ts"]\n')
    roots, _, _ = gate.touched_surfaces(["services/zero/src/comparison.ts"])
    assert str(reader.relative_to(tmp_path)) in roots


def test_worker_change_does_not_select_web_or_terraform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker source edit keeps its suite and Python checks without web or infra."""
    worker = "services/worker/src/ge_worker/main.py"
    targets, _ = gate.production_gate([worker])
    assert "lint-py" in targets.split()
    assert "type-py" in targets.split()
    assert "lint-web" not in targets.split()
    assert "contracts" not in targets.split()
    assert "contracts-terraform" not in targets.split()
    # Three guards read worker sources; the fixture carries their real `SCANS`, whose
    # answer is under test. A moved guard is caught on the real tree elsewhere.
    reader = "services/worker/tests/test_schema_gate.py"
    guards = {
        guard: f"{_scans_of(guard)}{body}"
        for guard, body in {
            "packages/ge-core/tests/test_control_plane_stores_nothing.py": (
                "def test_store(): pass\n"
            ),
            "services/api/tests/test_r4b_trust_ingest_boundary.py": (
                "def test_boundary(): pass\n"
            ),
            "services/api/tests/test_row_lock_strength.py": "def test_locks(): pass\n",
        }.items()
    }
    files = {
        worker: "def run():\n    return 1\n",
        reader: "from ge_worker.main import run\n\n\ndef test_run():\n    run()\n",
        **guards,
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, web, unknown = gate.touched_surfaces([worker])
    assert roots == [*guards, reader]
    assert "services/worker/tests" not in roots
    assert (web, unknown) == (False, [])


@pytest.mark.parametrize(
    ("path", "readers"),
    [
        (
            "okf/attestations/change.yaml",
            ["cli/tests/test_prepush_scope.py"],
        ),
        (
            "okf/runbooks/worker.md",
            [
                "cli/tests/test_temp_folder_guard.py",
                "cli/tests/test_prepush_scope.py",
            ],
        ),
    ],
)
def test_okf_records_select_validation_without_application_suites(
    path: str, readers: list[str]
) -> None:
    """An attestation is knowledge data, not a change to the OKF implementation; a
    note's code blocks are read by the temp-folder guard, whose `SCANS` names it,
    and a test that names the note's path runs beside it."""
    targets, _ = gate.production_gate([path])
    assert targets.split() == ["contracts-okf", "contracts-temp"]
    assert gate.touched_surfaces([path]) == (readers, False, [])


SHELL_TEST = "infra/control-plane/tests/test_migrate_ge_database.sh"


def test_a_changed_shell_test_runs_with_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `test_*.sh` under a tests folder is a changed test, so the gate runs it."""
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    gate.execute([SHELL_TEST])
    assert commands == [["bash", SHELL_TEST]]


def test_a_shell_file_outside_a_tests_folder_is_not_a_shell_test() -> None:
    """A script named like a test that lives outside `tests/` stays a script."""
    assert gate.test_kind("infra/zero/test_sqlite_scratch.sh") is None


def test_an_okf_note_selects_the_tests_that_name_it() -> None:
    """A changed runbook selects the test that names its path, beside its guards."""
    roots, web, unknown = gate.touched_surfaces(
        ["okf/runbooks/cloud-sql-database-cutover.md"]
    )
    assert "cli/tests/test_developer_grant.py" in roots
    assert (web, unknown) == (False, [])


def test_script_reader_does_not_select_unrelated_package_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One reader of a build script should not run every worker test."""
    monkeypatch.chdir(tmp_path)
    reader = tmp_path / "services/worker/tests/test_build.py"
    reader.parent.mkdir(parents=True)
    reader.write_text('SCRIPT = ROOT / "scripts" / "build_image.py"\n')
    (reader.parent / "test_unrelated.py").write_text("def test_other(): pass\n")
    roots, web, unknown = gate.touched_surfaces(["scripts/build_image.py"])
    assert str(reader.relative_to(tmp_path)) in roots
    assert "services/worker/tests" not in roots
    assert not web and not unknown


def test_api_and_dependency_changes_retain_contracts() -> None:
    """Changes to API/schema or resolver inputs must retain their contract checks."""
    targets, _ = gate.production_gate(["services/api/src/ge_api/main.py", "uv.lock"])
    assert {
        "contracts-openapi",
        "contracts-schema",
        "contracts-locks",
        "contracts-policy",
    } <= set(targets.split())
    targets, _ = gate.production_gate(["infra/litellm/gcp/main.tf"])
    assert "contracts-terraform" in targets.split()


@pytest.mark.parametrize(
    "paths,expected",
    [
        (["scripts/run_touched_tests.py"], ["contracts", "lint-py", "type-py"]),
        (["Makefile"], ["contracts", "lint-py", "type-py", "lint-web"]),
        (
            ["scripts/run_touched_tests.py", "web/src/app.tsx"],
            ["contracts", "lint-py", "type-py", "lint-web"],
        ),
        (
            ["scripts/another_tool.py"],
            ["contracts-okf", "contracts-temp", "lint-py", "type-py"],
        ),
        (
            ["services/api/src/ge_api/main.py"],
            [
                "contracts-okf",
                "contracts-temp",
                "contracts-openapi",
                "contracts-schema",
                "lint-py",
                "type-py",
            ],
        ),
        (
            ["services/worker/src/ge_worker/main.py"],
            ["contracts-okf", "contracts-temp", "lint-py", "type-py"],
        ),
        (["web/src/app.tsx"], ["contracts-okf", "contracts-temp", "lint-web"]),
        (
            ["pyproject.toml"],
            [
                "contracts-okf",
                "contracts-temp",
                "contracts-policy",
                "contracts-locks",
                "contracts-openapi",
                "contracts-schema",
                "lint-py",
                "type-py",
            ],
        ),
        (["ruff.toml"], ["contracts-okf", "contracts-temp", "lint-py", "type-py"]),
    ],
)
def test_gate_definition_changes_retain_contracts_and_affected_languages(
    paths: list[str],
    expected: list[str],
) -> None:
    """Selector edits retain Python and shared contracts; Makefile owns all recipes."""
    targets, _ = gate.production_gate(paths)
    assert targets.split() == expected


def test_reader_with_a_directory_constant_remains_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Image tests often store the parent directory separately from the filename."""
    monkeypatch.chdir(tmp_path)
    reader = tmp_path / "packages/ge-core/tests/test_image.py"
    reader.parent.mkdir(parents=True)
    reader.write_text(
        'IMAGE = ROOT / "images" / "web"\ntext = (IMAGE / "Dockerfile").read_text()\n'
    )
    roots, _, _ = gate.touched_surfaces(["images/web/Dockerfile"])
    assert str(reader.relative_to(tmp_path)) in roots


@pytest.mark.parametrize("path", ["web/README.md", "packages/ge-core/README.md"])
def test_package_documentation_does_not_select_language_or_api_contracts(
    path: str,
) -> None:
    """A package location does not turn prose into executable code."""
    targets, _ = gate.production_gate([path])
    assert targets.split() == ["contracts-okf", "contracts-temp"]


@pytest.mark.parametrize("path", ["web/package.json", "web/pnpm-lock.yaml"])
def test_web_dependency_edit_keeps_security_floor_reader(path: str) -> None:
    """Narrowing CLI coverage must retain tests that read the web dependency files."""
    roots, web, _ = gate.touched_surfaces([path])
    assert web
    assert "cli/tests/test_aikido_dependency_floors.py" in roots


def test_new_retired_doc_keeps_the_directory_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tooling guard's `SCANS` covers names no existing reader can mention."""
    guard = "cli/tests/test_repo_tooling.py"
    policy = {"okf/coverage-policy.json": json.dumps({"required": ["web/src/x.ts"]})}
    _fixture(monkeypatch, tmp_path, {guard: _scans_of(guard), **policy})
    assert guard in gate.touched_surfaces(["docs/never-mentioned-before.md"])[0]
    assert guard not in gate.touched_surfaces(["landing/never-mentioned.md"])[0]


@pytest.mark.parametrize(
    "path",
    [
        "packages/plugins/ruff.toml",
        "packages/plugins/code-review/ruff.toml",
        ".ruff.toml",
        ".python-version",
    ],
)
def test_python_tool_input_keeps_language_checks(path: str) -> None:
    """Lint configurations and interpreter pins affect the selected Python checks."""
    targets, _ = gate.production_gate([path])
    assert {"lint-py", "type-py"} <= set(targets.split())
    assert "lint-web" not in targets.split()


def test_shared_lint_configuration_does_not_invent_a_plugin_suite() -> None:
    """The plugins directory is a container, not a Python package with tests."""
    assert gate.touched_surfaces(["packages/plugins/ruff.toml"]) == ([], False, [])


@pytest.mark.parametrize(
    "path", ["pyproject.toml", "uv.lock", ".python-version", "conftest.py"]
)
def test_shared_runtime_input_selects_readers_instead_of_every_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Shared runtime inputs retain concrete readers without expanding the workspace."""
    monkeypatch.chdir(tmp_path)
    reader = tmp_path / "cli/tests/test_runtime_contract.py"
    reader.parent.mkdir(parents=True)
    reader.write_text(f'INPUT = "{path}"\n')
    assert gate.touched_surfaces([path]) == (
        [str(reader.relative_to(tmp_path))],
        False,
        [],
    )


def test_unmapped_source_refuses_without_starting_any_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown source needs an explicit owning surface rather than all suites."""
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    monkeypatch.chdir(tmp_path)
    _no_pick(monkeypatch)
    _tracked(monkeypatch, [])
    with pytest.raises(ValueError, match="unmapped code"):
        gate.execute_gate(["newsvc/src/app.py"])
    assert commands == []


def test_selected_python_tests_run_through_the_bounded_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selection runs on the gate's one lane within 1.5 GB, never `-n auto`, with
    the hook's own runner and slot so an older pushed tree gets the same bounds."""
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        gate,
        "install_polling_parser",
        lambda targets: calls.append(("install", targets)),
    )
    monkeypatch.setattr(gate, "run", lambda command: calls.append(("run", command)))
    gate.execute([], python_roots=["services/worker/tests"])
    (command,) = [value for kind, value in calls if kind == "run"]
    tooling = Path(gate.__file__).resolve().parent
    assert command == [
        *(
            "uv",
            "run",
            "python",
            str(tooling / "lanes/bounded_suite.py"),
            "gate",
            "--suite-lock",
        ),
        "services/worker/tests",
    ]
    assert "-n" not in command
    assert calls[0] == ("install", ["services/worker/tests"])


VITEST = ["pnpm", "exec", "vitest", "run"]
ZERO_IMPORT = 'import { q } from "../../../services/zero/src/queries";\n'
ZERO_EXTRA = 'import { q } from "../../../services/zero/src/queries-extra";\n'
VIEWER_READ = 'read("../packages/ge-okf/src/graph_viewer.html")\n'
ZERO_NAMED = 'read("../../../services/zero/src/queries.ts")\n'


def web_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]
) -> list[list[str]]:
    """Build a web tree from *files* and return the commands `run` is given."""
    monkeypatch.chdir(tmp_path)
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    (tmp_path / "web/node_modules").mkdir()
    monkeypatch.setattr(gate, "link_zero_packages", lambda: None)
    commands: list[list[str]] = []
    monkeypatch.setattr(
        gate, "run", lambda command, **_kwargs: commands.append(command)
    )
    return commands


def test_a_rescanned_tree_sees_an_edited_web_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook is one process over several pushed trees: a tree read again must read
    the file again, not answer with the text it read before (a per-tree snapshot)."""
    web_tree(
        tmp_path,
        monkeypatch,
        {"web/src/lib/catalog.test.ts": 'read("../services/api/openapi.json")\n'},
    )

    first = gate.web_readers(["services/api/openapi.json"])
    (tmp_path / "web/src/lib/catalog.test.ts").write_text(
        'read("../services/api/unread.json")\n'
    )
    second = gate.web_readers(["services/api/unread.json"])
    other = tmp_path / "other"
    other.mkdir()
    web_tree(
        other,
        monkeypatch,
        {"web/src/lib/other.test.ts": 'read("../services/api/other.json")\n'},
    )
    third = gate.web_readers(["services/api/other.json"])

    assert first == ["web/src/lib/catalog.test.ts"]
    assert second == ["web/src/lib/catalog.test.ts"], "the second read used a snapshot"
    assert third == ["web/src/lib/other.test.ts"], (
        "the other tree used this tree's text"
    )


def test_a_web_test_naming_a_changed_files_folder_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A web test naming a folder as `dir/` reads every file in it, so a change to one
    selects it, and naming another file in that folder selects nothing."""
    web_tree(
        tmp_path,
        monkeypatch,
        {
            "web/src/lib/guides.test.ts": 'readdirSync("../services/api/seed/")\n',
            "web/src/lib/one.test.ts": 'read("../services/api/seed/other.json")\n',
        },
    )

    assert gate.web_readers(["services/api/seed/guide.json"]) == [
        "web/src/lib/guides.test.ts"
    ]


def test_a_guide_edit_selects_the_python_tests_that_check_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edit to the Settings guide alone runs its content checks, which load every
    guide through `load_seed_guides` without naming one."""
    monkeypatch.chdir(ROOT)
    _no_pick(monkeypatch)
    _quiet(monkeypatch, naming=False)
    guide = "services/api/src/ge_api/docs_seed/settings-credentials.json"
    roots, _, unknown = gate.touched_surfaces([guide])

    assert "services/api/tests/test_docs_seed_content.py" in roots
    assert unknown == []


def test_a_web_test_naming_a_changed_file_outside_web_runs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A web test that reads a changed API file runs by itself, a file no web test names
    runs nothing, and a full web run already includes the reader."""
    commands = web_tree(
        tmp_path,
        monkeypatch,
        {
            "web/src/lib/catalog.test.ts": 'read("../services/api/openapi.json")\n',
            "web/src/lib/other.test.ts": "it('works', () => {})\n",
        },
    )
    gate.execute(["services/api/openapi.json"])
    assert commands == [[*VITEST, "src/lib/catalog.test.ts"]]
    commands.clear()
    gate.execute(["services/api/unread.json"])
    assert commands == []
    gate.execute(["services/api/openapi.json"], full_web=True)
    assert commands == [VITEST]


def test_a_web_test_importing_a_changed_script_without_its_extension_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An import leaves the extension off, so the changed file matches without it, and
    an import whose name only starts like the file's is not that file."""
    commands = web_tree(
        tmp_path,
        monkeypatch,
        {
            "web/src/lib/zero.test.ts": ZERO_IMPORT,
            "web/src/lib/extra.test.ts": ZERO_EXTRA,
        },
    )
    gate.execute(["services/zero/src/queries.ts"])
    assert commands == [[*VITEST, "src/lib/zero.test.ts"]]
    commands.clear()
    gate.execute(["services/zero/src/query.ts"])
    assert commands == []


def test_a_web_test_naming_a_changed_script_with_its_extension_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test may name the script with its extension, so a dot after the stem counts."""
    commands = web_tree(
        tmp_path, monkeypatch, {"web/src/lib/named.test.ts": ZERO_NAMED}
    )
    gate.execute(["services/zero/src/queries.ts"])
    assert commands == [[*VITEST, "src/lib/named.test.ts"]]


def test_a_web_test_importing_a_changed_index_by_its_folder_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder import reaches its index file, so a changed index matches the folder."""
    commands = web_tree(
        tmp_path, monkeypatch, {"web/src/lib/zero.test.ts": ZERO_IMPORT}
    )
    gate.execute(["services/zero/src/queries/index.ts"])
    assert commands == [[*VITEST, "src/lib/zero.test.ts"]]


def test_a_web_script_test_naming_a_changed_file_runs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test under web/scripts is a web test, so it runs when the template it reads
    changes and no web/src test names it."""
    commands = web_tree(
        tmp_path, monkeypatch, {"web/scripts/viewer.test.mjs": VIEWER_READ}
    )
    gate.execute(["packages/ge-okf/src/graph_viewer.html"])
    assert commands == [[*VITEST, "scripts/viewer.test.mjs"]]


def test_full_cli_option_cannot_select_repository_wide_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The removed command-line option must fail before running verification."""
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    monkeypatch.setattr("sys.argv", ["run_touched_tests.py", "--full", "paths.json"])
    with pytest.raises(SystemExit) as result:
        gate.main()
    assert result.value.code == 2
    assert commands == []


def test_shared_runtime_input_keeps_the_changed_source_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrowing resolver inputs retains the tests of source changed beside them."""
    files = {
        VISIBLE: VISIBILITY,
        ROUNDS: ROUNDS_TEXT,
        "services/api/tests/test_uploads.py": "def test_uploads(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files, tracked=sorted(files))
    assert gate.touched_surfaces(["uv.lock", VISIBLE]) == ([ROUNDS], False, [])


@pytest.mark.parametrize(
    "path,extra",
    [
        ("mise.toml", ["contracts-policy", "contracts-terraform"]),
        ("mise.lock", ["contracts-policy", "contracts-terraform"]),
        ("infra/gcpbatch/main.tf", ["contracts-policy", "contracts-terraform"]),
        ("infra/gcpbatch/main.tf.json", ["contracts-policy", "contracts-terraform"]),
        (
            "infra/gcpbatch/.terraform.lock.hcl",
            ["contracts-policy", "contracts-terraform"],
        ),
        ("infra/control-plane/dev/tests/zero.tftest.hcl", ["contracts-terraform"]),
        ("infra/gcpbatch/poc.auto.tfvars", ["contracts-terraform"]),
        ("infra/gcpbatch/poc.auto.tfvars.json", ["contracts-terraform"]),
        ("infra/litellm/gcp/tests/route.tftest.json", ["contracts-terraform"]),
        ("infra/terraform-roots.toml", ["contracts-terraform"]),
        ("scripts/terraform_roots.py", ["contracts-terraform"]),
        ("scripts/deploy_decide.py", ["contracts-terraform"]),
        ("infra/main-vm/startup.sh", ["contracts-terraform"]),
        ("infra/zero/start.sh", ["contracts-terraform"]),
        ("infra/litellm/callbacks/ge_callbacks.py", ["contracts-terraform"]),
        (
            "packages/ge-core/src/ge_core/registry_cleanup.json",
            ["contracts-terraform", "contracts-openapi", "contracts-schema"],
        ),
        ("infra/main-vm/set-release.sh", []),
        ("infra/gcpbatch/README.md", []),
        (".github/workflows/build.yml", []),
        ("images/web/Dockerfile", ["contracts-policy"]),
        ("scripts/polling_guard/parser/bun.lock", ["contracts-policy"]),
        ("scripts/polling_guard/parser/bunfig.toml", ["contracts-policy"]),
        (".bun-version", ["contracts-policy"]),
        ("ruff.toml", []),
    ],
)
def test_contract_input_matrix(path: str, extra: list[str]) -> None:
    """Pins, workflow data, images and lint settings select their own contracts."""
    assert gate.contract_targets([path]) == ["contracts-okf", "contracts-temp", *extra]


@pytest.mark.parametrize(
    ("path", "selected"),
    [("infra/hooks/pre.sh", True), ("infra/hooksx/pre.sh", False)],
    ids=["below", "sibling"],
)
def test_a_file_below_a_folder_a_tested_root_lists_selects_terraform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, selected: bool
) -> None:
    """The pushed tree decides: a file under a folder its tested root's fileset() reads
    selects the contract, and a sibling folder sharing the name's prefix does not."""
    root = tmp_path / "infra" / "app"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "app.tftest.hcl").write_text("")
    (root / "main.tf").write_text(
        'locals {\n  hooks = fileset("${path.module}/../hooks", "*.sh")\n}\n'
    )
    (tmp_path / "infra" / "terraform-roots.toml").write_text(
        '[[roots]]\npath = "infra/app"\njob = "terraform"\n'
    )
    monkeypatch.chdir(tmp_path)

    assert ("contracts-terraform" in gate.contract_targets([path])) is selected


def test_a_registry_change_selects_terraform_without_reading_a_broken_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pushed registry TOML cannot parse still selects the contract, whose `tested`
    call reports the error, instead of crashing the whole selection."""
    (tmp_path / "infra").mkdir()
    (tmp_path / "infra" / "terraform-roots.toml").write_text("[[roots]\n")
    monkeypatch.chdir(tmp_path)

    assert "contracts-terraform" in gate.contract_targets(
        ["infra/terraform-roots.toml"]
    )


@pytest.mark.parametrize(
    ("registry", "main_tf"),
    [
        ('[[roots]]\njob = "terraform"\n', b""),
        ('[[roots]]\npath = "infra/app"\njob = "terraform"\n', b"locals {} # \xff\n"),
    ],
    ids=["entry-without-path", "undecodable-tf"],
)
def test_a_tree_whose_reads_cannot_be_listed_selects_terraform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: str, main_tf: bytes
) -> None:
    """A push touching no Terraform input still selects the contract when the tree's
    reads cannot be listed, so its `check` reports why instead of the hook crashing."""
    root = tmp_path / "infra" / "app"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "app.tftest.hcl").write_text("")
    (root / "main.tf").write_bytes(main_tf)
    (tmp_path / "infra" / "terraform-roots.toml").write_text(registry)
    monkeypatch.chdir(tmp_path)

    assert "contracts-terraform" in gate.contract_targets(["docs/x.py"])


@pytest.mark.parametrize(
    "makefile,expected",
    [
        ("contracts:\n", ["contracts"]),
        (
            "# contracts-okf:\n# contracts-temp:\ncontracts:\n",
            ["contracts"],
        ),
        (
            "contracts-okf:\ncontracts-temp:\n",
            ["contracts-okf", "contracts-temp"],
        ),
    ],
)
def test_execute_gate_detects_real_contract_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, makefile: str, expected: list[str]
) -> None:
    """Comments cannot suppress compatibility with an older Makefile."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Makefile").write_text(makefile)
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    monkeypatch.setattr(gate, "_run_shared_contracts", lambda completion: None)
    monkeypatch.setattr(gate, "execute", lambda *args, **kwargs: None)
    gate.execute_gate(["okf/attestations/change.yaml"])
    (command,) = commands
    assert command[:-1] == ["make", *expected]
    variable, completion = command[-1].split("=", 1)
    assert variable == "GE_PRE_PUSH_TEMP_GUARD_DONE"
    assert not Path(completion).parent.exists()


@pytest.mark.parametrize(
    ("reader_name", "selected"),
    [("conftest.py", "services/worker/tests"), ("helpers.py", "cli/tests")],
)
def test_a_support_module_reader_selects_what_it_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader_name: str, selected: str
) -> None:
    """A conftest reader runs its folder; a helper no test imports adds nothing, so
    the script falls back to the CLI suite as an unread tooling file does."""
    monkeypatch.chdir(tmp_path)
    reader = tmp_path / "services/worker/tests" / reader_name
    reader.parent.mkdir(parents=True)
    reader.write_text('SCRIPT = ROOT / "scripts" / "build_image.py"\n')
    (reader.parent / "test_worker.py").write_text("def test_worker(): pass\n")
    assert gate.touched_surfaces(["scripts/build_image.py"]) == (
        ["cli/tests/test_temp_folder_guard.py", selected],
        False,
        [],
    )


@pytest.mark.parametrize(
    "path",
    [
        "images/control-plane/Dockerfile",
        "images/new-image/Dockerfile.debug",
        "Dockerfile",
        "compose.yml",
        "images/new-image/docker-compose.test.yaml",
        ".env.example",
        "scripts/config/.env.worker",
        "Makefile",
        "scripts/bootstrap/pyproject.toml",
        "scripts/bootstrap/uv.lock",
        "scripts/aws-bootstrap.sh",
    ],
)
def test_generic_storage_guard_follows_its_shared_inputs(path: str) -> None:
    """Directory-wide security guards survive narrowing to literal reader tests."""
    roots, _, _ = gate.touched_surfaces([path])
    assert "packages/ge-core/tests/test_storage_removal_guard.py" in roots
    if path.startswith("images/") or path == "Dockerfile":
        assert "packages/ge-core/tests" not in roots


@pytest.mark.parametrize(
    ("path", "guard"),
    [
        (
            "services/worker/src/ge_worker/main.py",
            "packages/ge-core/tests/test_control_plane_stores_nothing.py",
        ),
        (
            "services/api/src/ge_api/main.py",
            "packages/ge-core/tests/test_control_plane_stores_nothing.py",
        ),
        (
            "packages/plugins/run-analysis/plugin.toml",
            "packages/ge-core/tests/test_run_plugins.py",
        ),
        (
            "packages/plugins/run-analysis/plugin.toml",
            "packages/ge-core/tests/test_plugin_exec.py",
        ),
        (
            "packages/plugins/run-analysis/src/scripts/ra_report.py",
            "packages/ge-core/tests/test_plugin_exec.py",
        ),
        (
            "packages/plugins/run-analysis/src/scripts/ra_report.py",
            "packages/ge-core/tests/test_plugin_exec_integrity.py",
        ),
        (
            "packages/plugins/run-analysis/plugin.toml",
            "packages/ge-core/tests/test_plugin_exec_integrity.py",
        ),
        (
            "packages/plugins/skill-refinement/plugin.toml",
            "packages/ge-core/tests/test_run_plugins.py",
        ),
    ],
)
def test_a_ge_core_guard_runs_when_the_code_it_reads_changes(
    path: str, guard: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worker and API code and shipped plugin manifests select the ge-core tests
    that read them."""
    monkeypatch.chdir(ROOT)
    _no_pick(monkeypatch)
    _quiet(monkeypatch)
    roots, _, _ = gate.touched_surfaces([path])
    assert guard in roots


@pytest.mark.parametrize(
    "path",
    [
        "services/gateway-runtime/src/ge_gateway_runtime/main.py",
        "services/gateway-runtime/pyproject.toml",
        "packages/ge-cloud-run-identity/src/ge_cloud_run_identity/__init__.py",
        "images/gateway-runtime/Dockerfile",
        "uv.lock",
        "infra/litellm/gcp/variables.tf",
        "scripts/build_gateway_runtime_image.py",
    ],
)
def test_the_facade_pin_test_runs_when_an_input_of_its_image_changes(
    path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change to what the gateway facade image is built from selects the pin test."""
    # The real reader's own text, so a refactor that stops naming an input shows up.
    pin = (ROOT / "cli/tests/test_gateway_runtime_pin.py").read_text()
    _write(tmp_path, {"cli/tests/test_gateway_runtime_pin.py": pin})
    monkeypatch.chdir(tmp_path)
    _no_pick(monkeypatch)
    _quiet(monkeypatch, naming=False)
    roots, _, _ = gate.touched_surfaces([path])
    assert "cli/tests/test_gateway_runtime_pin.py" in roots


@pytest.mark.parametrize(
    "path",
    [
        "images/litellm-proxy/Dockerfile",
        "images/litellm-proxy/check_overlay.py",
        "infra/litellm/uv.lock",
        "infra/litellm/gcp/variables.tf",
        "scripts/build_litellm_proxy_image.py",
    ],
)
def test_the_proxy_pin_test_runs_when_an_input_of_its_image_changes(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change to what the LiteLLM proxy image is built from selects its pin test."""
    monkeypatch.chdir(ROOT)
    _no_pick(monkeypatch)
    _quiet(monkeypatch, naming=False)
    roots, _, _ = gate.touched_surfaces([path])
    assert "cli/tests/test_litellm_proxy_pin.py" in roots


@pytest.mark.parametrize(
    ("path", "guard"),
    [
        (
            "services/api/src/ge_api/services/results.py",
            "services/api/tests/test_r4b_trust_ingest_boundary.py",
        ),
        (
            "packages/ge-core/src/ge_core/bundle.py",
            "services/api/tests/test_r4b_trust_ingest_boundary.py",
        ),
        (
            "services/worker/src/ge_worker/main.py",
            "services/api/tests/test_row_lock_strength.py",
        ),
        (
            "packages/ge-core/src/ge_core/bundle.py",
            "services/api/tests/test_row_lock_strength.py",
        ),
    ],
)
def test_a_guard_that_parses_every_source_file_runs_for_each_of_them(
    path: str, guard: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a guard reads sources as text, so no map names it; its registry row does."""
    monkeypatch.chdir(ROOT)
    _no_pick(monkeypatch)
    _quiet(monkeypatch)
    roots, _, _ = gate.touched_surfaces([path])
    assert guard in roots


@pytest.mark.parametrize(
    "tail",
    [
        "tasks/new-case/environment/collect_report.py",
        "tasks/new-case/steps/helper-1/workdir/setup.sh",
    ],
)
def test_a_generated_eval_task_file_is_owned_by_the_generator_test(
    monkeypatch: pytest.MonkeyPatch, tail: str
) -> None:
    """The generator test rebuilds every eval task and compares it, so it owns each task
    file no test names; a new task's code is not refused as unmapped."""
    # Joined, so this file is not the path's own named reader in a real-tree scan.
    path = "packages/plugins/run-analysis/evals/" + tail
    monkeypatch.chdir(ROOT)
    _no_pick(monkeypatch)
    _quiet(monkeypatch)
    roots, _, unknown = gate.touched_surfaces([path])
    assert "packages/plugins/run-analysis/tests/test_eval_generator.py" in roots
    assert path not in unknown


@pytest.mark.parametrize(
    ("plugin", "owner", "tail"),
    [
        (
            "run-analysis",
            "test_eval_generator.py",
            "tasks/new-case/steps/helper-1/workdir/setup.sh",
        ),
    ],
)
def test_each_plugins_eval_tasks_are_owned_by_its_own_generator_test(
    tmp_path: Path, plugin: str, owner: str, tail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each plugin's task files are owned by the test that rebuilds and compares that
    plugin's tasks, never another plugin's."""
    # Joined here: naming the path in this file would alone count as an owner.
    path = f"packages/plugins/{plugin}/evals/" + tail
    _write(tmp_path, {f"packages/plugins/{plugin}/tests/{owner}": ""})
    monkeypatch.chdir(tmp_path)
    assert gate._tree_owners(path) == [f"packages/plugins/{plugin}/tests/{owner}"]


def test_a_file_beside_the_plugins_selects_no_folder_that_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`packages/plugins/README.md` is in no plugin; pytest cannot run a folder
    that is not there."""
    _fixture(monkeypatch, tmp_path, {"packages/plugins/README.md": "# Plugins\n"})
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["packages/plugins/README.md"])
    assert "packages/plugins/tests" not in roots


def test_a_plugin_with_no_suite_selects_no_folder_that_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin folder may hold a card and no tests; pytest cannot run a folder that is
    not there, and exits 4 on one."""
    _fixture(
        monkeypatch, tmp_path, {"packages/plugins/no-suite-card/README.md": "# Card\n"}
    )
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["packages/plugins/no-suite-card/README.md"])

    assert "packages/plugins/no-suite-card/tests" not in roots


def test_every_shared_guard_names_a_test_that_exists() -> None:
    """A renamed guard would silently drop from selection, so each row's test exists."""
    assert [
        guard for guard in gate.SHARED_GUARD_INPUTS if not (ROOT / guard).is_file()
    ] == []


def _baking_plugins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A plugin tree where run-analysis and task-qa bake the shared component."""
    _fixture(
        monkeypatch,
        tmp_path,
        {
            "packages/plugins/run-analysis/plugin.toml": (
                '[skill]\nshared = ["failure-analysis"]\n'
            ),
            "packages/plugins/run-analysis/tests/test_run.py": "def test_x(): pass\n",
            "packages/plugins/task-qa/plugin.toml": (
                '[skill]\nshared = ["failure-analysis"]\n'
            ),
            "packages/plugins/task-qa/tests/test_qa.py": "def test_x(): pass\n",
            "packages/plugins/alert-triage/plugin.toml": "[skill]\nshared = []\n",
            "packages/plugins/alert-triage/tests/test_intake.py": (
                "def test_x(): pass\n"
            ),
        },
    )


def test_a_shared_component_selects_the_suite_of_every_plugin_that_bakes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file under `packages/plugins/shared/<name>/` sits in no plugin's folder, so
    each plugin whose `[skill] shared` names it runs its suite, or an edit runs none."""
    # Joined here: naming the path in this file would alone count as a reader.
    path = "packages/plugins/" + "shared/failure-analysis/METHOD.md"
    _baking_plugins(monkeypatch, tmp_path)
    _write(tmp_path, {path: "# Method\n"})
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces([path])
    assert "packages/plugins/run-analysis/tests" in roots
    assert "packages/plugins/task-qa/tests" in roots
    assert "packages/plugins/shared/tests" not in roots
    # alert-triage has a suite but bakes no shared component, so it stays out.
    assert "packages/plugins/alert-triage/tests" not in roots


def test_shared_component_code_is_owned_by_every_plugin_that_bakes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python under a shared component takes the `_tree_owners` path, not the Markdown
    one, and must still select each declaring plugin's suite."""
    # Joined, so this file is not the path's own named reader in a real-tree scan.
    path = "packages/plugins/" + "shared/failure-analysis/helper.py"
    suites = ["packages/plugins/run-analysis/tests", "packages/plugins/task-qa/tests"]
    _baking_plugins(monkeypatch, tmp_path)
    _no_pick(monkeypatch)
    assert gate._tree_owners(path) == suites
    _quiet(monkeypatch)
    roots, _, _ = gate.touched_surfaces([path])
    assert set(suites) <= set(roots)


@pytest.mark.parametrize(
    "files", [(), ("conftest.py", "helpers.py")], ids=["gone", "helpers-only"]
)
def test_shared_component_code_skips_a_baking_plugin_with_no_tests(
    monkeypatch, tmp_path, files
) -> None:
    """A baking plugin whose suite is gone or holds only helpers is left out, as the
    Markdown route does, so pytest is never handed a folder with nothing to collect."""
    path = "packages/plugins/" + "shared/failure-analysis/helper.py"
    suite = tmp_path / "tests"
    for name in files:
        suite.mkdir(exist_ok=True)
        (suite / name).write_text("")
    baking = ["packages/plugins/run-analysis/tests", str(suite)]
    monkeypatch.setattr(gate, "plugin_suites", lambda _path: baking)
    assert gate._tree_owners(path) == ["packages/plugins/run-analysis/tests"]


def test_another_plugin_manifest_does_not_select_the_run_analysis_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin manifest runs that plugin's suite, never another plugin's."""
    path = "packages/plugins/task-qa/plugin.toml"
    files = {
        path: "[skill]\n",
        "packages/plugins/task-qa/tests/test_task.py": "def test_task(): pass\n",
        "packages/plugins/run-analysis/tests/test_report.py": (
            "def test_report(): pass\n"
        ),
        "packages/ge-core/tests/test_plugin_exec.py": (
            "from ge_core.layer_manifest import plugins_root\nROOT = plugins_root()\n"
        ),
        "packages/ge-core/tests/test_run_plugins.py": (
            'REPO_PLUGINS = Path(__file__).parents[3] / "packages" / "plugins"\n'
            'MANIFEST = REPO_PLUGINS / "run-analysis" / "plugin.toml"\n'
        ),
    }
    _fixture(monkeypatch, tmp_path, files)
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces([path])
    assert roots == ["packages/plugins/task-qa/tests"]
    assert "packages/ge-core/tests/test_plugin_exec.py" not in roots
    assert "packages/ge-core/tests/test_run_plugins.py" not in roots


def test_a_plugin_prompt_selects_its_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin's Markdown prompt runs that plugin's suite, as its manifest does; the
    manifest test alone cannot catch a broken Markdown path."""
    _fixture(
        monkeypatch,
        tmp_path,
        {
            "packages/plugins/alert-triage/src/intake/prompts/triage.md": "# T\n",
            "packages/plugins/alert-triage/tests/test_intake.py": (
                "def test_x(): pass\n"
            ),
        },
    )
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(
        ["packages/plugins/alert-triage/src/intake/prompts/triage.md"]
    )

    assert "packages/plugins/alert-triage/tests" in roots


def test_a_named_doc_fixture_runs_its_readers_and_not_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixture a test names runs that test, never the whole owning suite, so a scoped
    push does not grow into unrelated tests."""
    parts = ("services", "api", "tests", "data", "notes.md")
    _fixture(
        monkeypatch,
        tmp_path,
        {
            "/".join(parts): "# Notes\n",
            "services/api/tests/test_prompt_workspaces_api.py": (
                'NOTES = ROOT / "notes.md"\n'
            ),
            "services/api/tests/test_uploads.py": "def test_uploads(): pass\n",
        },
    )
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["/".join(parts)])

    assert "services/api/tests/test_prompt_workspaces_api.py" in roots
    assert "services/api/tests" not in roots


def test_a_doc_in_a_root_with_no_runnable_tests_selects_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registered root holding only helpers cannot run; adding it would exit 5 and
    reject the push a fixture edit started."""
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "cli" / "tests"
    root.mkdir(parents=True)
    (root / "conftest.py").write_text("")
    roots, _, _ = gate.touched_surfaces(["cli/tests/data/notes.md"])

    assert "cli/tests" not in roots


def test_an_unimported_plugin_source_stays_unmapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin's Python file nothing imports or names keeps the map's selection; with
    none it is unmapped, never handed the plugin's suite."""
    # Split here: a literal name would make this test the file's own named reader.
    name = "never" + "_imported.py"
    parts = ("packages", "plugins", "run-analysis", "src", "scripts", name)
    path = "/".join(parts)
    monkeypatch.chdir(tmp_path)
    _no_pick(monkeypatch)
    _tracked(monkeypatch, [])
    roots, _, unknown = gate.touched_surfaces([path])

    assert "packages/plugins/run-analysis/tests" not in roots
    assert unknown == [path]


def test_a_plugin_script_runs_the_plugin_suite_that_can_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin's script is code, so the plugin's runnable suite is selected and the
    path stays mapped."""
    path = "packages/plugins/alert-triage/src/run.sh"
    files = {
        path: "#!/bin/sh\n",
        "packages/plugins/alert-triage/tests/test_intake.py": "def test_x(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    _no_pick(monkeypatch)
    roots, _, unknown = gate.touched_surfaces([path])

    assert "packages/plugins/alert-triage/tests" in roots
    assert unknown == []


@pytest.mark.parametrize("suite", ["conftest", "absent"])
def test_plugin_code_with_no_runnable_suite_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite: str
) -> None:
    """A plugin's script is code: a folder of helpers, or none, is no suite to run it,
    so the push is refused rather than admitted with nothing selected."""
    path = "packages/plugins/no-suite-card/hooks/run.sh"
    files: dict[str, str] = {path: "#!/bin/sh\n"}
    if suite == "conftest":
        files["packages/plugins/no-suite-card/tests/conftest.py"] = ""
    _fixture(monkeypatch, tmp_path, files)
    _no_pick(monkeypatch)
    _, _, unknown = gate.touched_surfaces([path])

    assert unknown == [path]


def test_a_plugin_fixture_under_a_nested_tests_folder_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin fixture inside a folder named `tests` that no registered root holds is
    no asset: it fails closed like the API one, never only the temp guard."""
    # Split, so this file is not the path's own named reader in a real-tree scan.
    path = "packages/plugins/" + "alert-triage/src/tests/data/x.md"
    _fixture(monkeypatch, tmp_path, {path: "{}\n"})
    _no_pick(monkeypatch)
    _, _, unknown = gate.touched_surfaces([path])

    assert unknown == [path]


def test_a_fixture_in_a_folder_ci_does_not_run_selects_the_tests_that_name_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder no partition holds is no root, but the test that names the fixture
    still runs, so a change is never silently unselected."""
    parts = ("cli", "example", "gateway-smoke-hello", "tests", "test.sh")
    # The real reader's own text, so a refactor that stops naming the verifier shows up.
    smoke = (ROOT / "cli/tests/test_gateway_smoke.py").read_text()
    _fixture(
        monkeypatch,
        tmp_path,
        {"/".join(parts): "#!/bin/sh\n", "cli/tests/test_gateway_smoke.py": smoke},
    )
    _no_pick(monkeypatch)
    roots, _, unknown = gate.touched_surfaces(["/".join(parts)])

    assert "cli/tests/test_gateway_smoke.py" in roots
    assert unknown == []


def test_an_unowned_fixture_in_an_unregistered_folder_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixture under a folder named `tests` that no registered root holds has no
    suite, so the gate refuses it instead of passing with nothing selected."""
    paths = [f"services/api/src/tests/fixture.{suffix}" for suffix in ("json", "md")]
    _fixture(monkeypatch, tmp_path, {path: "{}\n" for path in paths})
    _no_pick(monkeypatch)
    for path in paths:
        _, _, unknown = gate.touched_surfaces([path])

        assert unknown == [path]


def test_a_plugin_manifest_selects_its_own_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manifest edit runs the plugin's own tests, as a prompt edit already does."""
    _fixture(
        monkeypatch,
        tmp_path,
        {
            "packages/plugins/alert-triage/plugin.toml": 'name = "triage"\n',
            "packages/plugins/alert-triage/tests/test_intake.py": (
                "def test_x(): pass\n"
            ),
        },
    )
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["packages/plugins/alert-triage/plugin.toml"])

    assert "packages/plugins/alert-triage/tests" in roots


def test_a_plugin_manifest_selects_no_folder_that_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin may hold a card and no tests; pytest exits 4 on a missing folder."""
    _fixture(
        monkeypatch,
        tmp_path,
        {"packages/plugins/no-suite-card/plugin.toml": 'name = "card"\n'},
    )
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["packages/plugins/no-suite-card/plugin.toml"])

    assert "packages/plugins/no-suite-card/tests" not in roots


def test_a_plugin_source_keeps_its_import_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin's Python source runs the tests the map and imports reach, never its
    whole suite (Tests rule 1): only a non-Python plugin file names its suite."""
    source = "packages/plugins/alert-triage/src/intake/__init__.py"
    reader = "packages/plugins/alert-triage/tests/test_intake_package.py"
    files = {
        source: "VALUE = 1\n",
        reader: (
            'import importlib\n\nMODULE = importlib.import_module("intake")\n\n\n'
            "def test_value():\n    assert MODULE.VALUE\n"
        ),
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, _, _ = gate.touched_surfaces([source])

    assert reader in roots
    assert "packages/plugins/alert-triage/tests" not in roots


def test_only_a_plugin_file_selects_a_plugin_suite() -> None:
    """`python_surface` answers for `cli/`, `packages/*` and `services/*` too, so the
    rule asks it of a plugin's non-Python file alone; a source keeps the map's."""
    for source in (
        "services/api/src/ge_api/visibility.py",
        "packages/ge-core/src/ge_core/plugin_exec.py",
        "packages/plugins/alert-triage/src/intake/__init__.py",
    ):
        assert gate.plugin_asset_suites(source) == []
    manifest = "packages/plugins/alert-triage/plugin.toml"
    assert gate.plugin_asset_suites(manifest) == ["packages/plugins/alert-triage/tests"]
    # The doc beside the plugins is in no plugin, and pytest cannot run that folder.
    assert gate.plugin_asset_suites("packages/plugins/README.md") == []
    # Only the plugin's own `tests/` is a test folder; a folder merely named one is not.
    nested = "packages/plugins/alert-triage/src/tests/schema.json"
    assert gate.plugin_asset_suites(nested) == ["packages/plugins/alert-triage/tests"]


@pytest.mark.parametrize(
    ("parts", "suite"),
    [
        (
            ("packages", "plugins", "alert-triage", "tests", "data", "unheard-of.md"),
            "packages/plugins/alert-triage/tests",
        ),
        (("services", "api", "tests", "data", "unheard-of.md"), "services/api/tests"),
    ],
)
def test_a_doc_inside_a_test_root_runs_its_suite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parts: tuple[str, ...],
    suite: str,
) -> None:
    """A Markdown fixture under a test root is test data: its readers, else its own
    suite, as every other file under `tests/` is selected."""
    _fixture(
        monkeypatch,
        tmp_path,
        {
            "/".join(parts): "# Data\n",
            f"{suite}/test_uploads.py": "def test_uploads(): pass\n",
        },
    )
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["/".join(parts)])

    assert suite in roots


@pytest.mark.parametrize("suffix", ["x.json", "x.md"])
def test_an_eval_task_fixture_keeps_its_generator_and_no_folder_of_its_own(
    suffix: str,
) -> None:
    """A generated task's own `tests/` folder is no CI partition: its generator test
    owns the file, and naming that folder would plan every suite."""
    parts = (
        "packages",
        "plugins",
        "run-analysis",
        "evals",
        "tasks",
        "ra-00000000",
        "steps",
        "master",
        "tests",
        "rubric",
        suffix,
    )
    roots, _, unknown = gate.touched_surfaces(["/".join(parts)])

    assert "packages/plugins/run-analysis/tests/test_eval_generator.py" in roots
    assert "/".join(parts[:9]) not in roots
    assert unknown == []


def test_a_plugin_owned_tree_file_keeps_its_one_owner() -> None:
    """The registry row names the one test that rebuilds an eval task, so the plugin's
    whole suite does not also run (Tests rule 1)."""
    path = "packages/plugins/run-analysis/evals/tasks/new-case/Dockerfile"
    roots, _, _ = gate.touched_surfaces([path])

    assert "packages/plugins/run-analysis/tests/test_eval_generator.py" in roots
    assert "packages/plugins/run-analysis/tests" not in roots


def test_a_plugin_suite_with_no_runnable_tests_selects_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder of helpers is no pytest target: a bare `conftest.py` would exit 5 and
    fail the push a manifest edit started."""
    monkeypatch.chdir(tmp_path)
    suite = tmp_path / "packages" / "plugins" / "helpers" / "tests"
    suite.mkdir(parents=True)
    (suite / "conftest.py").write_text("")
    roots, _, unknown = gate.touched_surfaces(["packages/plugins/helpers/plugin.toml"])

    assert "packages/plugins/helpers/tests" not in roots
    assert unknown == []


def test_an_unnamed_plugin_asset_runs_its_suite_and_stays_mapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An asset no test names yet still belongs to its plugin, so it runs that suite
    and is not reported unmapped, which fails the plan over to every suite."""
    asset = "packages/plugins/alert-triage/schemas/new.json"
    _fixture(
        monkeypatch,
        tmp_path,
        {
            asset: "{}\n",
            "packages/plugins/alert-triage/tests/test_intake.py": (
                "def test_x(): pass\n"
            ),
        },
    )
    _no_pick(monkeypatch)
    roots, _, unknown = gate.touched_surfaces([asset])

    assert "packages/plugins/alert-triage/tests" in roots
    assert unknown == []


def test_a_plugin_test_fixture_is_not_a_plugin_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a plugin file outside its `tests/` is an asset; its own test data selects
    no suite by itself, even when the plugin's suite is there and runnable."""
    fixture = "packages/plugins/alert-triage/tests/data/fixture.json"
    asset = "packages/plugins/alert-triage/schemas/new.json"
    _write(
        tmp_path,
        {
            fixture: "{}\n",
            asset: "{}\n",
            "packages/plugins/alert-triage/tests/test_intake.py": (
                "def test_x(): pass\n"
            ),
        },
    )
    monkeypatch.chdir(tmp_path)

    assert gate.plugin_asset_path(fixture) is False
    assert gate.plugin_asset_suites(fixture) == []
    assert gate.plugin_asset_path(asset) is True
    assert gate.plugin_asset_suites(asset) == ["packages/plugins/alert-triage/tests"]


def test_unrelated_shared_file_does_not_select_storage_guard() -> None:
    """A workflow without a storage-guard input keeps its ordinary readers."""
    roots, _, _ = gate.touched_surfaces([".github/workflows/new-check.yml"])
    assert "packages/ge-core/tests/test_storage_removal_guard.py" not in roots


def test_a_guide_media_script_is_no_longer_unmapped_code() -> None:
    """The tour's capture scripts run by hand, so `lint` owns them; only that folder."""
    script = "ramp-up/public/media/job-lifecycle/trace_workflow.py"
    assert gate.touched_surfaces([script])[2] == []
    assert gate.touched_surfaces(["ramp-up/src/page.tsx"])[2] == [
        "ramp-up/src/page.tsx"
    ]


@pytest.mark.parametrize("path", ["Dockerfile.py", ".env.js"])
def test_generic_guard_does_not_replace_unmapped_code_fallback(path: str) -> None:
    """A filename guard supplements rather than classifies unknown executable code."""
    roots, _, unknown = gate.touched_surfaces([path])
    assert "packages/ge-core/tests/test_storage_removal_guard.py" in roots
    assert unknown == [path]


def test_landing_code_is_owned_by_its_node_package() -> None:
    """landing/ scripts and tests belong to the landing package, not unmapped code."""
    paths = ["landing/worker/contact.ts", "landing/tests/contact.test.mjs"]
    # This file names the paths as test data; the temp-folder guard reads the script.
    assert gate.touched_surfaces(paths) == (
        ["cli/tests/test_temp_folder_guard.py", "cli/tests/test_prepush_scope.py"],
        False,
        [],
    )
    assert gate.node_packages(paths) == ["landing/"]
    assert gate.node_packages(["web/src/app/page.tsx"]) == []


def test_the_app_brand_mark_also_runs_the_landing_package() -> None:
    """Changing web's brand mark runs landing, whose favicon is built from it."""
    assert gate.node_packages(["web/src/components/brand-mark.tsx"]) == ["landing/"]


def test_the_app_sector_hues_also_run_the_landing_package() -> None:
    """Changing web's sector hues runs landing, whose test checks the pie's copy."""
    assert gate.node_packages(["web/src/components/analyze-board/board-theme.ts"]) == [
        "landing/"
    ]


def test_execute_gate_runs_the_landing_check_and_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A landing change installs its lockfile, then runs its check and tests."""
    (tmp_path / "landing/worker").mkdir(parents=True)
    (tmp_path / "landing/worker/contact.ts").write_text("export {};\n")
    monkeypatch.chdir(tmp_path)
    commands: list[list[str]] = []
    monkeypatch.setattr(
        gate, "run", lambda command, **_kwargs: commands.append(command)
    )
    monkeypatch.setattr(gate, "_run_shared_contracts", lambda completion: None)
    monkeypatch.setattr(gate, "execute", lambda *args, **kwargs: None)
    gate.execute_gate(["landing/worker/contact.ts"])
    assert commands[-3:] == [
        ["pnpm", "install", "--frozen-lockfile"],
        ["pnpm", "run", "check"],
        ["pnpm", "test"],
    ]


def test_landing_installs_even_when_node_modules_already_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale install from an older lockfile is refreshed before the landing checks."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "landing" / "node_modules").mkdir(parents=True)
    commands: list[list[str]] = []
    monkeypatch.setattr(
        gate, "run", lambda command, **_kwargs: commands.append(command)
    )
    gate.run_node_packages(["landing/worker/contact.ts"])
    assert commands[0] == ["pnpm", "install", "--frozen-lockfile"]


def test_a_test_helper_selects_the_tests_that_reach_it_not_its_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A helper runs the tests that name it, through other helpers; a conftest runs its
    directory; a helper nothing names keeps its root."""
    monkeypatch.chdir(tmp_path)
    files = {
        "services/api/tests/prompt_helpers.py": "def make(): pass\n",
        "services/api/tests/review_helpers.py": "from prompt_helpers import make\n",
        "services/api/tests/test_prompts.py": "from prompt_helpers import make\n",
        "services/api/tests/test_reviews.py": "from review_helpers import make\n",
        "services/api/tests/test_other.py": "def test_other(): pass\n",
        "services/api/tests/orphan_helpers.py": "X = 1\n",
        "services/api/tests/ui/conftest.py": "import pytest\n",
        "services/api/tests/ui/test_ui.py": "def test_ui(): pass\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.tests_reaching("services/api/tests/prompt_helpers.py") == [
        "services/api/tests/test_prompts.py",
        "services/api/tests/test_reviews.py",
    ]
    assert gate.tests_reaching("services/api/tests/ui/conftest.py") == [
        "services/api/tests/ui"
    ]
    assert gate.tests_reaching("services/api/tests/orphan_helpers.py") == [
        "services/api/tests"
    ]


def test_a_helper_reading_a_changed_path_selects_the_tests_that_use_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A support module naming a script runs the tests importing it, not its suite."""
    monkeypatch.chdir(tmp_path)
    files = {
        "services/worker/tests/image_helpers.py": (
            'SCRIPT = ROOT / "scripts" / "build_image.py"\n'
        ),
        "services/worker/tests/test_images.py": "from image_helpers import SCRIPT\n",
        "services/worker/tests/test_other.py": "def test_other(): pass\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.touched_surfaces(["scripts/build_image.py"])[0] == [
        "cli/tests/test_temp_folder_guard.py",
        "services/worker/tests/test_images.py",
    ]


def test_a_helper_in_a_subfolder_reaches_tests_importing_it_by_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`from fixtures.probe import x` names the helper as much as a bare import."""
    monkeypatch.chdir(tmp_path)
    files = {
        "packages/ge-core/tests/fixtures/probe.py": "X = 1\n",
        "packages/ge-core/tests/test_probe.py": "from fixtures.probe import X\n",
        "packages/ge-core/tests/test_other.py": "def test_other(): pass\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.tests_reaching("packages/ge-core/tests/fixtures/probe.py") == [
        "packages/ge-core/tests/test_probe.py"
    ]


def test_an_infra_file_selects_the_tests_naming_it_or_a_folder_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard that scans all of infra/ runs, as does a reader of the file, and no
    suite runs whole."""
    monkeypatch.chdir(tmp_path)
    files = {
        "packages/ge-core/tests/test_temporal.py": (
            'CONFIG = "infra/temporal/dynamicconfig.yaml"\n'
        ),
        "cli/tests/test_infra_guard.py": 'FILES = (ROOT / "infra").rglob("*")\n',
        "packages/ge-core/tests/test_other.py": "def test_other(): pass\n",
        "infra/temporal/dynamicconfig.yaml": "limits: {}\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.touched_surfaces(["infra/temporal/dynamicconfig.yaml"])[0] == [
        "packages/ge-core/tests/test_temporal.py",
        "cli/tests/test_infra_guard.py",
    ]


def test_a_helper_no_test_imports_adds_no_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture script run by hand names uv.lock, but no test imports it."""
    monkeypatch.chdir(tmp_path)
    files = {
        "services/worker/tests/capture_fixture.py": 'LOCK = ROOT / "uv.lock"\n',
        "services/worker/tests/test_other.py": "def test_other(): pass\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.touched_surfaces(["uv.lock"])[0] == []


def test_a_reader_of_another_infra_file_is_not_a_folder_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ROOT / "infra" / "x" / "y.py"` reads a file; `ROOT / "infra"` reads the tree."""
    monkeypatch.chdir(tmp_path)
    files = {
        "cli/tests/test_sibling.py": 'FILE = ROOT / "infra" / "litellm" / "x.py"\n',
        "cli/tests/test_tree.py": 'TREE = ROOT / "infra"\n',
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.touched_surfaces(["infra/temporal/dynamicconfig.yaml"])[0] == [
        "cli/tests/test_tree.py"
    ]


@pytest.mark.parametrize(
    "path",
    ["infra/litellm/Dockerfile", "images/verifier/Dockerfile", "tasks/x/task.toml"],
)
def test_an_image_definition_runs_the_scanner_of_every_node_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The scanner's `SCANS` covers every image definition, though no test names the
    one that changed."""
    scanner = "cli/tests/test_aikido_dependency_floors.py"
    files = {scanner: _scans_of(scanner), path: "FROM node:24\n"}
    _fixture(monkeypatch, tmp_path, files)
    assert scanner in gate.touched_surfaces([path])[0]


def test_a_module_of_constants_selects_the_tests_importing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module of models or constants has no body to run: its tests are those
    importing it, directly or through a helper."""
    files = {
        "services/api/src/ge_api/rows.py": "LIMIT = 1\n",
        "services/api/tests/row_helpers.py": "from ge_api.rows import LIMIT\n",
        "services/api/tests/test_rows.py": "from ge_api.rows import LIMIT\n",
        "services/api/tests/test_helped.py": "from row_helpers import LIMIT\n",
        "services/api/tests/test_other.py": "from ge_api.visibility import count\n",
        "services/api/src/ge_api/router.py": "from ge_api.rows import LIMIT\n",
        "services/api/tests/test_router.py": "def test_router(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    roots, _, _ = gate.touched_surfaces(["services/api/src/ge_api/rows.py"])
    assert sorted(roots) == [
        "services/api/tests/test_helped.py",
        "services/api/tests/test_rows.py",
    ]


@pytest.mark.parametrize(
    "conftest",
    ["services/api/tests/gone/conftest.py", "services/api/tests/data/conftest.py"],
)
def test_a_conftest_folder_pytest_cannot_run_keeps_the_test_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conftest: str
) -> None:
    """A gone folder exits 4, one with no tests exits 5, and either blocks a push."""
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "services/api/tests"
    (root / "data").mkdir(parents=True)
    (root / "data/conftest.py").write_text("X = 1\n")
    (root / "test_a.py").write_text("def test_a(): pass\n")
    assert gate.tests_reaching(conftest) == ["services/api/tests"]


def test_a_package_init_is_named_by_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests import `fixtures`; `__init__` matches any class's `def __init__`."""
    monkeypatch.chdir(tmp_path)
    files = {
        "cli/tests/fixtures/__init__.py": "X = 1\n",
        "cli/tests/test_uses.py": "from fixtures import X\n",
        "cli/tests/test_class.py": "class A:\n    def __init__(self): pass\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    assert gate.tests_reaching("cli/tests/fixtures/__init__.py") == [
        "cli/tests/test_uses.py"
    ]


def test_package_initializer_imports_count_without_expanding_conftest_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Package imports run the initializer; conftest helpers stay scoped."""
    files = {
        "services/api/src/ge_api/db/__init__.py": "from ge_api.db.rows import R\n",
        "services/api/src/ge_api/db/rows.py": "R = 1\n",
        "services/api/tests/conftest.py": "import row_helpers\n",
        "services/api/tests/row_helpers.py": "from ge_api.db.rows import R\n",
        "services/api/tests/test_pkg.py": "from ge_api.db import R\n",
        "services/api/tests/test_rows.py": "from ge_api.db.rows import R\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    package, _, unknown = gate.touched_surfaces(
        ["services/api/src/ge_api/db/__init__.py"]
    )
    assert package == [
        "services/api/tests/test_pkg.py",
        "services/api/tests/test_rows.py",
    ]
    assert unknown == []
    model, _, _ = gate.touched_surfaces(["services/api/src/ge_api/db/rows.py"])
    assert model == ["services/api/tests/test_rows.py"]


def test_zero_sources_are_owned_by_the_npm_package() -> None:
    """Zero source changes select the package instead of the unknown-code fallback."""
    paths = [
        "services/zero/src/launcher.ts",
        "services/zero/src/publication-fingerprint.ts",
    ]
    _, _, unknown = gate.touched_surfaces(paths)
    assert unknown == []
    assert gate.node_packages(paths) == ["services/zero/"]


def test_a_zero_source_selects_the_strip_comments_owner_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every Zero source is stripped by the hosted-image test, so an edit selects it."""
    monkeypatch.chdir(tmp_path)
    owner = tmp_path / "packages/ge-core/tests/test_build_hosted_image_script.py"
    owner.parent.mkdir(parents=True)
    owner.write_text("")
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces(["services/zero/src/search-words.generated.ts"])
    assert str(owner.relative_to(tmp_path)) in roots


@pytest.mark.parametrize(
    "path",
    [
        "services/zero/src/search-words.generated.ts",
        "scripts/search-words.generated.json",
    ],
)
def test_each_generated_search_words_output_selects_its_freshness_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The freshness test rebuilds both generated files, so each edit selects it."""
    monkeypatch.chdir(tmp_path)
    owner = tmp_path / "services/api/tests/test_generate_search_words.py"
    owner.parent.mkdir(parents=True)
    owner.write_text("")
    _no_pick(monkeypatch)
    roots, _, _ = gate.touched_surfaces([path])
    assert str(owner.relative_to(tmp_path)) in roots


def test_motion_sources_are_owned_by_their_node_package() -> None:
    """Motion's Remotion sources select their package, not the unknown-code fallback."""
    paths = ["motion/src/compositions/how-it-starts.tsx", "motion/remotion.config.ts"]
    _, _, unknown = gate.touched_surfaces(paths)
    assert unknown == []
    assert gate.node_packages(paths) == ["motion/"]


def test_a_web_file_motion_imports_also_runs_the_motion_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing a web component Motion renders runs Motion's type check."""
    changed = ["web/src/components/campaign-board/campaign-setup.tsx"]
    (tmp_path / "motion").mkdir()
    seen: list[tuple[str, str, tuple[str, ...]]] = []

    def graph(root: str, tsconfig: str, install: tuple[str, ...]) -> frozenset[str]:
        """Answer a graph that holds the changed file beside another web file."""
        seen.append((root, tsconfig, install))
        return frozenset({*changed, "web/src/other.ts"})

    monkeypatch.setattr(gate, "compile_graph", graph)
    monkeypatch.chdir(tmp_path)
    assert gate.node_packages(changed) == ["motion/"]
    assert seen == [
        (
            str(tmp_path.resolve()),
            gate.NODE_PACKAGE_GRAPHS["motion/"][0],
            gate.NODE_PACKAGE_GRAPHS["motion/"][1],
        )
    ]


def test_a_web_page_motion_does_not_compile_leaves_motion_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A web file outside motion's compile graph runs no Motion check."""
    changed = ["web/src/app/page.tsx"]
    (tmp_path / "motion").mkdir()
    monkeypatch.setattr(
        gate, "compile_graph", lambda *_args: frozenset({"motion/src/other.ts"})
    )
    monkeypatch.chdir(tmp_path)
    assert gate.node_packages(changed) == []


def test_a_tree_without_motion_never_selects_it_through_the_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch pushed from before motion existed has no `motion/` to install or break,
    so its web changes run no Motion check (#2530 review)."""
    root = tmp_path.resolve()
    (root / "web/src").mkdir(parents=True)
    (root / "web/src/page.tsx").write_text("export {};\n")
    _use_graph(root, monkeypatch, ["false"])
    assert gate.node_packages(["web/src/page.tsx", "web/src/gone.ts"]) == []


def test_a_deleted_path_runs_motion_only_in_a_folder_its_graph_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted path in a folder the graph reaches runs Motion's check, since tsc
    cannot list it; a present path, or one deleted elsewhere, runs nothing."""
    (tmp_path / "web/src").mkdir(parents=True)
    (tmp_path / "motion").mkdir()
    (tmp_path / "web/src/other.ts").write_text("export {};\n")
    graph = frozenset({"web/src/lib/kept.ts"})
    monkeypatch.setattr(gate, "compile_graph", lambda root, tsconfig, install: graph)
    monkeypatch.chdir(tmp_path)
    assert gate.node_packages(["web/src/other.ts"]) == []
    assert gate.node_packages(["web/src/gone.ts"]) == ["motion/"]
    assert gate.node_packages(["cli/tests/fixtures/gone.json"]) == []
    assert gate.node_packages(["gone.ts"]) == []


def test_a_python_and_markdown_change_never_runs_tsc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a TS, JS or JSON path reads a compile graph, so a Python push starts no
    tsc."""

    def no_process(*args: object, **kwargs: object) -> None:
        """Fail the test if anything starts a process."""
        raise AssertionError(f"started {args!r}")

    monkeypatch.setattr(gate, "compile_graph", REAL_COMPILE_GRAPH)
    monkeypatch.setattr(gate.subprocess, "run", no_process)
    REAL_COMPILE_GRAPH.cache_clear()
    paths = ["services/api/src/ge_api/main.py", "okf/runbooks/pre-push-reviews.md"]
    assert gate.node_packages(paths) == []


def test_motion_installs_web_and_its_lockfile_then_type_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Motion's imports resolve from web, so web installs before motion's check."""
    commands: list[list[str]] = []
    monkeypatch.setattr(
        gate, "run", lambda command, **_kwargs: commands.append(command)
    )
    gate.run_node_packages(["motion/src/fixture.ts"])
    assert commands == [
        ["make", "web/node_modules"],
        ["bun", "install", "--frozen-lockfile"],
        ["bun", "run", "typecheck"],
        ["bun", "run", "test"],
    ]


def test_zero_runs_its_lockfile_types_and_isolated_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero skips install scripts and runs its tests under the shared lock."""
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    gate.run_node_packages(["services/zero/src/launcher.ts"])
    assert commands == [
        ["npm", "--prefix", "services/zero", "ci", "--ignore-scripts"],
        ["npm", "--prefix", "services/zero", "run", "type-check"],
        [
            "uv",
            "run",
            "python",
            "scripts/suite_lock.py",
            "--",
            "uv",
            "run",
            "python",
            "scripts/run_zero_tests.py",
        ],
    ]


def test_module_maps_read_plugin_includes_from_the_pushed_tree(tmp_path) -> None:
    """`_module_files` maps the pushed tree, so a `[skill] include` only that tree has
    names its modules there too, not just inside `pick` (PR 1773 review)."""
    plugin = tmp_path / "packages" / "plugins" / "new-plugin"
    module = plugin / "src" / "agent" / "new_agent" / "run.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    (plugin / "plugin.toml").write_text('[skill]\ninclude = ["src/agent"]\n')
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    path = "packages/plugins/new-plugin/src/agent/new_agent/run.py"
    assert gate._module_files(str(tmp_path)).get("new_agent.run") == (path,)


def test_a_lock_change_runs_every_test_that_reads_installed_harbor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Harbor pin move changes the lock, which no Harbor test names."""
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    readers = set(gate.HARBOR_READERS)
    assert "packages/ge-core/tests/test_gcp_batch_egress.py" in readers
    assert "packages/ge-core/tests/test_harness_launch_snapshot.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_artifacts.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_criteria.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_reasoning.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_refusals.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_multistep.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_regrade.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_judge_cache.py" in readers
    assert "packages/ge-core/tests/test_harbor_pin_cpus.py" in readers
    # SE reads Harbor's error policy table at runtime, so a pin move can change it.
    assert "packages/ge-core/tests/test_error_policy.py" in readers
    # `se push` copies Harbor's file selection, held to the installed Harbor's own.
    assert "packages/ge-cli-core/tests/test_publishable_files.py" in readers
    # A renamed reader would drop out of the selection without a word.
    assert all(Path(reader).is_file() for reader in readers)
    assert set(gate._shared_guard_readers("uv.lock")) >= readers


def test_a_package_manifest_alone_selects_no_harbor_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the lock decides what is installed, so a manifest edit stays cheap."""
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    for manifest in (
        "packages/ge-okf/pyproject.toml",
        "packages/ge-core/pyproject.toml",
    ):
        assert not set(gate._shared_guard_readers(manifest)) & set(gate.HARBOR_READERS)


def test_an_api_source_edit_selects_the_follow_path_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new follow-path caller can be in any `ge_api` module, which the guard does
    not name, so each one runs it."""
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    guard = "services/api/tests/test_benchmark_access_marks_boards.py"
    for source in ("services/benchmark_deletion.py", "routers/new.py"):
        path = "services/api/src/ge_api/" + source
        assert guard in gate._shared_guard_readers(path), path


def test_a_workflow_edit_selects_the_timeout_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every workflow change runs the timeout guard, which names none of them."""
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    guard = "cli/tests/test_ci_timeout_guard.py"
    for workflow in (".github/workflows/build-images.yml", ".github/workflows/new.yml"):
        assert guard in gate._shared_guard_readers(workflow), workflow


def test_a_test_edit_selects_the_suite_import_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service test or `pyproject.toml` edit runs the suite-import guard, which names
    no test it reads; a package or cli test edit adds no worker lane for it."""
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    guard = "services/worker/tests/test_suite_sibling_imports.py"
    for test in (
        "services/worker/tests/test_task_qa_benchmark_deletion.py",
        "services/api/tests/test_new_lock_order.py",
        "services/orchestrator/tests/test_new.py",
        "pyproject.toml",
    ):
        assert guard in gate._shared_guard_readers(test), test
    for test in ("packages/ge-core/tests/test_deleted.py", "cli/tests/test_new.py"):
        assert guard not in gate._shared_guard_readers(test), test


def test_a_pnpm_workspace_edit_selects_the_purge_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge test reads every pnpm root from git, so no test names the workspace
    file that changed; each tracked one, and a new root's, still selects it."""
    root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(root)
    purge = "cli/tests/test_pnpm_modules_purge.py"
    listed = [str(p) for p in _workspaces() or []]

    assert listed
    for workspace in [*listed, "new-root/pnpm-workspace.yaml"]:
        assert purge in gate._shared_guard_readers(workspace), workspace


def _venv_canary(monkeypatch: pytest.MonkeyPatch, log: Path) -> None:
    """Replace the gate's checks with a real child that logs the project environment it
    inherits and the folder it runs in."""

    def start(paths: list[str], **kwargs: object) -> None:
        """Start one child, as a project command would, and let it log."""
        shell = 'echo "$UV_PROJECT_ENVIRONMENT $(pwd -P)" >> "$0"'
        subprocess.run(["sh", "-c", shell, str(log)], check=True)

    monkeypatch.setattr(gate, "execute_gate", start)


@pytest.mark.parametrize("target_inside", [False, True], ids=["outside", "inside"])
def test_a_pushed_tree_with_a_linked_venv_is_refused_before_any_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_inside: bool
) -> None:
    """A linked `.venv`, inside or outside the tree, starts no project command and
    is told the fix in one line."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    sha = _commit(repo, {".gitignore": ".venv\n.venv-real/\n", "note.md": "x\n"})
    target = repo / ".venv-real" if target_inside else tmp_path / "sibling" / ".venv"
    target.mkdir(parents=True)
    (repo / ".venv").symlink_to(target)
    log = tmp_path / "canary.log"
    _venv_canary(monkeypatch, log)
    monkeypatch.chdir(repo)
    with pytest.raises(SystemExit) as refused:
        gate.execute_groups(
            ["note.md"], [gate.PushedGroup(sha, ["note.md"])], gate=True
        )
    message = str(refused.value)
    assert f"{repo.resolve()}/.venv" in message and str(target) in message
    assert "remove the link, then run `uv sync`" in message
    assert "UV_PROJECT_ENVIRONMENT unset" in message
    assert "\n" not in message
    assert not log.exists()


@pytest.mark.parametrize("inherited", ["/elsewhere/.venv", None])
def test_each_group_runs_on_its_own_trees_venv_over_an_inherited_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str | None
) -> None:
    """Project commands for each pushed tree get that tree's own absolute `.venv`,
    whatever the caller exported, and the caller's value is back after the call."""
    trees = {"a" * 40: tmp_path / "one", "b" * 40: tmp_path / "two"}
    for tree in trees.values():
        tree.mkdir()
    (tmp_path / "one" / ".venv").mkdir()
    monkeypatch.setattr(gate, "_pushed_tree", lambda sha: nullcontext(trees[sha]))
    if inherited is None:
        monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", inherited)
    log = tmp_path / "canary.log"
    _venv_canary(monkeypatch, log)
    gate.execute_groups([], [(sha, ["note.md"]) for sha in trees], gate=True)
    assert [line.split() for line in log.read_text().splitlines()] == [
        [f"{tree.resolve()}/.venv", str(tree.resolve())] for tree in trees.values()
    ]
    assert os.environ.get("UV_PROJECT_ENVIRONMENT") == inherited


def test_legacy_paths_run_on_the_current_trees_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy list binds its child to the current tree and restores the caller."""
    tree = tmp_path / "checkout"
    tree.mkdir()
    monkeypatch.chdir(tree)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "elsewhere" / ".venv"))
    log = tmp_path / "canary.log"
    _venv_canary(monkeypatch, log)

    gate.execute_groups(["note.md"], [], gate=True)

    assert log.read_text().split() == [f"{tree.resolve()}/.venv", str(tree.resolve())]
    assert os.environ["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / "elsewhere" / ".venv")


def _capture_test_targets(
    monkeypatch: pytest.MonkeyPatch, paths: list[str]
) -> list[str]:
    """Execute only the selector and record the actual bounded-suite targets."""
    calls: list[list[str]] = []
    monkeypatch.setattr(gate, "run_bounded_suite", calls.append)
    monkeypatch.setattr(gate, "install_polling_parser", lambda targets: None)
    gate.execute(paths, lint_python=False)
    return [path for call in calls for path in call]


@pytest.mark.parametrize(
    "mode", ["surfaces", "execute", "evidence"], ids=["surfaces", "execute", "evidence"]
)
def test_changed_test_module_selects_its_importers(tmp_path, monkeypatch, mode):
    """The STA-649 reader still runs when the test module it imports changes."""
    source = "packages/ge-core/tests/test_gcp_batch_runner_live.py"
    reader = "packages/ge-core/tests/test_batch_phase_events.py"
    helper = "packages/ge-core/tests/phase_helpers.py"
    transitive = "packages/ge-core/tests/test_phase_helpers.py"
    files = {
        source: "def replacement(): pass\n",
        reader: "from test_gcp_batch_runner_live import _fake_live_harbor\n",
        helper: "from test_batch_phase_events import run_event\n",
        transitive: "from phase_helpers import run_event\n",
        "packages/ge-core/tests/test_unrelated.py": (
            "# test_gcp_batch_runner_live is a different test\n"
            'MESSAGE = "test_gcp_batch_runner_live"\n'
        ),
        "services/api/tests/test_gcp_batch_runner_live.py": "VALUE = 0\n",
        "services/api/tests/test_other_reader.py": (
            "from test_gcp_batch_runner_live import VALUE\n"
        ),
    }
    _fixture(
        monkeypatch, tmp_path, files, before={source: "def _fake_live_harbor(): pass\n"}
    )
    expected = {reader, transitive}
    if mode == "surfaces":
        roots, web, unknown = gate.touched_surfaces([source], base="base")
        assert set(roots) == expected and not web and not unknown
    elif mode == "execute":
        assert set(_capture_test_targets(monkeypatch, [source])) == expected | {source}
    else:

        def pushed(sha):
            """The requested head is the synthetic tree, not the base."""
            assert sha == "pushed"
            return nullcontext(tmp_path)

        monkeypatch.setattr(gate, "_pushed_tree", pushed)
        monkeypatch.setattr(gate, "project_environment", lambda tree: nullcontext({}))
        group = gate.PushedGroup("pushed", [source], "base", (("M", source),))
        assert set(gate.selected_tests_for_head([group], "pushed")) == expected | {
            source
        }


@pytest.mark.parametrize(
    "source,import_line",
    [
        (
            "cli/tests/test_compile_graph.py",
            "from cli.tests.test_compile_graph import helper",
        ),
        (
            "packages/ge-core/tests/fixtures/test_probe.py",
            "from fixtures.test_probe import helper",
        ),
    ],
    ids=["qualified", "test-root-relative"],
)
def test_changed_test_module_preserves_qualified_imports(
    tmp_path, monkeypatch, source, import_line
):
    """A test's qualified imports select the same runnable reader as bare imports."""
    root = gate.python_test_root(source)
    reader = f"{root}/test_reader.py"
    unrelated = f"{root}/test_unrelated.py"
    files = {
        source: "def helper(): pass\n",
        reader: import_line + "\n",
        unrelated: "import json\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    assert gate.touched_surfaces([source])[0] == [reader]
    assert set(_capture_test_targets(monkeypatch, [source])) == {source, reader}


@pytest.mark.parametrize("renamed", [False, True], ids=["deleted", "renamed"])
def test_removed_test_module_selects_surviving_old_name_importers(
    tmp_path, monkeypatch, renamed
):
    """A missing test file's old-name import can still break collection."""
    source = "packages/ge-core/tests/test_removed.py"
    reader = "packages/ge-core/tests/test_reader.py"
    moved = "packages/ge-core/tests/test_moved.py"
    moved_reader = "packages/ge-core/tests/test_moved_reader.py"
    files = {
        reader: "from test_removed import helper\n",
        "packages/ge-core/tests/test_other.py": "import json\n",
        "services/api/tests/test_other_reader.py": "from test_removed import helper\n",
    }
    if renamed:
        files[moved] = "def helper(): pass\n"
        files[moved_reader] = "from test_moved import helper\n"
    _fixture(monkeypatch, tmp_path, files, before={source: "def helper(): pass\n"})
    paths = [source, moved] if renamed else [source]
    changes = (("R100", source, moved),) if renamed else (("D", source),)
    expected = {reader, moved_reader} if renamed else {reader}
    roots, web, unknown = gate.touched_surfaces(paths, changes=changes, base="base")
    assert set(roots) == expected and not web and not unknown
    assert set(_capture_test_targets(monkeypatch, paths)) == expected | (
        {moved} if renamed else set()
    )


def test_changed_unimported_runnable_test_does_not_select_its_suite(
    tmp_path, monkeypatch
):
    """An isolated runnable test still selects itself, never the whole root."""
    source = "services/api/tests/test_one.py"
    other = "services/api/tests/test_other.py"
    _fixture(
        monkeypatch,
        tmp_path,
        {source: "def test_one(): pass\n", other: "def test_other(): pass\n"},
    )
    assert gate.touched_surfaces([source])[0] == []
    assert _capture_test_targets(monkeypatch, [source]) == [source]


def test_changed_test_module_selects_package_relative_reader(tmp_path, monkeypatch):
    """A sibling imported through a Python package is still a test reader."""
    root = "packages/ge-core/tests/examples"
    source = f"{root}/test_probe.py"
    reader = f"{root}/test_reader.py"
    decoy = "packages/ge-core/tests/other/test_probe.py"
    files = {
        f"{root}/__init__.py": "",
        source: "def helper(): pass\n",
        reader: "from .test_probe import helper\n",
        f"{root}/test_other.py": "import json\n",
        decoy: "def helper(): pass\n",
    }
    _fixture(monkeypatch, tmp_path, files)
    assert gate.touched_surfaces([source])[0] == [reader]
    assert set(_capture_test_targets(monkeypatch, [source])) == {source, reader}
    assert gate.touched_surfaces([decoy])[0] == []


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
def test_a_repository_qualified_import_selects_a_reader_in_another_suite(
    tmp_path, monkeypatch, deleted
):
    """A full-path import resolves from any suite, so its reader runs too; a bare
    import in that other suite is a different module."""
    source = "services/api/tests/test_source.py"
    reader = "packages/ge-core/tests/test_reader.py"
    files = {
        reader: "from services.api.tests.test_source import helper\n",
        "packages/ge-core/tests/test_bare.py": "import test_source\n",
    }
    if not deleted:
        files[source] = "def helper(): pass\n"
    _fixture(monkeypatch, tmp_path, files, before={source: "def helper(): pass\n"})
    changes = (("D" if deleted else "M", source),)
    roots, web, unknown = gate.touched_surfaces([source], changes=changes, base="base")
    assert roots == [reader] and not web and not unknown


@pytest.mark.parametrize(
    "status,old,survivors,allowed",
    [
        ("D", "extra/src/pkg/helper.py", {"docs/old.md": "helper.py"}, True),
        (
            "D",
            "extra/src/pkg/helper.py",
            {"extra/run.sh": "python -m pkg.helper"},
            False,
        ),
        (
            "D",
            "extra/src/pkg/helper.py",
            {"extra/run.py": "from pkg import helper"},
            False,
        ),
        ("D", "catalog/mcp/clock/server.py", {}, False),
        ("A", "extra/src/pkg/helper.py", {}, False),
        ("M", "extra/src/pkg/helper.py", {}, False),
    ],
)
def test_retired_non_surface_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    old: str,
    survivors: dict[str, str],
    allowed: bool,
) -> None:
    """An unmapped deletion needs a package name and no surviving readers."""
    files = dict(survivors)
    if status != "D":
        files[old] = "VALUE = 1\n"
    _fixture(
        monkeypatch,
        tmp_path,
        files,
        before={old: "VALUE = 0\n"} if status != "A" else None,
    )
    _name_search(monkeypatch, files)
    manifest = _manifest(tmp_path, [old], [[status, old]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    if allowed:
        gate.execute_groups(paths, groups, gate=True)
        assert [chosen for chosen, _kwargs in selected] == [[old]]
    else:
        with pytest.raises(ValueError, match="unmapped code") as failure:
            gate.execute_groups(paths, groups, gate=True)
        assert old in str(failure.value)
        assert selected == []


RETIRED = "catalog/mcp/clock/server.py"
FIXTURE = "services/api/tests/data/git_image_components/clock/server.py"
COMPOSE = "services/api/tests/test_image_compose.py"


def _reads(path: str) -> str:
    """A runnable test that reads the file at *path*."""
    return f'from pathlib import Path\n\ndef test_reads(): assert Path("{path}")\n'


def _retired_move(
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    old: str = RETIRED,
    new: str = FIXTURE,
) -> tuple[list[str], bool, list[str]]:
    """Select Git's R100 move of *old* to *new* in a real Git tree holding *files*."""
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    _fixture(monkeypatch, tree, files, before={old: files[new]})
    subprocess.run(["git", "add", "--", *files], check=True)
    return gate.touched_surfaces([old, new], changes=(("R100", old, new),), base="base")


def test_retired_catalog_move_selects_both_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests naming the old place, the catalog or the fixture all run."""
    retired = "cli/tests/test_retired.py"
    guard = "cli/tests/test_polling_guard_common.py"
    files = {
        FIXTURE: "print('clock')\n",
        retired: _reads(RETIRED),
        guard: 'CASES = [("catalog/mcp/server.py", False)]\n\ndef test_guard(): pass\n',
        COMPOSE: _reads(FIXTURE),
        "services/api/tests/data/component.toml": 'run = "python3 -u server.py"\n',
        "docs/history.md": RETIRED,
        "okf/attestations/history.yaml": f"path: {RETIRED}\n",
    }
    _fixture(monkeypatch, tmp_path, files, before={RETIRED: files[FIXTURE]})
    _name_search(monkeypatch, files)
    manifest = _manifest(tmp_path, [RETIRED, FIXTURE], [["R100", RETIRED, FIXTURE]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    gate.execute_groups(paths, groups, gate=True)
    assert [chosen for chosen, _kwargs in selected] == [paths]
    assert {retired, guard, COMPOSE} <= set(selected[0][1]["python_roots"])


@pytest.mark.parametrize(
    "case",
    [
        "docs-dest",
        "unmapped-dest",
        "runnable-test-dest",
        "scripts-dest",
        "non-test-ref",
        "old-still-on-disk",
        "copy-op",
        "empty-test-root",
        "unregistered-test-root",
        "untracked-dest",
        "non-catalog-old",
        "catalog-prefix-old",
        "orphan-helper",
        "unregistered-ref",
    ],
)
def test_retired_catalog_move_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """An invalid source or destination, or a surviving reader, blocks the move."""
    old = {
        "non-catalog-old": "extra/src/pkg/helper.py",
        "catalog-prefix-old": "catalog/mcpx/clock/server.py",
    }.get(case, RETIRED)
    dest = {
        "docs-dest": "docs/server.py",
        "unmapped-dest": "unmapped/dir/server.py",
        "runnable-test-dest": "services/api/tests/test_moved.py",
        "scripts-dest": "scripts/clock.py",
        "unregistered-test-root": "services/api/examples/tests/server.py",
    }.get(case, FIXTURE)
    files: dict[str, str] = {dest: "print('clock')\n"}
    if case not in {"empty-test-root", "runnable-test-dest"}:
        files[COMPOSE] = _reads(dest)
    survivor = {
        "empty-test-root": ("services/api/tests/conftest.py", ""),
        "unregistered-test-root": (
            "services/api/examples/tests/test_server.py",
            "def test_server(): pass\n",
        ),
        "non-test-ref": ("services/api/src/ge_api/spec.py", f'PATH = "{old}"\n'),
        "old-still-on-disk": (old, "print('clock')\n"),
        "orphan-helper": (
            "services/api/tests/launch.py",
            'CWD = "catalog/mcp/clock"\n',
        ),
        "unregistered-ref": ("services/api/examples/tests/run.py", f'RUN = "{old}"\n'),
    }.get(case)
    if survivor:
        files[survivor[0]] = survivor[1]
    untracked = dest if case == "untracked-dest" else old
    tracked = [path for path in files if path != untracked]
    _fixture(
        monkeypatch, tmp_path, files, before={old: "print('clock')\n"}, tracked=tracked
    )
    _name_search(monkeypatch, files)
    op = "C100" if case == "copy-op" else "R100"
    manifest = _manifest(tmp_path, [old, dest], [[op, old, dest]])
    selected = _gate_tree(monkeypatch, tmp_path)
    paths, groups = gate.read_manifest(manifest)
    with pytest.raises(ValueError, match="unmapped code") as failure:
        gate.execute_groups(paths, groups, gate=True)
    assert old in str(failure.value) or dest in str(failure.value)
    assert selected == []


@pytest.mark.parametrize(
    "survivor,text,old,blocked",
    [
        (
            "catalog/mcp/clock/component.toml",
            'run = "python3 -u server.py"',
            RETIRED,
            True,
        ),
        (
            "catalog/mcp/notes/component.toml",
            "run = 'python3 ../clock/server.py'",
            RETIRED,
            True,
        ),
        ("catalog/mcp/clock/client.py", "import server", RETIRED, True),
        (
            "catalog/mcp/clock/component.toml",
            'run = "python3 -m server"',
            RETIRED,
            True,
        ),
        (
            "catalog/mcp/notes/component.toml",
            "run = \"python3 'my server.py'\"",
            "catalog/mcp/clock/my server.py",
            True,
        ),
        ("infra/run.sh", "cd catalog/mcp/clock && python server.py", RETIRED, True),
        ("infra/run.sh", "cd catalog && python mcp/clock/server.py", RETIRED, True),
        (
            "packages/ge-core/src/ge_core/config.py",
            'ROOT = REPO / "catalog" / "mcp"',
            RETIRED,
            True,
        ),
        ("infra/client.py", "from catalog.mcp.clock import server", RETIRED, True),
        ("infra/run.sh", "python3 -m catalog.mcp.clock.server", RETIRED, True),
        ("infra/run.sh", "python3 tools/server.py", RETIRED, False),
        ("infra/ports.py", "PORT = config.catalog.mcp_port", RETIRED, False),
        (
            "catalog/mcp/notes/component.toml",
            'run = "python3 -u main.py"',
            RETIRED,
            False,
        ),
        ("docs/clock.md", "cd catalog/mcp/clock && python server.py", RETIRED, False),
    ],
    ids=[
        "own-descriptor",
        "sibling-relative",
        "sibling-import",
        "bare-module",
        "quoted-space",
        "cd-component",
        "cd-catalog-tail",
        "config-parts",
        "namespace-import",
        "dotted-module",
        "unrelated-server",
        "dotted-word-boundary",
        "catalog-file-not-naming-it",
        "markdown",
    ],
)
def test_retired_catalog_move_refuses_surviving_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    survivor: str,
    text: str,
    old: str,
    blocked: bool,
) -> None:
    """A file outside test roots naming the catalog, or one left in it naming the
    file, blocks the move whatever its launch spelling."""
    new = f"{Path(FIXTURE).parent}/{Path(old).name}"
    files = {new: "print('clock')\n", COMPOSE: _reads(new), survivor: f"{text}\n"}
    roots, _, unknown = _retired_move(tmp_path, monkeypatch, files, old, new)
    assert unknown == ([old] if blocked else [])
    if not blocked:
        assert COMPOSE in roots


def test_retired_catalog_move_ignores_the_selectors_own_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pushed tree's selector names each retired root in RETIRED_SCRIPT_ROOTS,
    which launches nothing, so that row never blocks the move."""
    files = {
        FIXTURE: "print('clock')\n",
        COMPOSE: _reads(FIXTURE),
        "scripts/run_touched_tests.py": Path(gate.__file__).read_text(),
    }
    roots, _, unknown = _retired_move(tmp_path, monkeypatch, files)
    assert unknown == []
    assert COMPOSE in roots


@pytest.mark.parametrize(
    "launcher,expected",
    [
        ("cli/tests/test_legacy.py", "cli/tests/test_legacy.py"),
        ("cli/tests/legacy_helper.py", "cli/tests/test_consumer.py"),
        ("cli/tests/conftest.py", "cli/tests"),
        ("cli/tests/data/launch.toml", "cli/tests/test_consumer.py"),
        ("cli/tests/orphan.py", None),
    ],
)
def test_retired_catalog_move_selects_test_root_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str, expected: str | None
) -> None:
    """A test-root file naming the catalog selects its runnable readers or blocks."""
    consumer = {
        "cli/tests/legacy_helper.py": "def test_consumer(): import legacy_helper\n",
        "cli/tests/data/launch.toml": 'def test_consumer(): open("launch.toml")\n',
    }.get(launcher, "def test_unrelated(): pass\n")
    files = {
        FIXTURE: "print('clock')\n",
        COMPOSE: _reads(FIXTURE),
        launcher: 'cwd = "catalog/mcp/clock"\nargv = ["python", "-m", "server"]\n',
        "cli/tests/test_consumer.py": consumer,
    }
    roots, _, unknown = _retired_move(tmp_path, monkeypatch, files)
    if expected is None:
        assert unknown == [RETIRED]
    else:
        assert not unknown
        assert {expected, COMPOSE} <= set(roots)
