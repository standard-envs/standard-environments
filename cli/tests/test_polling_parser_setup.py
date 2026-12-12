"""The polling parser is installed once before the gate's lanes, never by a lane."""

from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from parser_install import parser_setup  # noqa: F401

from scripts import polling_parser_install
from scripts import run_touched_tests as gate
from scripts.polling_guard import javascript
from scripts.polling_parser_install import ensure_parser_installed
from scripts.repo_scans import scanned_files

# The gate's import graph lists this file as a reader, and the guard below asks every
# reader to request the fixture; most tests here install into a copy of the package.
pytestmark = pytest.mark.usefixtures("parser_setup")

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("cli/tests/*.py",)
PACKAGE = ROOT / "scripts/polling_guard/parser"
NODE_VERSION = (ROOT / ".nvmrc").read_text().strip()
PROBE = json.dumps(
    {
        "version": 1,
        "nodeVersion": NODE_VERSION,
        "configNames": [],
        "documents": [{"path": "a.ts", "source": "run();", "mode": "ts"}],
    }
).encode()
SETUP = "scripts/polling_guard/parser/setup.sh"
READER = "cli/tests/test_reads_parser.py"
OTHER = "cli/tests/test_other.py"
# Installs one package, then records through the real installer, as setup.sh does.
FAKE_SETUP = f"""#!/bin/sh
here=$(dirname "$0")
echo run >> "$here/installs.log"
mkdir -p "$here/node_modules/dep"
echo '{{"name": "dep", "version": "1.0.0"}}' > "$here/node_modules/dep/package.json"
exec "{sys.executable}" "{ROOT}/scripts/polling_parser_install.py" "$here"
"""


def _tracked_tree(root: Path) -> None:
    """A git tree whose one test reaches a parser package that setup.sh installs."""
    files = {
        "scripts/__init__.py": "",
        "scripts/polling_guard/__init__.py": "",
        "scripts/polling_guard/javascript.py": "def analyze_batch(): ...\n",
        "scripts/polling_guard/config.py": (
            "from scripts.polling_guard.javascript import analyze_batch\n"
        ),
        "scripts/polling_guard/parser/package.json": json.dumps(
            {"dependencies": {"dep": "1.0.0"}}
        ),
        "scripts/polling_guard/parser/bun.lock": '{"lockfileVersion": 2}\n',
        SETUP: FAKE_SETUP,
        READER: "from scripts.polling_guard import config\n\n\ndef test_it(): ...\n",
        OTHER: "def test_it(): ...\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)


def _installs(root: Path) -> int:
    """How many times the tree's setup.sh has run."""
    log = root / "scripts/polling_guard/parser/installs.log"
    return len(log.read_text().splitlines()) if log.is_file() else 0


@pytest.mark.parametrize(
    ("paths", "roots", "installs"),
    [
        ([READER], [], 1),
        ([OTHER], ["cli/tests"], 1),
        ([OTHER], [], 0),
    ],
)
def test_gate_installs_the_parser_once_before_the_lanes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
    roots: list[str],
    installs: int,
) -> None:
    """A selected file that reaches the parser makes one install, ahead of the lanes."""
    monkeypatch.chdir(tmp_path)
    _tracked_tree(tmp_path)
    before_lanes: list[int] = []

    def record(command: list[str], **_: object) -> None:
        """Note how many installs had run when a lane command was started."""
        if "gate" in command:
            before_lanes.append(_installs(tmp_path))

    monkeypatch.setattr(gate, "run", record)
    gate.execute(paths, python_roots=roots, lint_python=False)
    assert before_lanes == [installs]
    assert _installs(tmp_path) == installs


def _package_copy(tmp_path: Path) -> Path:
    """The real parser package without its node_modules, beside the pinned Node and
    Bun files and the installer its setup records through."""
    package = tmp_path / "tree/scripts/polling_guard/parser"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("node_modules"))
    for name in (".nvmrc", ".bun-version", "scripts/polling_parser_install.py"):
        shutil.copy(ROOT / name, tmp_path / "tree" / name)
    return package


def _declared(package: Path) -> dict[str, str]:
    """The dependencies the package pins, which the worker imports."""
    return json.loads((package / "package.json").read_text())["dependencies"]


def _lane_receipt(package: Path, versions: dict[str, str]) -> dict[str, object]:
    """The receipt lane-ready's lane-bun-receipt.py writes for *package* (schema 1)."""

    def sha(name: str) -> str | None:
        """The SHA-256 of one input's bytes, None when it is absent."""
        path = package / name
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None

    return {
        "schema": 1,
        "manifest": sha("package.json"),
        "lock": sha("bun.lock"),
        "config": sha("bunfig.toml"),
        "packages": {
            name: {"name": name, "version": v} for name, v in versions.items()
        },
    }


def _install_dependencies(package: Path, versions: dict[str, str]) -> None:
    """Leave the given versions and the receipt lane-ready records after a setup."""
    for name, version in versions.items():
        (package / "node_modules" / name).mkdir(parents=True)
        manifest = package / "node_modules" / name / "package.json"
        manifest.write_text(json.dumps({"name": name, "version": version}))
    receipt = package / polling_parser_install.RECEIPT
    receipt.parent.mkdir(exist_ok=True)
    receipt.write_text(json.dumps(_lane_receipt(package, versions)))


def test_an_installed_package_starts_no_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With every declared dependency at its pinned version, no install is started."""
    package = _package_copy(tmp_path)
    _install_dependencies(package, _declared(package))

    def refuse(*args: object, **kwargs: object) -> None:
        """Fail if anything starts a process."""
        raise AssertionError("an installed package was installed again")

    monkeypatch.setattr(polling_parser_install.subprocess, "run", refuse)
    assert ensure_parser_installed(package) is False


def test_one_missing_dependency_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-built package is set up again, by its own setup script."""
    package = _package_copy(tmp_path)
    declared = _declared(package)
    _install_dependencies(package, dict(list(declared.items())[:-1]))
    started: list[list[str]] = []
    monkeypatch.setattr(
        polling_parser_install.subprocess,
        "run",
        lambda command, **_: started.append(command),
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


def test_a_stale_version_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package left from an older pin is set up again, as the old fixtures did."""
    package = _package_copy(tmp_path)
    declared = _declared(package)
    first = next(iter(declared))
    _install_dependencies(package, {**declared, first: "0.0.1"})
    started: list[list[str]] = []
    monkeypatch.setattr(
        polling_parser_install.subprocess,
        "run",
        lambda command, **_: started.append(command),
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


def test_a_lockfile_only_change_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lockfile that moved while the direct pins did not is set up again."""
    package = _package_copy(tmp_path)
    _install_dependencies(package, _declared(package))
    lock = package / "bun.lock"
    lock.write_text(lock.read_text() + "\n")
    started: list[list[str]] = []
    monkeypatch.setattr(
        polling_parser_install.subprocess,
        "run",
        lambda command, **_: started.append(command),
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


@pytest.mark.parametrize("damage", ['{"vers', "{}", "[]"])
def test_a_damaged_manifest_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """A manifest that is cut short or names no version counts as not installed."""
    package = _package_copy(tmp_path)
    declared = _declared(package)
    _install_dependencies(package, declared)
    (package / "node_modules" / next(iter(declared)) / "package.json").write_text(
        damage
    )
    started: list[list[str]] = []
    monkeypatch.setattr(
        polling_parser_install.subprocess,
        "run",
        lambda command, **_: started.append(command),
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


def test_a_bunfig_change_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed Bun config (its age gate or layout) is set up again."""
    package = _package_copy(tmp_path)
    _install_dependencies(package, _declared(package))
    config = package / "bunfig.toml"
    config.write_text(config.read_text() + "\n")
    started: list[list[str]] = []
    monkeypatch.setattr(
        polling_parser_install.subprocess,
        "run",
        lambda command, **_: started.append(command),
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


@pytest.mark.parametrize("receipt", [None, '{"schema', "[]", "true"])
def test_a_missing_or_malformed_receipt_starts_one_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: str | None
) -> None:
    """Whole packages with no receipt, or one lane-ready would refuse (a schema that
    is not an integer included), are set up again."""
    package = _package_copy(tmp_path)
    _install_dependencies(package, _declared(package))
    saved = package / polling_parser_install.RECEIPT
    if receipt is None:
        saved.unlink()
    elif receipt == "true":
        saved.write_text(saved.read_text().replace('"schema": 1', '"schema": true'))
    else:
        saved.write_text(receipt)
    started: list[list[str]] = []
    monkeypatch.setattr(
        polling_parser_install.subprocess,
        "run",
        lambda command, **_: started.append(command),
    )
    assert ensure_parser_installed(package) is True
    assert started == [["sh", str(package / "setup.sh")]]


def test_setup_records_the_receipt_lane_ready_reads(tmp_path: Path) -> None:
    """The recorded receipt is the one lane-ready writes, and no temporary is left."""
    package = _package_copy(tmp_path)
    declared = _declared(package)
    _install_dependencies(package, declared)
    (package / polling_parser_install.RECEIPT).unlink()
    polling_parser_install.record(package)
    saved = json.loads((package / polling_parser_install.RECEIPT).read_text())
    assert saved == _lane_receipt(package, declared)
    assert not list((package / "node_modules").glob("*.tmp"))


def test_setup_refuses_to_record_a_direct_package_off_its_pin(tmp_path: Path) -> None:
    """A direct package the install left at another version gets no receipt."""
    package = _package_copy(tmp_path)
    declared = _declared(package)
    first = next(iter(declared))
    _install_dependencies(package, {**declared, first: "0.0.1"})
    (package / polling_parser_install.RECEIPT).unlink()
    with pytest.raises(ValueError, match=first):
        polling_parser_install.record(package)
    assert not (package / polling_parser_install.RECEIPT).exists()


def test_the_parser_keeps_its_package_policy_on_bun() -> None:
    """The parser installs isolated, scripts off, under the 14-day age gate with only
    its approved exception, and takes Bun's release from .bun-version alone."""
    manifest = json.loads((PACKAGE / "package.json").read_text())
    assert "packageManager" not in manifest
    assert manifest["trustedDependencies"] == []
    assert tomllib.loads((PACKAGE / "bunfig.toml").read_text()) == {
        "install": {
            "linker": "isolated",
            "minimumReleaseAge": 14 * 24 * 60 * 60,
            "minimumReleaseAgeExcludes": ["cross-spawn@7.1.2"],
        }
    }
    # A lock from `bun pm migrate` alone lacks this line, and a plain install adds it.
    assert '"trustedDependencies": [],' in (PACKAGE / "bun.lock").read_text()
    assert not list(PACKAGE.glob("pnpm-*.yaml"))


def test_the_gate_waits_for_an_install_in_progress_and_does_not_repeat_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate starting mid-install waits for the lock, then finds a whole package."""
    monkeypatch.chdir(tmp_path)
    _tracked_tree(tmp_path)
    package = tmp_path / "scripts/polling_guard/parser"
    failures: list[BaseException] = []

    def gate_step() -> None:
        """The gate's install step, run beside the standalone install."""
        try:
            gate.install_polling_parser([READER])
        except BaseException as error:
            failures.append(error)

    starter = threading.Thread(target=gate_step)
    with (package / "setup.sh").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        starter.start()
        starter.join(timeout=0.5)
        assert starter.is_alive()
        _install_dependencies(package, _declared(package))
    starter.join(timeout=30)
    assert not starter.is_alive()
    assert failures == []
    assert _installs(tmp_path) == 0


def test_two_starters_on_a_bare_tree_install_once_and_neither_reads_half_a_package(
    tmp_path: Path,
) -> None:
    """The second starter waits for the first install, then parses a whole package."""
    # Review (pre-push), shown invalid: every reader test needs pnpm and its store too
    # and fails the same way, so a skip here would hide a missing toolchain.
    package = _package_copy(tmp_path)
    node = javascript._pinned_node(NODE_VERSION)
    if node is None:
        pytest.skip(f"Node {NODE_VERSION} is not installed")
    barrier = threading.Barrier(2)

    def start() -> tuple[bool, int]:
        """What one pytest process does: provision, then parse."""
        barrier.wait()
        installed = ensure_parser_installed(package)
        parsed = subprocess.run(
            [node, str(package / "src/worker.mjs")], input=PROBE, capture_output=True
        )
        return installed, parsed.returncode

    with ThreadPoolExecutor(2) as pool:
        starters = [pool.submit(start), pool.submit(start)]
        results = [starter.result() for starter in starters]
    assert sorted(installed for installed, _ in results) == [False, True]
    assert [code for _, code in results] == [0, 0]


def _requests_parser_setup(source: str) -> bool:
    """Whether a module imports the shared fixture and asks for it by mark or arg."""
    tree = ast.parse(source)

    def imports(name: str) -> bool:
        """Whether the module imports a name from parser_install."""
        return any(
            isinstance(node, ast.ImportFrom)
            and node.module == "parser_install"
            and any(alias.name == name for alias in node.names)
            for node in ast.walk(tree)
        )

    def marks(node: ast.AST) -> bool:
        """Whether an expression is a usefixtures mark naming the shared fixture."""
        text = ast.unparse(node)
        return "usefixtures" in text and "parser_setup" in text

    module_marked = any(
        isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
        and marks(node.value)
        for node in tree.body
    )
    test_marked = any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and (
            any(marks(d) for d in node.decorator_list)
            or any(a.arg == "parser_setup" for a in node.args.args)
        )
        for node in ast.walk(tree)
    )
    # Which tests start Node is not visible statically, so per-test marks count only
    # beside parser_launch_guard, which fails a test that starts Node without one.
    guarded = test_marked and imports("parser_launch_guard")
    return imports("parser_setup") and (module_marked or guarded)


IMPORT = "from parser_install import parser_setup\n"
GUARDED = "from parser_install import parser_launch_guard, parser_setup\n"
MARK = 'pytestmark = pytest.mark.usefixtures("parser_setup")\n'
MARKED_TEST = '@pytest.mark.usefixtures("parser_setup")\ndef test_x():\n    pass\n'
ARGUMENT_TEST = "def test_x(parser_setup):\n    pass\n"
OTHER_MARKED_TEST = '@pytest.mark.usefixtures("other")\ndef test_x():\n    pass\n'


@pytest.mark.parametrize(
    ("source", "requested"),
    [
        (IMPORT + MARK, True),
        (IMPORT, False),
        (MARK, False),
        (IMPORT + 'pytestmark = pytest.mark.usefixtures("other")\n', False),
        (IMPORT + MARKED_TEST, False),
        (IMPORT + ARGUMENT_TEST, False),
        (GUARDED + MARKED_TEST, True),
        (GUARDED + ARGUMENT_TEST, True),
        (GUARDED + OTHER_MARKED_TEST, False),
    ],
)
def test_a_module_requests_the_fixture_only_when_it_imports_and_asks_for_it(
    source: str, requested: bool
) -> None:
    """A module mark asks for the fixture; a test mark counts only beside the guard."""
    assert _requests_parser_setup(source) is requested


GUARD_PROBE = """
import os
import subprocess

import pytest
from parser_install import parser_launch_guard, parser_setup  # noqa: F401
from scripts.polling_guard import javascript

DOCUMENTS = [javascript.SourceDocument("a.js", "let a = 1;\\n", "js")]
WORKER = str(javascript._WORKER)
QUIET = {"stdin": subprocess.DEVNULL, "capture_output": True}


@pytest.mark.usefixtures("parser_setup")
def test_marked():
    '''Parse with the fixture requested.'''
    javascript.analyze_batch(DOCUMENTS)


def test_unmarked():
    '''Parse without the fixture.'''
    javascript.analyze_batch(DOCUMENTS)


def test_unmarked_tuple():
    '''Launch the worker through a tuple argv.'''
    subprocess.run(("node", WORKER), **QUIET)


def test_unmarked_popen():
    '''Launch the worker through a bare Popen.'''
    subprocess.Popen(["node", WORKER], stdin=subprocess.DEVNULL).wait()


def test_unmarked_bytes():
    '''Launch the worker through a bytes argv.'''
    subprocess.run((b"node", os.fsencode(WORKER)), **QUIET)


def test_unmarked_shell():
    '''Launch the worker through a shell command string.'''
    subprocess.run(f"node {WORKER}", shell=True, **QUIET)
"""


def test_a_test_that_starts_node_without_the_fixture_fails(tmp_path: Path) -> None:
    """The launch guard fails each unmarked launch and leaves the marked test alone."""
    probe = tmp_path / "test_probe.py"
    probe.write_text(GUARD_PROBE)
    env = {**os.environ, "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'cli/tests'}"}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(probe), "-q", "-p", "no:cacheprovider"],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert "5 failed, 1 passed" in run.stdout, run.stdout
    unmarked = ("", "_tuple", "_popen", "_bytes", "_shell")
    for name in (f"test_unmarked{kind}" for kind in unmarked):
        assert f"{name} starts the parser without parser_setup" in run.stdout


@pytest.mark.parametrize(
    ("name", "sets_up"),
    [
        ("test_added_loop_is_refused", False),
        ("test_template_literal_shell_and_timers_are_composed", True),
        ("test_nested_templates_keep_the_walk_in_step", True),
        ("test_launcher_runs_one_pinned_node_whatever_path_carries", True),
    ],
)
def test_only_the_policy_tests_that_parse_javascript_set_the_parser_up(
    name: str, sets_up: bool
) -> None:
    """A policy test that never starts Node does not ask for the parser."""
    # --setup-plan lists what pytest would set up, so a mark applied any other way
    # counts too; a text match on the source would miss it.
    plan = subprocess.run(
        [sys.executable, "-m", "pytest", "--setup-plan", "-q", "-p", "no:cacheprovider"]
        + [f"cli/tests/test_polling_policy.py::{name}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ("parser_setup" in plan.stdout) is sets_up


def test_every_test_that_reads_the_parser_uses_the_one_shared_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate's own reader list, so a new reader gets the fixture or fails here."""
    monkeypatch.chdir(ROOT)
    readers = gate.import_readers(gate.PARSER_MODULE)
    assert readers
    for path in readers:
        assert _requests_parser_setup((ROOT / path).read_text()), (
            f"{path} does not request the shared fixture"
        )
    for path in scanned_files(ROOT, SCANS, untracked=True):
        source = path.read_text()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            fixture = any(
                re.search(r"\bfixture\b", ast.unparse(d)) for d in node.decorator_list
            )
            body = ast.get_source_segment(source, node) or ""
            if path.name != "parser_install.py" and fixture and "setup.sh" in body:
                pytest.fail(f"{path.name}::{node.name} installs on its own")
