"""Fast checks for the pre-push handoff and its selected work."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate
from scripts import suite_lock

ROOT = Path(__file__).resolve().parents[2]


def test_empty_selection_does_not_start_a_python_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty selection never reaches the bounded pytest runner."""
    from unittest.mock import Mock

    bounded = Mock()
    monkeypatch.setattr(gate, "run_bounded_suite", bounded)
    monkeypatch.setattr(gate, "web_readers", lambda _paths: [])
    gate.execute([])
    bounded.assert_not_called()


def _executable(path: Path, text: str) -> None:
    """Write one small executable boundary for the hook."""
    path.write_text(text)
    path.chmod(0o755)


def test_hook_forwards_refs_and_runs_the_gate_under_clone_lock(tmp_path: Path) -> None:
    """A push's ref input reaches collection and the gate takes the clone lock."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    tooling = tmp_path / "hook-source"
    (tooling / ".githooks").mkdir(parents=True)
    (tooling / "scripts").mkdir()
    hook = tooling / ".githooks/pre-push"
    shutil.copy2(ROOT / ".githooks/pre-push", hook)
    (tooling / "scripts/run_touched_tests.py").touch()
    binary = tmp_path / "bin"
    binary.mkdir()
    shell = (
        'git() { case "$*" in\n'
        f"  'rev-parse --show-toplevel') echo {shlex.quote(str(checkout))};;\n"
        "  'rev-parse --path-format=absolute --git-common-dir') "
        f"echo {shlex.quote(str(checkout / '.git'))};;\n"
        "  'rev-parse --local-env-vars') echo GIT_DIR;;\n"
        "  *) return 3;;\nesac; }\n"
        'dirname() { printf "%s\\n" "${1%/*}"; }\n'
        'mktemp() { file="${1%XXXXXX}$$"; : > "$file"; printf "%s\\n" "$file"; }\n'
        'cat() { while IFS= read -r line; do printf "%s\\n" "$line"; done; }\n'
        "rm() { :; }\n"
        '. "$0"\n'
    )
    interpreter = binary / "python"
    _executable(
        interpreter,
        "#!/bin/sh\n"
        'case "$1:$2" in\n'
        '  */run_touched_tests.py:--collect) IFS= read -r ref < "$4"; '
        'printf "%s\\n" "$ref" > "$REFS_LOG";;\n'
        "  */run_touched_tests.py:--has-paths) exit 0;;\n"
        '  */run_touched_tests.py:--run-gate) printf "unlocked\\n" >> "$EVENTS_LOG"; '
        'printf \'%s\\n\' "$@" > "$GATE_LOG";;\n'
        '  */suite_lock.py:--clone-lock) printf "locked\\n" >> "$EVENTS_LOG"; '
        'printf \'%s\\n\' "$@" > "$GATE_LOG";;\n'
        "  *) exit 4;;\nesac\n",
    )
    ref = f"refs/heads/topic {'a' * 40} refs/heads/topic {'b' * 40}\n"
    result = subprocess.run(
        ["/bin/sh", "-c", shell, str(hook), "origin", "unused"],
        input=ref,
        text=True,
        capture_output=True,
        env=os.environ
        | {
            "PATH": f"{binary}:{os.environ['PATH']}",
            "GE_PRE_PUSH_PYTHON": str(interpreter),
            "GE_PRE_PUSH_FULL": "0",
            "REFS_LOG": str(tmp_path / "refs.log"),
            "GATE_LOG": str(tmp_path / "gate.log"),
            "EVENTS_LOG": str(tmp_path / "events.log"),
        },
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "refs.log").read_text() == ref
    assert (tmp_path / "gate.log").exists(), "the hook did not run its gate"
    assert (tmp_path / "events.log").read_text() == "locked\n"
    arguments = (tmp_path / "gate.log").read_text().splitlines()
    assert arguments[0] == str(tooling / "scripts/suite_lock.py")
    assert arguments[1:3] == ["--clone-lock", str(checkout / ".git/ge-prepush.lock")]
    assert arguments[3].isdigit()
    assert arguments[5:] == [
        "--",
        str(interpreter),
        str(tooling / "scripts/run_touched_tests.py"),
        "--run-gate",
        arguments[4],
    ]


def test_exact_mixed_python_tests_run_as_individual_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test-only push lints and runs all three paths, not their whole suites."""
    from unittest.mock import Mock, call

    paths = [
        "cli/tests/test_commands.py",
        "packages/ge-core/tests/test_models.py",
        "services/api/tests/test_tasks_api.py",
    ]
    monkeypatch.chdir(tmp_path)
    for path in paths:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_case(): pass\n")
    run = Mock()
    bounded = Mock()
    monkeypatch.setattr(gate, "run", run)
    monkeypatch.setattr(gate, "run_bounded_suite", bounded)
    monkeypatch.setattr(gate, "_pytest_plugin_readers", lambda _path: [])

    assert gate.production_gate(paths) == ("", "touched tests")
    gate.execute(paths)

    assert run.call_args_list == [
        call(["uv", "run", "ruff", "check", "--", *paths]),
        call(["uv", "run", "ruff", "format", "--check", "--", *paths]),
    ]
    bounded.assert_called_once_with(paths)


def test_real_selector_and_runner_keep_python_and_web_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The import map selects its Python reader and Vitest receives both web files."""
    from unittest.mock import Mock, call

    from scripts import surface_map

    source = "services/api/src/ge_api/main.py"
    reader = "services/api/tests/test_linked_main.py"
    web_source = "web/src/screen.tsx"
    web_test = "web/src/screen.test.tsx"
    content = {
        source: "def selected(): return 1\n",
        reader: "from ge_api.main import selected\n"
        "def test_it(): assert selected() == 1\n",
        "services/api/tests/test_other.py": "def test_other(): assert True\n",
        web_source: "export const value = 1;\n",
        web_test: "test('screen', () => {});\n",
    }
    monkeypatch.chdir(tmp_path)
    for path, text in content.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    python_files = {
        path: text for path, text in content.items() if path.endswith(".py")
    }
    facts = {
        path: surface_map.extract(text, surface_map.package_of(path))
        for path, text in python_files.items()
    }
    change = surface_map.Change(source, frozenset(), True, whole=True)
    selected = surface_map.select(surface_map.build(facts), [change])[source]
    assert selected == {reader: "import"}
    paths = [source, web_source, web_test]
    monkeypatch.setattr(gate, "terraform_reads", lambda _tree: [])
    monkeypatch.setattr(gate, "_git_output", lambda _command: b"")
    monkeypatch.setattr(gate, "_pytest_plugin_readers", lambda _path: [])
    run = Mock()
    bounded = Mock()
    monkeypatch.setattr(gate, "run", run)
    monkeypatch.setattr(gate, "run_bounded_suite", bounded)

    assert gate.production_gate(paths) == (
        "contracts-okf contracts-temp contracts-openapi contracts-schema "
        "lint-py type-py lint-web",
        "affected static checks",
    )
    gate.execute(
        paths,
        python_roots=list(selected),
        web_sources=gate.related_web_sources(paths),
        lint_python=False,
        lint_web=False,
    )

    bounded.assert_called_once_with([reader])
    assert run.call_args_list == [
        call(["pnpm", "--dir", "web", "install", "--frozen-lockfile"]),
        call(["make", "-f", str(gate.SHARED_MAKEFILE), "services/zero/node_modules"]),
        call(
            [
                "pnpm",
                "--dir",
                "web",
                "exec",
                "vitest",
                "related",
                "--run",
                "src/screen.tsx",
                "src/screen.test.tsx",
            ]
        ),
    ]


def test_old_tree_runs_local_and_shared_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older local Makefile cannot suppress the hook's newer shared contracts."""
    from contextlib import nullcontext
    from unittest.mock import Mock

    monkeypatch.chdir(tmp_path)
    (tmp_path / "Makefile").write_text("contracts:\n\ttrue\n")
    shared = tmp_path / "shared.mk"
    shared.write_text("contracts:\n\tge-okf validate okf/\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(gate, "SHARED_MAKEFILE", shared)
    monkeypatch.setattr(gate, "terraform_reads", lambda _tree: [])
    monkeypatch.setattr(
        gate, "touched_surfaces", lambda *_args, **_kwargs: ([], False, [])
    )
    monkeypatch.setattr(
        gate, "gate_temp_dir", lambda *_args, **_kwargs: nullcontext(scratch)
    )
    run = Mock()
    monkeypatch.setattr(gate, "run", run)

    gate.execute_gate(["okf/note.md"])

    completion = f"{gate.TEMP_GUARD_DONE}={scratch / 'temp-guard-passed'}"
    assert [call.args[0] for call in run.call_args_list] == [
        ["make", "contracts", completion],
        ["make", "-f", str(shared), "contracts", completion],
    ]


def test_clone_gate_holds_both_inheritable_locks_through_exec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queue and clone locks are held and inherited when the gate runner starts."""
    import fcntl
    from types import SimpleNamespace

    class Executed(Exception):
        """Stand in for the non-returning exec boundary."""

    path = "/private/checkout/.git/ge-prepush.lock"
    command = ["python", "run_touched_tests.py", "--run-gate", "manifest"]
    events: list[tuple[object, ...]] = []
    descriptors = {path + ".queue": 21, path: 22}
    monkeypatch.setattr(suite_lock, "_open", lambda name: descriptors[name])
    monkeypatch.setattr(suite_lock, "_legacy_owner_live", lambda _fd: False)
    environment: dict[str, str] = {}

    def execute(program: str, args: list[str]) -> None:
        """Capture the inherited lock descriptors at the exec boundary."""
        events.append(
            (
                "exec",
                program,
                args,
                environment.get(suite_lock.CLONE_LOCK_ENV),
                environment.get(suite_lock.CLONE_FDS_ENV),
            )
        )
        raise Executed

    monkeypatch.setattr(
        suite_lock,
        "fcntl",
        SimpleNamespace(
            LOCK_EX=fcntl.LOCK_EX,
            LOCK_NB=fcntl.LOCK_NB,
            flock=lambda fd, op: events.append(("flock", fd, op)),
        ),
    )
    monkeypatch.setattr(
        suite_lock,
        "os",
        SimpleNamespace(
            environ=environment,
            ftruncate=lambda fd, size: events.append(("truncate", fd, size)),
            set_inheritable=lambda fd, value: events.append(("inherit", fd, value)),
            close=lambda fd: events.append(("close", fd)),
            execvp=execute,
        ),
    )
    with pytest.raises(Executed):
        suite_lock.clone_gate(path, command)

    assert events == [
        ("flock", 21, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ("flock", 22, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ("truncate", 22, 0),
        ("inherit", 21, True),
        ("inherit", 22, True),
        ("exec", "python", command, path, "21,22"),
        ("close", 21),
        ("close", 22),
    ]


def test_bounded_suite_receives_the_live_clone_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The uv runner inherits the same clone lease the gate already holds."""
    from unittest.mock import Mock

    lock = "/private/checkout/.git/ge-prepush.lock"
    monkeypatch.setattr(
        gate, "clone_handoff", lambda: (["--clone-lock", lock], (21, 22))
    )
    monkeypatch.setattr(gate, "_clone_yielded", False)
    run = Mock()
    monkeypatch.setattr(gate, "run", run)

    gate.run_bounded_suite(["services/api/tests/test_linked_main.py"])

    run.assert_called_once_with(
        [
            "uv",
            "run",
            "python",
            str(gate.TOOLING / "lanes/bounded_suite.py"),
            "gate",
            "--suite-lock",
            "--clone-lock",
            lock,
            "services/api/tests/test_linked_main.py",
        ],
        pass_fds=(21, 22),
    )
    assert gate._clone_yielded is True
