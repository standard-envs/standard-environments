"""Approval requirements for settings on a separate verifier."""

from unittest.mock import MagicMock

import pytest

from ge_core.harbor.task_compose import validate_task_compose


@pytest.mark.parametrize("setting", ["privileged: true", "cgroup: host"])
def test_separate_verifier_requires_version_approval(monkeypatch, setting):
    """An in-memory verifier service cannot request either host-authority setting."""
    from ge_core.harbor import task_compose

    monkeypatch.setattr(task_compose, "dedicated_verifier_phases", lambda _: {"tests"})
    monkeypatch.setattr(task_compose, "egress_controlled_phases", lambda _: set())
    monkeypatch.setattr(
        task_compose, "privileged_environment_unlocked", lambda *args, **kwargs: False
    )
    root = MagicMock()
    missing = MagicMock()
    missing.is_file.return_value = False
    compose = MagicMock()
    compose.is_file.return_value = True
    compose.name = "docker-compose.yaml"
    compose.read_text.return_value = f"services:\n  judge:\n    {setting}\n"
    compose.parent.__truediv__.return_value.exists.return_value = False
    root.__truediv__.side_effect = lambda path: (
        compose if path == "tests/docker-compose.yaml" else missing
    )

    with pytest.raises(ValueError, match="requires reviewer approval or owner trust"):
        validate_task_compose(root)
