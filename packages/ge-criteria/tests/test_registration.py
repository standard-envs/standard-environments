"""Contract tests: the package must plug into rewardkit exactly like a built-in.

These are the tests that break if rewardkit changes its registration contract,
which is the failure mode most likely to go unnoticed -- every criterion would
still pass its own unit test while being unreachable from a task's tests/ dir.
"""

from __future__ import annotations

import warnings

import pytest
import rewardkit as rk
import rewardkit.criteria  # noqa: F401 -- populates _builtin_names before we import
from rewardkit.session import _builtin_names, _factory_registry

import ge_criteria

EXPECTED_BUILTIN_COUNT = 23


def test_builtin_count_is_what_the_audit_found():
    """Guards the audit: a rewardkit bump that adds criteria should be noticed.

    If this fails because the number went up, check whether the new built-in
    supersedes something in this package before updating the constant.
    """
    assert len(_builtin_names) == EXPECTED_BUILTIN_COUNT


def test_every_criterion_registers():
    registered = set(_factory_registry)
    for module, names in ge_criteria.CRITERIA.items():
        for name in names:
            assert name in registered, f"{module}.{name} did not register"


def test_no_criterion_shadows_a_builtin():
    """Overriding a built-in is legal but silently changes every task's grading."""
    ours = {name for names in ge_criteria.CRITERIA.values() for name in names}
    assert not (ours & _builtin_names)


def test_registering_emits_no_override_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        import importlib

        importlib.reload(ge_criteria.spreadsheet)


def test_every_criterion_is_shared():
    """A criteria *library* must set shared=True or it spams every grading run.

    ``rewardkit/runner.py`` warns for each criterion that was registered while
    importing a task's tests/ files but never called. Because a task imports
    ge_criteria to get one criterion, all the others it did not call would
    warn -- roughly twenty warnings per reward directory. ``shared=True`` is
    rewardkit's own mechanism for "defined here, used from other files".
    """
    unshared = [
        name
        for names in ge_criteria.CRITERIA.values()
        for name in names
        if not getattr(_factory_registry[name], "_shared", False)
    ]
    assert not unshared, f"criteria missing shared=True: {unshared}"


def test_criteria_are_reachable_through_rk():
    for names in ge_criteria.CRITERIA.values():
        for name in names:
            assert callable(getattr(rk, name))


def test_direct_call_is_refused():
    """Calling the decorated function bypasses registration; rewardkit blocks it."""
    from ge_criteria.spreadsheet import sheet_cell_matches

    with pytest.raises(TypeError, match="Call criteria through the rewardkit module"):
        sheet_cell_matches()


def test_factory_returns_a_workspace_callable(workspace):
    check = rk.json_parses("order.json")
    assert callable(check)
    assert check(workspace) is True


def test_weight_and_name_are_accepted(workspace):
    """The factory must still take rewardkit's standard kwargs."""
    check = rk.json_parses("order.json", weight=2.5, name="custom-name")
    assert check._criterion_name == "custom-name"
    assert check(workspace) is True


def test_description_template_renders(workspace):
    check = rk.sheet_cell_matches("book.xlsx", "A2", expected="North")
    assert "book.xlsx" in check._criterion_description
    assert "A2" in check._criterion_description


@pytest.mark.parametrize(
    "name",
    ["sheet_cell_matches", "json_query_matches", "db_query_matches"],
)
def test_return_type_is_rewardkit_compatible(workspace, name):
    """Rewardkit rejects anything that is not bool, int, or float."""
    calls = {
        "sheet_cell_matches": ("book.xlsx", "A2"),
        "json_query_matches": ("order.json", "$.status"),
        "db_query_matches": ("app.db", "SELECT region FROM orders LIMIT 1"),
    }
    result = getattr(rk, name)(*calls[name], expected="x")(workspace)
    assert isinstance(result, (bool, int, float))
