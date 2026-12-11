"""Task layout metadata shared by bundle views and Compose admission."""

import subprocess
import sys

import pytest

from ge_cli_core import task_layout
from ge_cli_core.harbor import task_instruction
from ge_core import bundle


def test_compose_validator_import_does_not_load_bundle_storage():
    """Importing the validator does not pull in bundle view or storage code."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import ge_core.harbor.task_compose; "
            "assert 'ge_core.bundle' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_bundle_reexports_the_single_task_layout_contract():
    """Existing bundle imports point to the shared layout values and functions."""
    for name in (
        "COMPOSE_FILES",
        "COMPOSE_FILENAMES",
        "STEP_COMPOSE_FILES",
        "STEP_BUILD_FILES",
        "MAX_STEP_COMPOSE_BYTES",
        "MAX_BUNDLE_ENTRIES",
        "step_files",
        "step_compose_files",
    ):
        assert getattr(bundle, name) is getattr(task_layout, name)
    assert task_instruction.declared_step_names is task_layout.declared_step_names
    assert task_instruction.is_step_name is task_layout.is_step_name


@pytest.mark.parametrize("name", ["one", "phase one"])
def test_declared_step_compose_paths_are_exact(name):
    """Only the declared valid step contributes its two Compose paths."""
    toml = f'[[steps]]\nname = "{name}"\n'.encode()
    assert task_layout.step_compose_files(toml) == (
        f"steps/{name}/tests/docker-compose.yaml",
        f"steps/{name}/tests/docker-compose.yml",
    )


@pytest.mark.parametrize("toml", [b"steps = 1", b"[[steps]]\nname='../escape'"])
def test_malformed_step_list_is_not_expanded(toml):
    """Malformed or unsafe step names cannot expand layout paths."""
    assert task_layout.step_compose_files(toml) is None


def test_every_declared_step_names_its_files_past_32_steps():
    """A 177-step eval, one step per tool call, names every step's build file."""
    names = [f"call_{n:03d}" for n in range(1, 177)] + ["report"]
    toml = "".join(f"[[steps]]\nname='{n}'\n" for n in names).encode()
    assert task_layout.step_files(toml, task_layout.STEP_BUILD_FILES) == tuple(
        f"steps/{name}/tests/Dockerfile" for name in names
    )


@pytest.mark.parametrize(
    ("task", "step", "separate"),
    [
        ({}, {}, False),
        ({"environment": {"cpus": 1}}, {}, True),
        ({"environment_mode": "separate"}, {}, True),
        ({"environment": {"cpus": 1}}, {"environment_mode": "shared"}, False),
        ({"environment_mode": "shared"}, {"environment": {"cpus": 1}}, True),
        ({"environment_mode": "shared"}, {"environment_mode": "separate"}, True),
    ],
)
def test_step_verifier_separate_follows_harbors_precedence(task, step, separate):
    """A step's own setting wins; a step that sets nothing inherits the task's."""
    assert task_layout.step_verifier_separate(task, step) is separate


def test_a_step_list_longer_than_a_bundle_can_hold_is_malformed(monkeypatch):
    """Review (headless, 2026-11-10): no valid task declares more steps than its bundle
    holds entries, so a longer list is refused before any per-step work."""
    monkeypatch.setattr(task_layout, "MAX_BUNDLE_ENTRIES", 3)
    steps = [{"name": f"s{i}"} for i in range(4)]
    assert task_layout.declared_step_names({"steps": steps[:3]}) == ["s0", "s1", "s2"]
    assert task_layout.declared_step_names({"steps": steps}) == [""]
