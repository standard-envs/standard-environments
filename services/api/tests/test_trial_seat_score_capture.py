"""Keep the seat-score capture migration aligned with the run-list sources."""

from pathlib import Path
from runpy import run_path

from ge_api.services import run_list_rows

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261231_trial_seat_score_parts.py"
)


def test_capture_uses_the_registered_lineage_sources_and_all_statement_events() -> None:
    """Every frozen source keeps its run-list mapping and handles all three writes."""
    migration = run_path(str(MIGRATION))
    registry = {
        table: (seeds, columns) for table, seeds, columns in run_list_rows.ASK_TABLES
    }
    assert {source[0] for source in migration["SOURCES"]} == {
        "job_submissions",
        "draft_revision_runs",
        "trials",
        "trial_rewards",
        "trial_team_members",
        "trial_seat_grade_reports",
        "trial_seat_grades",
        "tasks",
        "task_run_returns",
        "custom_benchmarks",
        "custom_benchmark_tasks",
        "skill2env_task_origins",
        "run_groups",
        "run_group_jobs",
        "run_group_task_revisions",
        "run_group_tasks",
        "run_group_attempt_slots",
        "run_group_attempt_executions",
        "run_group_attempt_current_executions",
    }
    for table, key, seeds, columns in migration["SOURCES"]:
        assert (seeds, columns) == registry[table]
        assert key == run_list_rows.ask_key(table)
        statements = migration["capture_sql"](table, key, seeds, columns)
        assert len(statements) == 4
        assert "AFTER INSERT" in statements[1]
        assert "AFTER DELETE" in statements[2]
        assert "AFTER UPDATE" in statements[3]


def test_grade_evidence_marks_counted_without_withdrawing_activity() -> None:
    """Grade-only source writes retain activity while the overlay is pending."""
    migration = run_path(str(MIGRATION))
    sources = {source[0]: source for source in migration["SOURCES"]}
    for table in ("trial_seat_grade_reports", "trial_seat_grades", "trial_rewards"):
        function = migration["capture_sql"](*sources[table])[0]
        assert "VALUES ('counted')" in function
        assert "('activity')" not in function


def test_each_trigger_branch_walks_lineage_once() -> None:
    """A source statement visits its affected lineage once per operation."""
    migration = run_path(str(MIGRATION))
    for source in migration["SOURCES"]:
        function = migration["capture_sql"](*source)[0]
        branches = function.split("IF TG_OP = 'INSERT' THEN ", 1)[1]
        insert, branches = branches.split("ELSIF TG_OP = 'DELETE' THEN ", 1)
        delete, update = branches.split("ELSE ", 1)
        for branch in (insert, delete, update):
            assert branch.count("WITH RECURSIVE lineage") == 1, source[0]
