"""`validate_task_identity` accepts Harbor's org/name shape and nothing else."""

from __future__ import annotations

import pytest

from ge_cli_core.harbor.task_identity import validate_task_identity


@pytest.mark.parametrize("identity", ["a/b", "0/Z", "acme/widget-2.0_x", "a-/b."])
def test_an_org_and_name_are_accepted(identity: str) -> None:
    """Letters and digits start each part; dots, hyphens and underscores may follow."""
    validate_task_identity(identity)


@pytest.mark.parametrize(
    "identity",
    [
        *("", "a", "a/", "/b", "a/b/c"),
        *(".a/b", "a/-b", "a/_b", "a/b..c"),
        *("é/b", "a/bé", "a b/c", "a/b\n"),
    ],
)
def test_any_other_shape_is_refused(identity: str) -> None:
    """A missing or extra part, a leading mark, `..`, or any other character."""
    with pytest.raises(ValueError, match="org/name"):
        validate_task_identity(identity)
