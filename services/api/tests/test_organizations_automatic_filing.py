"""One shared organization per person, and launches filed under it by the database."""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

VERSIONS = Path(__file__).resolve().parents[1] / "migrations/versions"


def _migration(name: str) -> ModuleType:
    """One migration file, imported without a database."""
    spec = spec_from_file_location(f"migration_{name}", VERSIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _executed(migration: ModuleType, action: str) -> list[str]:
    """The SQL a migration runs, each statement on one line."""
    with patch.object(migration, "op", MagicMock()) as op:
        getattr(migration, action)()
    return [" ".join(call.args[0].split()) for call in op.execute.call_args_list]


# No test may use a database (CLAUDE.md, Tests rule 5), so these read the SQL's rules.
def test_a_launch_files_under_the_shared_organization_before_the_personal_one() -> None:
    """Nobody's launch is NULL, an admin's is internal, a member's is the shared one."""
    function = _executed(_migration("20261208_one_shared_organization"), "upgrade")[0]

    assert function.startswith(
        "CREATE OR REPLACE FUNCTION launch_organization(p_user_id text) RETURNS uuid"
    )
    order = [
        "WHEN p_user_id IS NULL THEN NULL",
        "u.role IN ('admin', 'dev')",
        "o.kind = 'internal'::organization_kind",
        "ELSE COALESCE(",
        "m.user_id = p_user_id AND o.kind = 'shared'::organization_kind",
        "ORDER BY m.created_at, o.organization_id",
        "o.kind = 'personal'::organization_kind AND o.created_by = p_user_id",
    ]
    assert [function.index(each) for each in order] == sorted(
        function.index(each) for each in order
    )


def test_a_join_locks_the_person_before_looking_for_another_membership() -> None:
    """Two joins at once run one after the other, so the second sees the first."""
    check, trigger = _executed(
        _migration("20261208_one_shared_organization"), "upgrade"
    )[1:]

    order = [
        "o.kind = 'shared'::organization_kind",
        "pg_advisory_xact_lock(hashtextextended('org-member:' || NEW.user_id, 0))",
        "m.organization_id <> NEW.organization_id",
        "ERRCODE = 'unique_violation'",
    ]
    assert [check.index(each) for each in order] == sorted(
        check.index(each) for each in order
    )
    assert "BEFORE INSERT ON organization_members FOR EACH ROW" in trigger


def test_the_downgrade_files_launches_as_before() -> None:
    """It drops the trigger and its function, then restores the function it replaced."""
    before = _executed(_migration("20261203_organizations_launch_cols"), "upgrade")[0]

    *dropped, restored = _executed(
        _migration("20261208_one_shared_organization"), "downgrade"
    )

    assert [each.split()[:2] for each in dropped] == [
        ["DROP", "TRIGGER"],
        ["DROP", "FUNCTION"],
    ]
    assert restored == before.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
