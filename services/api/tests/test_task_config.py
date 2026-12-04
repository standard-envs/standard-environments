"""Pure tests for parsing a task's retained task.toml and Harbor's verifier modes."""

from __future__ import annotations

import tomllib

import pytest

from ge_api.services.task_config import effective_verifier_modes, parsed_task_toml

VERSIONED = 'version = "1.0"\n'
#: Parses as TOML, but Harbor refuses `shared` mode with a verifier environment.
REFUSED = (
    VERSIONED + '\n[verifier]\nenvironment_mode = "shared"\n\n[verifier.environment]\n'
)
#: One step names `separate` itself; the other inherits the task's default `shared`.
RESOLVED = (
    VERSIONED
    + '\n[[steps]]\nname = "build"\n\n[steps.verifier]\nenvironment_mode = "separate"\n'
    + '\n[[steps]]\nname = "grade"\n'
)


def test_unparseable_toml_gives_a_none_pair() -> None:
    """Text that is not TOML yields no config and no verifier modes."""
    assert parsed_task_toml("[verifier\nenvironment_mode =") == (None, None)


def test_toml_harbor_refuses_keeps_config_and_drops_modes() -> None:
    """Valid TOML that Harbor refuses keeps its parsed config and yields no modes."""
    config, modes = parsed_task_toml(REFUSED)
    assert config == tomllib.loads(REFUSED)
    assert modes is None
    # The match pins that the refusal is Harbor's own. parsed_task_toml turns any
    # ValueError into modes None, so `modes is None` alone cannot tell a Harbor
    # refusal from any other ValueError. A Harbor rewording is a pin bump to review,
    # so this test failing on one is intended.
    with pytest.raises(ValueError, match="is incompatible with"):
        effective_verifier_modes(tomllib.loads(REFUSED))


def test_verifier_modes_resolve_task_and_each_step() -> None:
    """The task reports its own mode, and each step reports its own or inherits it."""
    _config, modes = parsed_task_toml(RESOLVED)
    assert modes == {"task": "shared", "steps": ["separate", "shared"]}


def test_caller_config_keeps_its_version_after_harbor_validation() -> None:
    """The caller's dict keeps its version key, because Harbor renames it in place."""
    config = tomllib.loads(VERSIONED)
    effective_verifier_modes(config)
    assert config == {"version": "1.0"}


def test_task_without_steps_has_an_empty_step_list() -> None:
    """A task with no steps reports its task mode and an empty step list."""
    modes = effective_verifier_modes(tomllib.loads(VERSIONED))
    assert modes == {"task": "shared", "steps": []}
