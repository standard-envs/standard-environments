"""Query-work regressions for catalog reads on a growing publication list."""

from collections.abc import Iterator
from typing import Any

import sqlalchemy as sa
from test_dataset_reads_api import _member, _publication, _scored_run

from ge_api.db.tables import CanonicalDatasetTask
from ge_api.services.dataset_reads import list_publication_tasks, list_publications
from ge_api.testing import drain_score_queue


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk execution nodes, including correlated subplans."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


def _scan_work(plan: dict[str, Any], alias: str) -> float:
    """Count examined rows across executions, with one unit for an empty probe."""
    scans = [node for node in _plan_nodes(plan) if node.get("Alias") == alias]
    assert scans, (alias, plan)
    return sum(
        node["Actual Loops"]
        * max(
            1,
            node["Actual Rows"]
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0),
        )
        for node in scans
    )


async def test_publication_counts_do_not_rescan_jobs_per_publication(session, users):
    """Growing the library must not repeat the eligible-job scan for every card."""
    for index in range(24):
        seed = f"query-work-{index}"
        dataset_id = await _publication(session, name=seed, seed=seed, task_count=1)
        task = await _member(session, dataset_id, ordinal=0, seed=seed)
        await _scored_run(session, task, seed=seed)
    await session.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(
        sa.text("ANALYZE job_submissions, tasks, canonical_dataset_tasks")
    )
    statements = []

    connection = await session.connection()

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        """Retain the actual service query and its bound parameters."""
        statements.append((statement, parameters))

    await drain_score_queue(session)
    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        listing = await list_publications(session, None, limit=10, offset=0)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    assert listing.total == 24
    assert [row.scored_run_count for row in listing.rows] == [1] * 10
    sql, parameters = statements[0]
    plan = (
        await connection.exec_driver_sql(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, parameters
        )
    ).scalar_one()[0]["Plan"]
    work = _scan_work(plan, "job_submissions")
    assert work <= 24, work


async def test_a_member_page_counts_its_runs_in_one_statement(session, users):
    """The counts never run per member: the page reads no reward, and one statement
    counts every member's family together."""
    dataset_id = await _publication(
        session, name="member-counts", seed="member-counts", task_count=3
    )
    for index in range(3):
        seed = f"member-counts-{index}"
        task = await _member(session, dataset_id, ordinal=index, seed=seed)
        await _scored_run(session, task, seed=seed)
    await drain_score_queue(session)
    statements = []
    connection = await session.connection()

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Retain each statement the page runs."""
        statements.append(statement)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        rows, total = await list_publication_tasks(
            session, None, dataset_id, limit=10, offset=0
        )
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)

    assert total == 3
    assert [(row.run_count, row.graded_trial_count) for row in rows] == [(1, 1)] * 3
    gates = [sql for sql in statements if "run_list_asks" in sql]
    (counting,) = [
        sql for sql in statements if "trial_rewards" in sql and sql not in gates
    ]
    assert len(gates) == 1
    assert "canonical_dataset_tasks" not in counting


async def test_leaderboard_does_not_recount_all_attempts_per_trial(session, users):
    """Attempt history work must grow with history, not history times scored trials."""
    from test_dataset_reads_api import _run, _score

    from ge_api.services.dataset_leaderboard import dataset_leaderboard
    from ge_core.ports.runner import RunStatus

    task_count, history_length = 8, 12
    dataset_id = await _publication(
        session, name="query-rounds", seed="query-rounds", task_count=task_count
    )
    for index in range(task_count):
        task = await _member(
            session, dataset_id, ordinal=index, seed=f"query-rounds-{index}"
        )
        previous = None
        for attempt in range(history_length):
            job = await _run(session, task, status=RunStatus.SUCCEEDED)
            if previous is not None:
                job.retry_of_trial_id = previous.trial_id
            previous = await _score(
                session, job, task, seed=f"{index}-{attempt}", config_version="1.0.0"
            )
    await session.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(
        sa.text("ANALYZE job_submissions, trials, canonical_dataset_tasks")
    )
    projected: list[tuple[str, Any]] = []
    read: list[str] = []
    connection = await session.connection()

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        """Retain the projector's attempt counting and the read's statements."""
        if "regrade_job" in statement:
            projected.append((statement, parameters))
        read.append(statement)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await drain_score_queue(session)
        read.clear()
        result = await dataset_leaderboard(
            session,
            None,
            dataset_id,
            limit=20,
            offset=0,
            incomplete_offset=0,
            missing_limit=20,
            missing_offset=0,
        )
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    assert result.total == 1
    # Attempts are counted once, when stored; the read recounts nothing.
    assert not any("regrade_job" in statement for statement in read)
    assert projected
    for sql, parameters in projected:
        plan = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, parameters
            )
        ).scalar_one()[0]["Plan"]
        work = _scan_work(plan, "regrade_job")
        assert work <= task_count * history_length, work


async def test_current_task_pages_use_ordered_indexes(session, users):
    """Current-task indexes can seek ordered catalog and owner pages without sorting."""
    # Review: ast.get_docstring confirms this first statement documents the test.
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_core.models.task import TaskVisibility

    await session.execute(
        sa.insert(Task),
        [
            {
                "org": "performance",
                "name": f"task-{index}",
                "version": 1,
                "digest": f"sha256:{index:064x}",
                "task_id": uuid4(),
                "title": f"Task {index}",
                "contributor_id": "dev-contributor" if index % 2 else "dev-admin",
                "visibility": TaskVisibility.BENCHMARK,
            }
            for index in range(6000)
        ],
    )
    await session.execute(sa.text("ANALYZE tasks"))
    for owner_filter in ("", "AND contributor_id = 'dev-contributor'"):
        plan = (
            await session.execute(
                sa.text(
                    "EXPLAIN (ANALYZE, FORMAT JSON) SELECT * FROM tasks "
                    "WHERE superseded_by_task_id IS NULL "
                    + owner_filter
                    + " ORDER BY created_at DESC, task_id DESC LIMIT 50"
                )
            )
        ).scalar_one()[0]["Plan"]
        nodes = list(_plan_nodes(plan))
        assert plan["Actual Rows"] == 50
        assert not any(node["Node Type"] == "Sort" for node in nodes), nodes


async def test_grouped_counts_deduplicate_membership_but_keep_each_publication(
    session, users
):
    """A run counts once per publication even when its task has two ordinals."""
    # Review: ast.get_docstring confirms this first statement documents the test.
    from ge_api.services.dataset_reads import get_publication
    from ge_core.ports.identity import Principal, Role

    first = await _publication(
        session, name="duplicate-first", seed="duplicate-first", task_count=2
    )
    second = await _publication(
        session, name="duplicate-second", seed="duplicate-second", task_count=1
    )
    task = await _member(session, first, ordinal=0, seed="duplicate-first")
    await _scored_run(session, task, seed="duplicate-run")
    member = await session.get(CanonicalDatasetTask, (first, 0))
    values = {
        column.name: getattr(member, column.name)
        for column in CanonicalDatasetTask.__table__.columns
    }
    session.add(
        CanonicalDatasetTask(
            **{
                **values,
                "ordinal": 1,
                "source_task_id": "second-slot",
                "harbor_name": "second-slot",
                "bundle_path": "tasks/second-slot",
            }
        )
    )
    session.add(CanonicalDatasetTask(**{**values, "dataset_id": second}))
    await session.flush()
    await session.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    for principal in (
        None,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        Principal(user_id="dev-admin", role=Role.ADMIN),
    ):
        listing = await list_publications(session, principal, limit=10, offset=0)
        assert listing.total == 2
        assert [row.scored_run_count for row in listing.rows] == [1, 1]
        for row in listing.rows:
            detail = await get_publication(
                session, principal, row.publication.dataset_id
            )
            assert (
                detail is not None and detail.scored_run_count == row.scored_run_count
            )


async def test_facet_count_aggregation_scales_with_benchmarks_not_member_tasks(
    session, users
):
    """Repeated controlled and legacy labels reach final counts once per benchmark."""
    from test_dataset_reads_api import _classify

    from ge_api.routers.datasets import dataset_facets
    from ge_api.services.dataset_facets import rebuild_benchmark_facets
    from ge_api.services.dataset_filters import PublicationFilters
    from ge_core.ports.identity import Principal, Role

    benchmark_count, controlled_count, legacy_count = 2, 32, 8
    for index in range(benchmark_count):
        seed = f"facet-work-{index}"
        dataset_id = await _publication(
            session,
            name=seed,
            seed=seed,
            task_count=controlled_count + legacy_count,
        )
        for ordinal in range(controlled_count + legacy_count):
            task = await _member(session, dataset_id, ordinal=ordinal, seed=seed)
            task.domain = "Finance & Accounting"
            task.category = "Research & Information Retrieval"
            if ordinal < controlled_count:
                await _classify(
                    session,
                    task,
                    domain="finance_accounting",
                    capability="research_information_retrieval",
                )
    await session.flush()
    await session.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(
        sa.text("ANALYZE tasks, canonical_dataset_tasks, task_taxonomy_assignments")
    )
    statements = []
    connection = await session.connection()

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        """Retain the route's real aggregation for an execution-work budget."""
        statements.append((statement, parameters))

    await drain_score_queue(session)
    await rebuild_benchmark_facets(session)
    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        for principal in (
            None,
            Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
            Principal(user_id="dev-admin", role=Role.ADMIN),
        ):
            result = await dataset_facets(principal, session, PublicationFilters())
            assert [(item.key, item.benchmark_count) for item in result.domains] == [
                ("finance_accounting", benchmark_count)
            ]
            assert [
                (item.key, item.benchmark_count) for item in result.capabilities
            ] == [("research_information_retrieval", benchmark_count)]
            assert result.categories == result.capabilities
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    sql, parameters = next(
        (sql, parameters)
        for sql, parameters in statements
        if "benchmark_facet_pairs" in sql
    )
    plan = (
        await connection.exec_driver_sql(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, parameters
        )
    ).scalar_one()[0]["Plan"]
    counts = [
        node
        for node in _plan_nodes(plan)
        if node["Node Type"] == "Aggregate"
        and any(
            "domain_key" in key or "capability_key" in key
            for key in node.get("Group Key", [])
        )
        and not any("dataset_id" in key for key in node.get("Group Key", []))
    ]
    assert len(counts) == 2, plan
    for node in counts:
        input_rows = sum(child["Actual Rows"] for child in node.get("Plans", []))
        assert input_rows <= benchmark_count * 2, input_rows


async def test_projection_orders_retry_roots_once_per_job(session, users):
    """A job's first finish is read once, not once per trial it holds."""
    from uuid import uuid4

    from test_custom_benchmark_rounds_api import _trial
    from test_score_projection import _family

    from ge_api.db.tables import Trial
    from ge_api.services.score_projection import project_family

    trial_count = 40
    _benchmark, task, group = await _family(session)
    job, first = await _trial(session, group, task, reward=1.0)
    await session.execute(
        sa.insert(Trial),
        [
            {
                "trial_id": uuid4(),
                "job_id": job.job_id,
                "trial_name": f"same-job-{index}",
                "task_id": task.task_id,
                "task_name": first.task_name,
                "agent_name": first.agent_name,
                "model_name": first.model_name,
                "model_provider": first.model_provider,
                "submitted_by": first.submitted_by,
                "credential_source": first.credential_source,
                "harbor_payload": {},
            }
            for index in range(trial_count - 1)
        ],
    )
    statements: list[tuple[str, Any]] = []
    connection = await session.connection()

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        """Retain the projector statements that order retry roots."""
        if "agent_retry_root_order" in statement:
            statements.append((statement, parameters))

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await project_family(session, task.org, task.name)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    assert statements
    for sql, parameters in statements:
        plan = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, parameters
            )
        ).scalar_one()[0]["Plan"]
        [order] = [
            node
            for node in _plan_nodes(plan)
            if node.get("Subplan Name") == "CTE agent_retry_root_order"
        ]
        produced = max(
            node["Actual Rows"] * node["Actual Loops"] for node in _plan_nodes(order)
        )
        assert produced <= 2 * trial_count, produced
