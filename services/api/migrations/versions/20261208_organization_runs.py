"""Members read each other's runs: a membership change queues counts and transcripts,
and a benchmark's or task's change asks for its groups. Revision ID: 6d2f8b41c9e5."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "6d2f8b41c9e5"
down_revision = "b4e9c1a7f206"
branch_labels = None
depends_on = None

_VERSIONS = Path(__file__).parent
#: The revision whose membership triggers this one widens.
_MEMBERS = run_path(str(_VERSIONS / "20261208_member_access_keys.py"))
#: The revision that asks for a group's rewrite when a benchmark changes.
_ASKS = run_path(str(_VERSIONS / "20261127_run_group_trial_visibility.py"))
#: The revision that asks for a group's rewrite when a task changes.
_TASK_ASKS = run_path(str(_VERSIONS / "20261128_trialless_group_visibility_asks.py"))
_TASK_GROUPS = f"{_TASK_ASKS['_TASK_GROUPS']} UNION {_TASK_ASKS['_TRIALLESS_GROUPS']}"
# Review finding (a task's change asks for no group by its organization or by its own
# run with no trial) shown invalid: a task's organization is set on insert and never
# updated, and `75f64c52890d` already asks for groups whose own runs have no trial.
#: Each group with a run of the benchmark's tasks, whether or not it has a trial yet:
#: a group's member key depends on who may read the tasks it runs.
RUN_GROUPS = """UNION
SELECT e.group_id FROM custom_benchmark_tasks member
JOIN job_submissions run ON run.task_id = member.task_id
JOIN run_group_attempt_executions e ON e.job_id = run.job_id
WHERE member.benchmark_id = r.benchmark_id
"""
#: The groups whose runs a replacing regrade grades, by the regrade's task alone: it
#: can close its group to members before it has a trial.
_REGRADED = """UNION
SELECT e.group_id FROM job_submissions regrade
JOIN trials graded ON graded.trial_id = regrade.retry_of_trial_id
JOIN run_group_attempt_executions e ON e.job_id = graded.job_id
WHERE regrade.grading_purpose = 'replace' AND regrade.task_id IN ({})
"""
BENCHMARK_REGRADES = _REGRADED.format(
    "SELECT m.task_id FROM custom_benchmark_tasks m"
    " WHERE m.benchmark_id = r.benchmark_id"
)
#: A fork's returned runs follow its parent, so the parent's change counts as its own.
TASK_REGRADES = _REGRADED.format(
    "SELECT task_key UNION ALL SELECT f.fork_task_id"
    " FROM task_run_returns f WHERE f.parent_task_id = task_key"
)
_SHARED = (
    " JOIN organizations o ON o.organization_id = c.organization_id"
    " AND o.kind = 'shared'"
)
#: Each family the organization ran, by a run filed under it or a slot of its groups,
#: which a joining member's counts gain and a leaving one's lose.
RUN_FAMILIES = (
    f" UNION SELECT t.org, t.name, NULL::uuid FROM changed c{_SHARED}"
    " JOIN job_submissions j ON j.organization_id = c.organization_id"
    " JOIN tasks t ON t.task_id = j.task_id"
    f" UNION SELECT t.org, t.name, NULL::uuid FROM changed c{_SHARED}"
    " JOIN run_groups g ON g.organization_id = c.organization_id"
    " JOIN run_group_tasks m ON m.group_id = g.group_id"
    " JOIN tasks t ON t.task_id = m.task_id"
)
# Review finding (wake the account a membership is added for or moved to) shown invalid:
# it only gains access, and a transcript it already has open stays open.
#: An open transcript rechecks its reader's access when one of its subjects is named.
WAKE = """\
CREATE FUNCTION task_qa_auth_organization_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_task_qa_commands', 'user:' || OLD.user_id);
    RETURN NULL;
END;
$$"""
WAKE_TRIGGER = (
    "CREATE TRIGGER task_qa_auth_write"
    " AFTER DELETE OR UPDATE OF organization_id, user_id ON organization_members"
    " FOR EACH ROW EXECUTE FUNCTION task_qa_auth_organization_members()"
)


def _queue(families: str) -> None:
    """Replace the triggers that queue what a membership change opens or closes."""
    for event, rows in _MEMBERS["BOARD_EVENTS"]:
        # bounded: DDL only; drops functions or triggers and touches no rows.
        op.execute(
            f"DROP TRIGGER score_refresh_{event.lower()} ON organization_members"
        )
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(
            _MEMBERS["_BOARDS"]["_create"](
                "organization_members", event, rows, families, _MEMBERS["COLUMNS"]
            )
        )


def _ask(groups: str) -> None:
    """Replace the function that asks for *groups* when a benchmark changes."""
    function = _ASKS["_update_function"]("custom_benchmarks", groups)
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(function.replace("CREATE", "CREATE OR REPLACE", 1))


def upgrade() -> None:
    """Queue the organization's families, wake the account's transcripts, and ask for
    the groups a benchmark's or task's change opens or closes."""
    # Review finding (queue what today's members gain) declined: before the deploy, the
    # old release may drain those rows by its own rule. A family's next refresh, or
    # anyone joining or leaving the organization, recounts it.
    _queue(_MEMBERS["BOARD_FAMILIES"] + RUN_FAMILIES)
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(WAKE)
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(WAKE_TRIGGER)
    _ask(_ASKS["_BENCHMARK_GROUPS"] + RUN_GROUPS + BENCHMARK_REGRADES)
    # bounded: DDL only; defines functions or triggers and touches no rows.
    _TASK_ASKS["_replace_asks"](_TASK_GROUPS + TASK_REGRADES)


def downgrade() -> None:
    """Drop the wake, and queue and ask for only what the earlier revisions did."""
    # Review finding (queue the families whose counts this narrows) shown invalid: the
    # release still running may drain the rows and count by this rule again. A count opens
    # no run, and a family's next refresh recounts each account it stores a count for.
    # bounded: DDL only; drops functions or triggers and touches no rows.
    op.execute("DROP TRIGGER task_qa_auth_write ON organization_members")
    # bounded: DDL only; drops functions or triggers and touches no rows.
    op.execute("DROP FUNCTION task_qa_auth_organization_members()")
    _queue(_MEMBERS["BOARD_FAMILIES"])
    _ask(_ASKS["_BENCHMARK_GROUPS"])
    # bounded: DDL only; defines functions or triggers and touches no rows.
    _TASK_ASKS["_replace_asks"](_TASK_GROUPS)
