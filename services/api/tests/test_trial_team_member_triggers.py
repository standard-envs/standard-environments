"""Every write to a team's stored seats queues its run's boards and wakes its open pages
(STA-1838)."""

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

from test_private_family_trigger_registry import (
    VERSIONS_DIR,
    _load_module,
    _replay_trigger_chain,
)

from ge_api.db.tables import TrialTeamMember

_MIGRATION = VERSIONS_DIR / "20261229_trial_team_member_triggers.py"
_ACTIVITY_MIGRATION = VERSIONS_DIR / "20261230_trial_seat_grades.py"
_KEY = {"trial_id", "seat_name"}
#: A read of the trial returns them; no board may hold them.
_PAGE_ONLY = {"startup_error", "trajectory_path", "trace_digest"}


def _columns() -> set[str]:
    """The seat table's columns, from the model."""
    return set(TrialTeamMember.__table__.columns.keys())


def _statements(step: str, path: object = _MIGRATION) -> list[str]:
    """The SQL the migration's *step* sends, one space between words."""
    module = _load_module(path)
    op = MagicMock()
    with patch.object(module, "op", op):
        getattr(module, step)()
    return [" ".join(str(call.args[0]).split()) for call in op.execute.call_args_list]


def _one(statements: list[str], start: str) -> str:
    """The only statement that begins with *start*."""
    found = [sql for sql in statements if sql.startswith(start)]
    assert len(found) == 1, (start, found)
    return found[0]


def test_trial_team_member_triggers_cover_all_analytics_columns() -> None:
    """A new seat column is watched by both triggers or named as one no board holds."""
    triggers, _ = _replay_trigger_chain()
    assert triggers[("trial_team_members", "UPDATE")]["columns"] == (
        _columns() - _PAGE_ONLY
    )
    update = _one(
        _statements("upgrade", _ACTIVITY_MIGRATION),
        "CREATE TRIGGER live_change_update ",
    )
    guard = re.search(r"WHEN \(\((.+)\) IS DISTINCT FROM \((.+)\)\) EXECUTE", update)
    assert guard is not None, update
    old, new = (side.split(", ") for side in guard.groups())
    assert set(old) == {f"OLD.{name}" for name in _columns() - _KEY}
    assert new == [name.replace("OLD.", "NEW.") for name in old]


def test_every_seat_write_queues_a_reread_of_its_own_run() -> None:
    """Each event's row names the job, so a run still going holds its mark, and waits
    for the drain as no removal, so a private run's seats never score in the commit."""
    triggers, _ = _replay_trigger_chain()
    for event, tables in (
        ("INSERT", "REFERENCING NEW TABLE AS new_score_rows FOR EACH STATEMENT"),
        (
            "UPDATE",
            "REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
            " FOR EACH STATEMENT",
        ),
        ("DELETE", "REFERENCING OLD TABLE AS old_score_rows FOR EACH STATEMENT"),
    ):
        entry = triggers[("trial_team_members", event)]
        assert entry["sql"] == (
            "SELECT t.org, t.name, r.job_id FROM changed c JOIN trials r"
            " ON r.trial_id = c.trial_id JOIN tasks t ON t.task_id = r.task_id"
        )
        assert entry["flags"] == ("true", "true"), event
        assert tables in " ".join(str(entry["raw"]).split())


def test_a_seat_write_wakes_its_trial_job_and_group_pages() -> None:
    """A new or deleted seat always notifies, and a retried slot's group is found."""
    upgrade = _statements("upgrade")
    assert _one(upgrade, "CREATE TRIGGER live_change_write ") == (
        "CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON trial_team_members"
        " FOR EACH ROW EXECUTE FUNCTION live_change_trial_team_members()"
    )
    body = _one(upgrade, "CREATE FUNCTION live_change_trial_team_members()")
    job = "(SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id)"
    assert "SELECT 'trial:' || r.trial_id UNION ALL" in body
    assert f"SELECT 'job:' || {job}" in body
    assert f"FROM run_group_jobs g WHERE g.job_id = {job}" in body
    assert f"FROM run_group_attempt_executions a WHERE a.job_id = {job}" in body
    assert "IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;" in body
    assert "PERFORM pg_notify('ge_live_changes', subject);" in body
    # JIT compiles the lookups again for every seat a statement writes.
    assert "ALTER FUNCTION live_change_trial_team_members() SET jit = off" in upgrade


def test_downgrade_drops_what_upgrade_made_and_keeps_the_shared_queue() -> None:
    """Both steps give up a lock after 2 s, and other tables' triggers keep working."""
    upgrade, downgrade = _statements("upgrade"), _statements("downgrade")
    assert upgrade[0] == downgrade[0] == "SET LOCAL lock_timeout = '2s'"
    made = set()
    for sql in upgrade[1:]:
        if sql.startswith("ALTER "):
            continue
        _, kind, name, *rest = sql.split()
        on = f" ON {rest[rest.index('ON') + 1]}" if kind == "TRIGGER" else ""
        made.add(f"DROP {kind} {name}{on}")
    assert len(made) == 6
    assert set(downgrade[1:]) == made
    # A trigger goes before the function it runs.
    assert downgrade[-1] == "DROP FUNCTION live_change_trial_team_members()"
