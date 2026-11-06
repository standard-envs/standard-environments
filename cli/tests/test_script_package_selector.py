"""Select nested script-package readers without generic name matches."""

import subprocess

import pytest

from scripts import coverage_map
from scripts import run_touched_tests as gate


@pytest.mark.parametrize("name", ["python", "common", "__init__"])
def test_nested_script_names_do_not_select_unrelated_generic_text(monkeypatch, name):
    """A nested basename alone is not a file reference."""
    path = f"scripts/example_package/{name}.py"
    monkeypatch.setattr(
        gate,
        "_suite_texts",
        lambda _root: (
            (
                "cli/tests/test_unrelated.py",
                f'def test_note():\n    label = "{name}"\n',
            ),
            ("cli/tests/test_exact.py", f'def test_path():\n    path = "{path}"\n'),
        ),
    )
    assert gate._suites_naming(path) == ["cli/tests/test_exact.py"]


def test_scripts_initializer_does_not_match_generic_constructor_text(monkeypatch):
    """The scripts package initializer is not a bare executable script name."""
    monkeypatch.setattr(
        gate,
        "_suite_texts",
        lambda _root: (
            (
                "cli/tests/test_unrelated.py",
                "class Item:\n    def __init__(self): pass\n",
            ),
            ("cli/tests/test_exact.py", 'path = "scripts/__init__.py"\n'),
        ),
    )
    assert gate._suites_naming("scripts/__init__.py") == ["cli/tests/test_exact.py"]
    assert gate._dotted_names("scripts/__init__.py") == ["scripts"]


def test_direct_script_keeps_its_bare_name_reader(monkeypatch):
    """Existing direct script references still select their named tests."""
    monkeypatch.setattr(
        gate,
        "_suite_texts",
        lambda _root: (
            ("cli/tests/test_tool.py", 'def test_tool():\n    command = "tool"\n'),
        ),
    )
    assert gate._suites_naming("scripts/tool.py") == ["cli/tests/test_tool.py"]
    assert gate._dotted_names("scripts/tool.py") == ["tool", "scripts.tool"]
    assert gate._dotted_names("services/api/scripts/rebuild.py") == [
        "rebuild",
        "scripts.rebuild",
    ]


def test_only_bare_pytest_plugin_strings_are_comma_separated():
    """Match pytest's distinction between a string and sequence elements."""
    assert gate._pytest_plugins('pytest_plugins = "first, second"') == {
        "first",
        " second",
    }
    assert gate._pytest_plugins('pytest_plugins = ["first,second"]') == {"first,second"}
    assert gate._pytest_plugins('pytest_plugins = ("first,second",)') == {
        "first,second"
    }
    assert gate._pytest_plugins('args = ["-p", "first,second"]') == {"first,second"}
    assert gate._pytest_plugins('args = ["-pfirst,second"]') == {"first,second"}


@pytest.mark.parametrize("name", ["first", "second"])
@pytest.mark.parametrize("deleted", [False, True])
def test_comma_separated_plugin_string_selects_each_reader(
    tmp_path, monkeypatch, name, deleted
):
    """A bare string declares each plugin, including when one was deleted."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = {
        "scripts/lanes/first.py": "VALUE = 1\n",
        "scripts/lanes/second.py": "VALUE = 1\n",
        "services/api/tests/flows/conftest.py": (
            'pytest_plugins = "scripts.lanes.first,scripts.lanes.second"\n'
        ),
        "services/api/tests/flows/test_flow.py": "def test_flow(): pass\n",
    }
    for path, source in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    path = f"scripts/lanes/{name}.py"
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", path], check=True)
    roots, _, unknown = gate.touched_surfaces([path])
    assert "services/api/tests/flows" in roots
    assert not unknown


@pytest.mark.parametrize(
    "path,expected",
    [
        ("scripts/example_package/python.py", ["scripts.example_package.python"]),
        ("scripts/example_package/common.py", ["scripts.example_package.common"]),
        ("scripts/example_package/__init__.py", ["scripts.example_package"]),
        ("packages/x/src/pkg/scripts/run.py", ["pkg.scripts.run"]),
    ],
)
def test_nested_scripts_have_canonical_import_names(path, expected):
    """Nested modules and package initializers resolve by their full names."""
    assert gate._dotted_names(path) == expected


def test_nested_package_keeps_direct_relative_and_new_test_readers(
    tmp_path, monkeypatch
):
    """AST imports and a new cross-suite reader remain selected without text matches."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = {
        "scripts/example_package/__init__.py": "",
        "scripts/example_package/python.py": "VALUE = 1\n",
        "scripts/example_package/consumer.py": "from .python import VALUE\n",
        "cli/tests/test_direct.py": "from scripts.example_package import python\n",
        "services/worker/tests/test_relative.py": (
            "from scripts.example_package.consumer import VALUE\n"
        ),
        "cli/tests/test_unrelated.py": "# python common __init__\n",
    }
    for path, content in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    monkeypatch.chdir(tmp_path)
    recorded = coverage_map.CoverageMap(
        commit=commit,
        recorded="2026-11-06T00:00:00+00:00",
        files={
            "scripts/example_package/consumer.py": (
                "services/worker/tests/test_relative.py",
            )
        },
    )
    readers = gate._readers_by_import("scripts/example_package/python.py", recorded)
    assert set(readers) == {
        "cli/tests/test_direct.py",
        "services/worker/tests/test_relative.py",
    }
    package_readers = gate._readers_by_import(
        "scripts/example_package/__init__.py", recorded
    )
    assert {
        "cli/tests/test_direct.py",
        "services/worker/tests/test_relative.py",
    } <= set(package_readers)
    assert "cli/tests/test_unrelated.py" not in package_readers

    new = tmp_path / "services/worker/tests/test_new.py"
    new.write_text("from scripts.example_package.python import VALUE\n")
    subprocess.run(["git", "add", str(new)], cwd=tmp_path, check=True)
    gate._suite_texts.cache_clear()
    gate._tracked_python_files.cache_clear()
    gate._module_files.cache_clear()
    gate._package_map.cache_clear()
    gate._test_module_imports.cache_clear()
    gate._module_importers.cache_clear()
    gate._import_names.cache_clear()
    gate._importers.cache_clear()
    readers = gate._readers_by_import("scripts/example_package/python.py", recorded)
    assert "services/worker/tests/test_new.py" in readers
    monkeypatch.setattr(gate, "coverage_map", lambda: recorded)
    mapped = gate.mapped_readers(
        "scripts/example_package/python.py",
        reader_lookup=lambda _: ["cli/tests/test_direct.py"],
    )
    assert mapped == ["cli/tests/test_direct.py", "services/worker/tests/test_new.py"]


def test_nested_pytest_plugin_selects_direct_and_runner_readers(tmp_path, monkeypatch):
    """Literal pytest plugin arguments link nested plugin modules to their readers."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = {
        "scripts/lanes/rss_budget.py": "VALUE = 1\n",
        "scripts/lanes/coverage_calls.py": "VALUE = 1\n",
        "scripts/lanes/dotted_plugin.py": "VALUE = 1\n",
        "scripts/lanes/attached_plugin.py": "VALUE = 1\n",
        "scripts/lanes/runner.py": 'args = ["-p", "rss_budget"]\n',
        "packages/x/src/pkg/scripts/run.py": "VALUE = 1\n",
        "cli/tests/test_runner.py": "from scripts.lanes.runner import args\n",
        "cli/tests/test_plugin.py": 'args = ["-p", "coverage_calls"]\n',
        "cli/tests/test_package.py": "from pkg.scripts.run import VALUE\n",
        "services/worker/tests/test_dotted.py": (
            'args = ["-p", "scripts.lanes.dotted_plugin"]\n'
        ),
        "services/api/tests/test_attached.py": 'args = ["-pattached_plugin"]\n',
        "cli/tests/test_unrelated.py": 'value = "rss_budget"\n',
    }
    for name, content in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    assert gate.import_readers("scripts/lanes/rss_budget.py") == [
        "cli/tests/test_runner.py"
    ]
    assert gate.import_readers("scripts/lanes/coverage_calls.py") == [
        "cli/tests/test_plugin.py"
    ]
    assert gate.import_readers("packages/x/src/pkg/scripts/run.py") == [
        "cli/tests/test_package.py"
    ]
    assert gate.import_readers("scripts/lanes/dotted_plugin.py") == [
        "services/worker/tests/test_dotted.py"
    ]
    assert gate.import_readers("scripts/lanes/attached_plugin.py") == [
        "services/api/tests/test_attached.py"
    ]
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    assert (
        "cli/tests/test_runner.py"
        in gate.touched_surfaces(["scripts/lanes/rss_budget.py"])[0]
    )
    subprocess.run(
        ["git", "rm", "-q", "-f", "scripts/lanes/attached_plugin.py"], check=True
    )
    gate._tracked_python_files.cache_clear()
    gate._module_files.cache_clear()
    gate._package_map.cache_clear()
    gate._import_names.cache_clear()
    gate._importers.cache_clear()
    gate._pytest_plugin_importers.cache_clear()
    gate._launcher_reads.cache_clear()
    assert (
        "services/api/tests/test_attached.py"
        in gate.touched_surfaces(["scripts/lanes/attached_plugin.py"])[0]
    )
    assert (
        "cli/tests/test_plugin.py"
        in gate.touched_surfaces(["scripts/lanes/coverage_calls.py"])[0]
    )
    subprocess.run(
        ["git", "rm", "-q", "-f", "scripts/lanes/rss_budget.py"],
        cwd=tmp_path,
        check=True,
    )
    gate._tracked_python_files.cache_clear()
    gate._module_files.cache_clear()
    gate._package_map.cache_clear()
    gate._import_names.cache_clear()
    gate._importers.cache_clear()
    gate._pytest_plugin_importers.cache_clear()
    gate._launcher_reads.cache_clear()
    assert (
        "cli/tests/test_runner.py"
        in gate.touched_surfaces(["scripts/lanes/rss_budget.py"])[0]
    )


@pytest.mark.parametrize("map_mode", ["none", "has_target", "missing_target"])
@pytest.mark.parametrize("initializer", [False, True])
@pytest.mark.parametrize("deleted", [False, True])
def test_package_pytest_plugin_selects_cross_suite_readers_when_deleted(
    tmp_path, monkeypatch, map_mode, initializer, deleted
):
    """Package plugins reach declaring suites with or without a coverage map."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    plugin = "packages/example/src/example/pytest_plugin.py"
    target = "packages/example/src/example/__init__.py" if initializer else plugin
    files = {
        plugin: "VALUE = 1\n",
        "packages/example/src/example/__init__.py": "",
        "packages/example/tests/test_owner.py": "def test_owner(): pass\n",
        "services/api/tests/flows/conftest.py": (
            'pytest_plugins = ["example.pytest_plugin"]\n'
        ),
        "services/api/tests/flows/test_flow.py": "def test_flow(): pass\n",
        "services/worker/tests/test_plugin.py": (
            'arguments = ["-p", "example.pytest_plugin"]\n'
        ),
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    monkeypatch.chdir(tmp_path)
    recorded = coverage_map.CoverageMap(
        commit,
        "2026-11-06T00:00:00+00:00",
        {target: ("packages/example/tests/test_owner.py",)}
        if map_mode == "has_target"
        else {},
    )
    monkeypatch.setattr(
        gate, "coverage_map", lambda: None if map_mode == "none" else recorded
    )
    if deleted:
        subprocess.run(["git", "rm", "-q", target], check=True)
    roots, _, unknown = gate.touched_surfaces([target])
    assert "services/api/tests/flows" in roots
    assert "services/worker/tests/test_plugin.py" in roots
    assert not unknown


@pytest.mark.parametrize("tracked", [False, True])
def test_root_conftest_plugin_selects_all_test_roots(tmp_path, monkeypatch, tracked):
    """Only an indexed root conftest supplies plugin readers across test roots."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = {
        "scripts/lanes/example_plugin.py": "VALUE = 1\n",
        "cli/tests/test_cli.py": "def test_cli(): pass\n",
        "services/worker/tests/test_worker.py": "def test_worker(): pass\n",
    }
    for name, content in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    conftest = tmp_path / "conftest.py"
    conftest.write_text('pytest_plugins = ["scripts.lanes.example_plugin"]\n')
    if tracked:
        subprocess.run(["git", "add", "conftest.py"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    plugin = "scripts/lanes/example_plugin.py"
    for deleted in (False, True):
        if deleted:
            subprocess.run(["git", "rm", "-q", "-f", plugin], check=True)
            gate._tracked_python_files.cache_clear()
            gate._module_files.cache_clear()
            gate._package_map.cache_clear()
            gate._import_names.cache_clear()
            gate._importers.cache_clear()
            gate._pytest_plugin_importers.cache_clear()
            gate._launcher_reads.cache_clear()
        roots, _, unknown = gate.touched_surfaces([plugin])
        expected = {"cli/tests/test_temp_folder_guard.py", "cli/tests"}
        if tracked:
            expected.add("services/worker/tests")
        assert set(roots) == expected
        assert not unknown


def _index_fixture(root, files):
    """Write and index a disposable selector fixture."""
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)


@pytest.mark.parametrize("deleted", [False, True])
def test_no_map_selects_nested_script_import_reader(tmp_path, monkeypatch, deleted):
    """Canonical script imports select their readers without a coverage map."""
    path = "scripts/example_package/task.py"
    reader = "services/worker/tests/test_import.py"
    _index_fixture(
        tmp_path,
        {
            path: "VALUE = 1\n",
            reader: "from scripts.example_package.task import VALUE\n",
            "services/worker/tests/test_noise.py": 'note = "task"\n',
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", path], check=True)
    roots, _, _ = gate.touched_surfaces([path])
    assert reader in roots
    assert "services/worker/tests/test_noise.py" not in roots


@pytest.mark.parametrize("argument", ["task.py", "scripts/example_package/task.py"])
@pytest.mark.parametrize("deleted", [False, True])
def test_literal_child_script_reference_selects_its_launcher(
    tmp_path, monkeypatch, argument, deleted
):
    """A literal Python child argument selects candidate nested script readers."""
    path = "scripts/example_package/task.py"
    reader = "services/worker/tests/test_launch.py"
    _index_fixture(
        tmp_path,
        {
            path: "VALUE = 1\n",
            "scripts/other/task.py": "VALUE = 2\n",
            reader: (
                "import subprocess, sys\nfrom pathlib import Path\n"
                "ROOT = Path('.')\nPACKAGE = get_package()\n"
                f'subprocess.run([sys.executable, "{argument}"], '
                'cwd=ROOT / "scripts" / PACKAGE)\n'
            ),
            "services/worker/tests/test_noise.py": (
                'import sys\nprint(sys.executable)\nnote = "task.py"\n'
            ),
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", path], check=True)
    roots, _, _ = gate.touched_surfaces([path])
    assert reader in roots
    assert "services/worker/tests/test_noise.py" not in roots
    other, _, _ = gate.touched_surfaces(["scripts/other/task.py"])
    assert (reader in other) is (argument == "task.py")


@pytest.mark.parametrize(
    "arguments,expected",
    [
        ('"-I", "task.py"', True),
        ('"-I", "-B", "task.py"', True),
        ('"-I", "-W", "ignore", "task.py"', True),
        ('"-I", "-X", "dev", "task.py"', True),
        ('"-c", "pass", "task.py"', False),
        ('"-m", "module", "task.py"', False),
        ('dynamic_option, "task.py"', False),
        ('"-unknown", "task.py"', False),
    ],
)
@pytest.mark.parametrize("deleted", [False, True])
def test_literal_child_script_after_interpreter_options(
    tmp_path, monkeypatch, arguments, expected, deleted
):
    """Only supported literal interpreter options precede the script operand."""
    path = "scripts/example_package/task.py"
    reader = "services/worker/tests/test_launch.py"
    _index_fixture(
        tmp_path,
        {
            path: "VALUE = 1\n",
            reader: (
                "import subprocess, sys\nfrom pathlib import Path\n"
                "ROOT = Path('.')\nPACKAGE = get_package()\n"
                f"subprocess.run([sys.executable, {arguments}], "
                'cwd=ROOT / "scripts" / PACKAGE)\n'
            ),
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", path], check=True)
    roots, _, _ = gate.touched_surfaces([path])
    assert (reader in roots) is expected


@pytest.mark.parametrize(
    "sequence", ['["scripts.lanes.extra"]', '("scripts.lanes.extra",)']
)
def test_literal_augmented_pytest_plugin_declaration_selects_reader(
    tmp_path, monkeypatch, sequence
):
    """Literal list and tuple extensions provide plugin reader edges."""
    path = "scripts/lanes/extra.py"
    suite = "services/worker/tests"
    initial = "[]" if sequence.startswith("[") else "()"
    _index_fixture(
        tmp_path,
        {
            path: "VALUE = 1\n",
            f"{suite}/conftest.py": (
                f"pytest_plugins = {initial}\npytest_plugins += {sequence}\n"
            ),
            f"{suite}/test_flow.py": "def test_flow(): pass\n",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    roots, _, _ = gate.touched_surfaces([path])
    assert suite in roots
    assert not gate._pytest_plugins("pytest_plugins += dynamic\n")


@pytest.mark.parametrize("deleted", [False, True])
def test_changed_runnable_pytest_plugin_selects_declaring_tests(
    tmp_path, monkeypatch, deleted
):
    """A runnable fixture plugin selects literal consumers in the same test root."""
    plugin = "services/worker/tests/test_fixture_plugin.py"
    consumer = "services/worker/tests/test_consumer.py"
    _index_fixture(
        tmp_path,
        {
            plugin: "def test_plugin(): pass\n",
            consumer: 'pytest_plugins = ["test_fixture_plugin"]\n',
            "services/api/tests/test_unrelated.py": (
                'pytest_plugins = ["test_fixture_plugin"]\n'
            ),
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    calls = []
    monkeypatch.setattr(gate, "run", lambda command: calls.append(command))
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", plugin], check=True)
    gate.execute([plugin], lint_python=False)
    assert any(consumer in command for command in calls)
    assert not any(
        "services/api/tests/test_unrelated.py" in command for command in calls
    )


@pytest.mark.parametrize("deleted", [False, True])
def test_non_src_script_initializer_keeps_canonical_import_readers(
    tmp_path, monkeypatch, deleted
):
    """A non-src scripts initializer keeps readers of its sibling modules."""
    initializer = "services/api/scripts/__init__.py"
    reader = "services/worker/tests/test_rebuild.py"
    _index_fixture(
        tmp_path,
        {
            initializer: "",
            "services/api/scripts/rebuild.py": "VALUE = 1\n",
            "services/api/tests/test_owner.py": "def test_owner(): pass\n",
            reader: "from scripts.rebuild import VALUE\n",
            "services/worker/tests/test_noise.py": (
                "class Item:\n    def __init__(self): pass\n"
            ),
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", initializer], check=True)
    roots, _, unknown = gate.touched_surfaces([initializer])
    assert gate._dotted_names(initializer) == ["scripts"]
    assert reader in roots
    assert "services/worker/tests/test_noise.py" not in roots
    assert not unknown


@pytest.mark.parametrize("plugin_kind", ["script", "package"])
@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("deleted", [False, True])
def test_launched_plugin_runner_selects_its_test_reader(
    tmp_path, monkeypatch, plugin_kind, mapped, deleted
):
    """Literal plugin runners retain their launched readers, even after deletion."""
    plugin = (
        "scripts/lanes/plugin.py"
        if plugin_kind == "script"
        else "packages/example/src/example/plugin.py"
    )
    name = "scripts.lanes.plugin" if plugin_kind == "script" else "example.plugin"
    runner = "scripts/runner.py"
    reader = "services/worker/tests/test_launch.py"
    _index_fixture(
        tmp_path,
        {
            plugin: "VALUE = 1\n",
            runner: (
                "import subprocess, sys\n"
                f'subprocess.run([sys.executable, "-m", "pytest", "-p", "{name}"])\n'
            ),
            reader: (
                "import subprocess, sys\n"
                'subprocess.run([sys.executable, "scripts/runner.py"])\n'
            ),
            "services/worker/tests/test_noise.py": 'note = "scripts/runner.py"\n',
        },
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    monkeypatch.chdir(tmp_path)
    recorded = coverage_map.CoverageMap(commit, "2026-11-06T00:00:00+00:00", {})
    monkeypatch.setattr(gate, "coverage_map", lambda: recorded if mapped else None)
    if deleted:
        subprocess.run(["git", "rm", "-q", plugin], check=True)
    assert reader in gate.launchers_reading(runner)
    roots, _, unknown = gate.touched_surfaces([plugin])
    assert reader in roots
    assert "services/worker/tests/test_noise.py" not in roots
    assert not unknown


def test_plugin_only_launcher_admits_a_package_plugin_rename(tmp_path, monkeypatch):
    """A renamed plugin keeps the declaring runner's launched test as admission."""
    old = "packages/example/src/example/old.py"
    new = "packages/example/src/example/new.py"
    runner = "scripts/runner.py"
    reader = "services/worker/tests/test_runner.py"
    _index_fixture(
        tmp_path,
        {
            old: "VALUE = 1\n",
            runner: 'args = ["-p", "example.old"]\n',
            reader: (
                "import subprocess, sys\n"
                'subprocess.run([sys.executable, "scripts/runner.py"])\n'
            ),
        },
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(["git", "mv", old, new], cwd=tmp_path, check=True)
    rename = subprocess.run(
        ["git", "diff", "--cached", "--name-status", "-M"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert rename == f"R100\t{old}\t{new}"
    (tmp_path / runner).write_text('args = ["-p", "example.new"]\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        gate,
        "coverage_map",
        lambda: coverage_map.CoverageMap(commit, "2026-11-06T00:00:00+00:00", {}),
    )
    roots, _, unknown = gate.touched_surfaces(
        [old, new, runner], changes=(("R100", old, new),)
    )
    assert reader in roots
    assert not unknown


@pytest.mark.parametrize(
    "addopts",
    [
        '"-p example.plugin --maxfail=2"',
        '"-pexample.plugin --maxfail=2"',
        '["-p", "example.plugin", "--maxfail=2"]',
    ],
)
@pytest.mark.parametrize("deleted", [False, True])
def test_tracked_root_pyproject_addopts_selects_plugin_readers(
    tmp_path, monkeypatch, addopts, deleted
):
    """Literal root addopts select every test root loading a changed plugin."""
    plugin = "packages/example/src/example/plugin.py"
    _index_fixture(
        tmp_path,
        {
            plugin: "VALUE = 1\n",
            "pyproject.toml": f"[tool.pytest.ini_options]\naddopts = {addopts}\n",
            "cli/tests/test_cli.py": "def test_cli(): pass\n",
            "services/worker/tests/test_worker.py": "def test_worker(): pass\n",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    if deleted:
        subprocess.run(["git", "rm", "-q", "-f", plugin], check=True)
    roots, _, unknown = gate.touched_surfaces([plugin])
    assert {"cli/tests", "services/worker/tests"} <= set(roots)
    assert not unknown


def test_pyproject_addopts_does_not_treat_quoted_flag_text_as_plugin(
    tmp_path, monkeypatch
):
    """A quoted expression mentioning -p is not a plugin option."""
    plugin = "packages/example/src/example/plugin.py"
    _index_fixture(
        tmp_path,
        {
            plugin: "VALUE = 1\n",
            "pyproject.toml": (
                "[tool.pytest.ini_options]\n"
                "addopts = \"--maxfail=2 -k 'not -p example.plugin'\"\n"
            ),
            "services/worker/tests/test_worker.py": "def test_worker(): pass\n",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    assert "services/worker/tests" not in gate.touched_surfaces([plugin])[0]


def test_untracked_root_pyproject_does_not_add_plugin_readers(tmp_path, monkeypatch):
    """Untracked configuration is not part of the outbound dependency graph."""
    plugin = "packages/example/src/example/plugin.py"
    _index_fixture(
        tmp_path,
        {
            plugin: "VALUE = 1\n",
            "services/worker/tests/test_worker.py": "def test_worker(): pass\n",
        },
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "-p example.plugin"\n'
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    assert "services/worker/tests" not in gate.touched_surfaces([plugin])[0]
