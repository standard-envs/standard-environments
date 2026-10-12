"""Analysis history reads its jobs in constant query count per page."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from test_trial_visibility_api import RUNNER, _trial

from ge_api.db.tables import JobSubmission, TrialAnalysis
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


async def test_history_job_queries_do_not_grow_with_page_size(client, session, users):
    """Every page loads job statuses together and preserves ordering and errors."""
    trial = await _trial(
        session, name="analysis-query-history", task=None, submitted_by=RUNNER
    )
    trial_id = trial.trial_id
    now = datetime.now(UTC)
    expected = []
    for index in range(6):
        job = JobSubmission(
            job_id=UUID(int=index + 1),
            submitted_by=RUNNER,
            status=RunStatus.FAILED if index % 2 else RunStatus.SUCCEEDED,
            harbor_job_config={},
            last_error=f"job error {index}" if index % 2 else None,
        )
        session.add(job)
        await session.flush()
        analysis = TrialAnalysis(
            job_id=job.job_id,
            source_trial_id=trial_id,
            agent="nop",
            model="test/model",
            created_at=now + timedelta(seconds=index // 2),
            report={"summary": f"Result {index}", "checks": {}}
            if index % 2 == 0
            else None,
        )
        session.add(analysis)
        expected.append(
            (analysis.created_at, str(job.job_id), str(job.status), job.last_error)
        )
    expected = [row[1:] for row in sorted(expected, reverse=True)]
    await session.flush()
    connection = await session.connection()
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Record SQL issued by the actual history endpoint."""
        if statement.lstrip().lower().startswith("select"):
            statements.append(statement.lower())

    query_counts = []
    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        for limit, offset in ((1, 0), (3, 0), (3, 3)):
            session.expunge_all()
            statements.clear()
            response = await client.get(
                f"/trials/{trial_id}/analyses?limit={limit}&offset={offset}",
                headers=as_user(RUNNER),
            )
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["total"] == 6
            assert [
                (row["job_id"], row["status"], row["error"]) for row in page["items"]
            ] == expected[offset : offset + limit]
            query_counts.append(len(statements))
            job_queries = [
                sql
                for sql in statements
                if sql.startswith("select job_submissions.")
                or "from trial_analyses join job_submissions" in sql
            ]
            assert len(job_queries) == 1, job_queries
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    assert len(set(query_counts)) == 1, query_counts


async def test_history_projects_report_availability_without_report_body(
    client, session, users
):
    """History omits report bodies; detail still returns the selected report."""
    trial = await _trial(
        session, name="summary-history", task=None, submitted_by=RUNNER
    )
    trial_id = trial.trial_id
    report = {"summary": "Retained report " * 1000, "checks": {}}
    expected = {}
    for stored_report in (report, None, sa.null()):
        job = JobSubmission(
            submitted_by=RUNNER, status=RunStatus.SUCCEEDED, harbor_job_config={}
        )
        session.add(job)
        await session.flush()
        session.add(
            TrialAnalysis(
                job_id=job.job_id,
                source_trial_id=trial_id,
                agent="nop",
                model="test/model",
                report=stored_report,
            )
        )
        expected[str(job.job_id)] = stored_report is report
    await session.flush()
    session.expunge_all()
    statements = []
    connection = await session.connection()

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Capture the history projection while excluding visibility SQL."""
        if "FROM trial_analyses JOIN job_submissions" in statement:
            statements.append(statement.lower())

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        response = await client.get(
            f"/trials/{trial_id}/analyses", headers=as_user(RUNNER)
        )
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    assert len(statements) == 1
    assert "trial_analyses.report," not in statements[0]
    assert "trial_analyses.report as" not in statements[0]
    rows = response.json()["items"]
    assert {row["job_id"]: row["report_available"] for row in rows} == expected
    assert all(row["report"] is None for row in rows)
    assert report["summary"] not in response.text
    for job_id, available in expected.items():
        detail = await client.get(
            f"/trials/{trial_id}/analyses/{job_id}", headers=as_user(RUNNER)
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["report_available"] == available
        assert detail.json()["report"] == (report if available else None)
