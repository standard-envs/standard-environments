"""Analysis history reads its jobs in constant query count per page."""

from datetime import UTC, datetime, timedelta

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
            created_at=now + timedelta(seconds=index),
            report={"summary": f"Result {index}", "checks": {}}
            if index % 2 == 0
            else None,
        )
        session.add(analysis)
        expected.insert(0, (str(job.job_id), str(job.status), job.last_error))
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
