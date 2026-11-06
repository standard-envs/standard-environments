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
        "scripts/lanes/runner.py": 'args = ["-p", "rss_budget"]\n',
        "packages/x/src/pkg/scripts/run.py": "VALUE = 1\n",
        "cli/tests/test_runner.py": "from scripts.lanes.runner import args\n",
        "cli/tests/test_plugin.py": 'args = ["-p", "coverage_calls"]\n',
        "cli/tests/test_package.py": "from pkg.scripts.run import VALUE\n",
        "services/worker/tests/test_dotted.py": (
            'args = ["-p", "scripts.lanes.dotted_plugin"]\n'
        ),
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
    monkeypatch.setattr(gate, "coverage_map", lambda: None)
    assert (
        "cli/tests/test_runner.py"
        in gate.touched_surfaces(["scripts/lanes/rss_budget.py"])[0]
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


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("initializer", [False, True])
def test_package_pytest_plugin_selects_cross_suite_readers_when_deleted(
    tmp_path, monkeypatch, mapped, initializer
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
        {target: ("packages/example/tests/test_owner.py",)},
    )
    monkeypatch.setattr(gate, "coverage_map", lambda: recorded if mapped else None)
    for deleted in (False, True):
        if deleted:
            subprocess.run(["git", "rm", "-q", target], check=True)
            gate._tracked_python_files.cache_clear()
            gate._module_files.cache_clear()
            gate._package_map.cache_clear()
            gate._import_names.cache_clear()
            gate._importers.cache_clear()
            gate._pytest_plugin_importers.cache_clear()
            gate._launcher_reads.cache_clear()
        roots, _, _ = gate.touched_surfaces([target])
        assert "services/api/tests/flows" in roots
        assert "services/worker/tests/test_plugin.py" in roots
