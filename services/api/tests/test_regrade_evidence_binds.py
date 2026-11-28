"""The Regrade preview's batched reads bind their ids as arrays at any size."""

from __future__ import annotations

from functools import partial
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_groups_api_support import USER
from test_run_groups_api_regrade import (  # noqa: F401  (stored_bundle is a fixture)
    _fail,
    _group,
    _keep_trial,
    _regrade,
    stored_bundle,
)

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobSubmission, RunGroup, Trial
from ge_api.services.regrade import RegradeRoot, resolve_regrade_roots
from ge_api.services.run_group_retries import _RegradeCandidate, _RegradeEvidence
from ge_core.ports.runner import RunStatus


async def test_regrade_evidence_reads_more_candidates_than_asyncpg_binds(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """Each batched evidence read binds its ids as one array, so more candidates than
    asyncpg's 32767 parameters still find the stored slot among them."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-evidence-binds", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    root = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    first = await _regrade(client, group_id, "regrade-evidence-binds-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    # The queued regrade's slot as the preview's query returns it, among unstored
    # regrades and source-only regrades past the bind limit.
    failed = partial(
        _RegradeCandidate,
        graded_in_place=False,
        purged_at=None,
        status=RunStatus.FAILED,
        terminal_status=RunStatus.FAILED,
        owner=USER,
    )
    stored = failed(
        trial=root,
        task=tasks[0],
        root_id=root.trial_id,
        source_id=None,
        provenance=None,
        slot_id=uuid4(),
    )
    many = 32_768
    regrades = [
        failed(
            trial=Trial(
                trial_id=uuid4(), job_id=uuid4(), task_id=uuid4(), harbor_payload={}
            ),
            task=None,
            root_id=uuid4(),
            source_id=None,
            provenance=None,
            slot_id=uuid4(),
        )
        for _ in range(many)
    ]
    proven = [{"outcome": "succeeded", "trial_id": str(uuid4())} for _ in range(many)]
    source_only = [
        failed(
            trial=Trial(
                trial_id=uuid4(), job_id=uuid4(), task_id=uuid4(), harbor_payload={}
            ),
            task=None,
            root_id=None,
            source_id=uuid4(),
            provenance=provenance,
            slot_id=uuid4(),
        )
        for provenance in proven
    ]

    group = await session.get(RunGroup, group_id)
    evidence = await _RegradeEvidence.read(
        session, group, [stored, *regrades, *source_only]
    )

    assert set(evidence.root_trials) == {root.trial_id}
    assert set(evidence.sources) == {jobs[0].job_id}
    assert evidence.active == {root.trial_id}
    # Only the stored version is one its owner can see.
    assert set(evidence.chosen) == {(USER, tasks[0].task_id)}


async def test_a_lineage_walk_binds_as_many_parameters_whatever_its_size(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """Each step of a lineage walk binds its ids as one array, so a walk from six
    trials binds no more parameters than a walk from two."""
    _, tasks, jobs = await _group(
        client, session, count=2, key="regrade-walk-binds", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    source = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    _fail(jobs[1], stage="grader", reason="grader_transport")
    root = await _keep_trial(session, jobs[1], tasks[1], tmp_path, bundle_storage)
    await session.flush()
    many = 3
    parents = [uuid4() for _ in range(many)]
    walked_jobs, own_jobs = (
        [uuid4() for _ in range(many)],
        [uuid4() for _ in range(many)],
    )
    walked, own = [uuid4() for _ in range(many)], [uuid4() for _ in range(many)]
    ids = sa.ARRAY(sa.Uuid)

    async def run(sql: str, **values: UUID | list[UUID]) -> None:
        """Run *sql* with each id, or id array, bound as one typed parameter."""
        await session.execute(
            sa.text(sql).bindparams(
                *(
                    sa.bindparam(
                        name, value, ids if isinstance(value, list) else sa.Uuid
                    )
                    for name, value in values.items()
                )
            )
        )

    # Copies of stored rows: each walked trial regrades its parent (a copy of the second
    # slot's trial), and each own trial is a source-only regrade that grades itself.
    await run(
        """
        INSERT INTO trials SELECT (jsonb_populate_record(NULL::trials, to_jsonb(r)
            || jsonb_build_object('trial_id', p, 'trial_name', p::text))).*
        FROM trials r, unnest(:parents) AS p WHERE r.trial_id = :trial
        """,
        parents=parents,
        trial=root.trial_id,
    )
    await run(
        """
        INSERT INTO job_submissions SELECT (jsonb_populate_record(
            NULL::job_submissions, to_jsonb(r)
            || jsonb_build_object('job_id', l.j, 'retry_of_trial_id', l.p))).*
        FROM job_submissions r, unnest(:jobs, :parents) AS l(j, p)
        WHERE r.job_id = :job
        """,
        jobs=walked_jobs,
        parents=parents,
        job=jobs[0].job_id,
    )
    await run(
        """
        INSERT INTO job_submissions SELECT (jsonb_populate_record(
            NULL::job_submissions, to_jsonb(r)
            || jsonb_build_object('job_id', j, 'source_agent_job_id', r.job_id))).*
        FROM job_submissions r, unnest(:jobs) AS j WHERE r.job_id = :job
        """,
        jobs=own_jobs,
        job=jobs[0].job_id,
    )
    await run(
        """
        INSERT INTO jobs SELECT (jsonb_populate_record(NULL::jobs, to_jsonb(r)
            || jsonb_build_object('job_id', j))).*
        FROM jobs r, unnest(:jobs) AS j WHERE r.job_id = :job
        """,
        jobs=walked_jobs + own_jobs,
        job=jobs[0].job_id,
    )
    await run(
        """
        INSERT INTO trials SELECT (jsonb_populate_record(NULL::trials, to_jsonb(r)
            || jsonb_build_object('trial_id', l.t, 'job_id', l.j,
                                  'trial_name', l.t::text))).*
        FROM trials r, unnest(:trials, :jobs) AS l(t, j) WHERE r.trial_id = :trial
        """,
        trials=walked + own,
        jobs=walked_jobs + own_jobs,
        trial=source.trial_id,
    )
    await run(
        """
        UPDATE job_submissions s SET retry_of_trial_id = l.t
        FROM unnest(:trials, :jobs) AS l(t, j) WHERE s.job_id = l.j
        """,
        trials=own,
        jobs=own_jobs,
    )
    trials = list(
        await session.scalars(
            sa.select(Trial).where(Trial.trial_id == sa.any_(uuid_array(walked + own)))
        )
    )

    by_id = {trial.trial_id: trial for trial in trials}
    connection = await session.connection()

    async def walk(
        starts: list[Trial],
    ) -> tuple[dict[UUID, RegradeRoot], list[tuple[str, int]]]:
        """Walk *starts*, with the table and parameter count of each read."""
        bound: list[tuple[str, int]] = []

        def count(
            _conn: object, _cursor: object, sql: str, values: tuple, *_: object
        ) -> None:
            """Record each read of trials or jobs; SQLAlchemy's eager relationship loads
            bind their keys 500 at a time, so they stay under the limit at any size."""
            head = sql.lstrip().split(".", 1)[0]
            if head in ("SELECT job_submissions", "SELECT trials"):
                bound.append((head.split()[1], len(values)))

        sa.event.listen(connection.sync_connection, "before_cursor_execute", count)
        try:
            return await resolve_regrade_roots(session, starts), bound
        finally:
            sa.event.remove(connection.sync_connection, "before_cursor_execute", count)

    _, small = await walk([by_id[walked[0]], by_id[own[0]]])
    resolved, large = await walk(trials)

    # An expanding IN binds one parameter per id, so the larger walk would bind more.
    assert {table for table, _ in small} == {"job_submissions", "trials"}
    assert large == small
    assert {
        trial_id: (root.trial.trial_id, root.source_agent_job_id, root.cyclic)
        for trial_id, root in resolved.items()
    } == {
        **{t: (p, None, False) for t, p in zip(walked, parents, strict=True)},
        **{t: (t, jobs[0].job_id, False) for t in own},
    }
    assert all(root.source_failure is None for root in resolved.values())


async def test_regrade_evidence_counts_each_records_job_once(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """The lineage walk counts a slot root's job and a plain run's own job, and the
    evidence takes both counts from it instead of reading them again."""
    group_id, tasks, jobs = await _group(
        client, session, count=2, key="regrade-count-once", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    root = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    _fail(jobs[1], stage="grader", reason="grader_transport")
    own = await _keep_trial(session, jobs[1], tasks[1], tmp_path, bundle_storage)
    await session.flush()
    failed = partial(
        _RegradeCandidate,
        graded_in_place=False,
        purged_at=None,
        status=RunStatus.FAILED,
        terminal_status=RunStatus.FAILED,
        owner=USER,
        source_id=None,
        provenance=None,
    )
    slot = failed(trial=root, task=tasks[0], root_id=root.trial_id, slot_id=uuid4())
    plain = failed(trial=own, task=tasks[1], root_id=None, slot_id=uuid4())
    group = await session.get(RunGroup, group_id)
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many) -> None:
        """Keep each statement the evidence read sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        evidence = await _RegradeEvidence.read(session, group, [slot, plain])
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert evidence.trial_counts == {root.job_id: 1, own.job_id: 1}
    # `source_job_trial_counts` counts each job's trials grouped by job.
    assert sum("GROUP BY trials.job_id" in statement for statement in statements) == 1


async def test_regrade_evidence_counts_a_source_only_regrades_jobs_once(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,  # noqa: F811
    bundle_storage,
) -> None:
    """A source-only regrade's walk counts its own job and its source job, and the
    evidence takes both counts from it instead of reading the source job again."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-source-count-once", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    first = await _regrade(client, group_id, "regrade-source-count-once-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    assert replacement is not None
    assert replacement.source_agent_job_id == jobs[0].job_id
    _fail(replacement, stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    own = await _keep_trial(session, replacement, tasks[0], tmp_path, bundle_storage)
    await session.flush()
    candidate = _RegradeCandidate(
        trial=own,
        task=tasks[0],
        root_id=None,
        graded_in_place=False,
        purged_at=None,
        status=RunStatus.FAILED,
        terminal_status=RunStatus.FAILED,
        owner=USER,
        source_id=jobs[0].job_id,
        provenance=None,
        slot_id=uuid4(),
    )
    group = await session.get(RunGroup, group_id)
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many) -> None:
        """Keep each statement the evidence read sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        evidence = await _RegradeEvidence.read(session, group, [candidate])
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert evidence.trial_counts == {jobs[0].job_id: 1, replacement.job_id: 1}
    # `source_job_trial_counts` counts each job's trials grouped by job.
    assert sum("GROUP BY trials.job_id" in statement for statement in statements) == 1
