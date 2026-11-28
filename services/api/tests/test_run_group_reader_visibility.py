"""Trial access for group submitters using the single and batched evidence readers."""

import pytest
from test_custom_benchmark_rounds_api import OWNER, READ_SHARE, _benchmark, _group
from test_group_void_rerun import _shared_job

from ge_api.services.run_group_summaries import list_run_groups
from ge_api.services.run_groups import read_run_group, read_run_groups
from ge_api.testing import drain_group_asks, statement_log
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("batched", [False, True], ids=["single", "batch"])
async def test_submitter_only_reads_evidence_when_all_trials_are_readable(
    session, users, batched
):
    """The submitter gets their own evidence and cannot read a foreign private trial."""
    benchmark, tasks = await _benchmark(session, 1)
    groups = [await _group(session, benchmark, tasks) for _ in range(2)]
    trials = [
        (await _shared_job(session, group, tasks[0], rewards=(0.75,), voids=0))[1][0]
        for group in groups
    ]
    for trial in trials:
        trial.owner_only = True
    trials[1].submitted_by = READ_SHARE
    await session.flush()

    ids = [group.group_id for group in groups]
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    if batched:
        own, foreign = await read_run_groups(session, ids, owner)
    else:
        own, foreign = [
            await read_run_group(session, group_id, owner) for group_id in ids
        ]
    assert [own.group_id, foreign.group_id] == ids
    assert own.trial_data_visible is True
    assert own.attempts.scored_count == 1
    assert own.children
    assert all(child.outcomes is not None for child in own.children)
    assert foreign.trial_data_visible is False
    assert foreign.attempts.scored_count is None
    assert foreign.children
    assert all(child.outcomes is None for child in foreign.children)


@pytest.mark.parametrize("private_trials", [False, True], ids=["shared", "own-private"])
async def test_owner_page_statement_count_is_bounded(session, users, private_trials):
    """Reading a larger owner page issues the same number of statements."""
    benchmark, tasks = await _benchmark(session, 1)
    groups = [await _group(session, benchmark, tasks) for _ in range(4)]
    for group in groups:
        _, (trial,), _, _ = await _shared_job(
            session, group, tasks[0], rewards=(0.75,), voids=0
        )
        trial.owner_only = private_trials
    await session.flush()
    await drain_group_asks(session)

    ids = [group.group_id for group in groups]
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    page_counts = []
    batch_counts = []
    for size in (1, len(ids)):
        with statement_log(session) as page_sql:
            page, total = await list_run_groups(
                session,
                owner,
                dataset_id=None,
                custom_benchmark_id=benchmark.benchmark_id,
                limit=size,
                offset=0,
            )
        with statement_log(session) as batch_sql:
            batch = await read_run_groups(session, ids[:size], owner)

        assert total == len(ids)
        assert len(page) == size
        assert {read.group_id for read in page} <= set(ids)
        assert [read.group_id for read in batch] == ids[:size]
        assert all(
            read.trial_data_visible and read.attempts.scored_count == 1
            for read in [*page, *batch]
        )
        page_counts.append(len(page_sql))
        batch_counts.append(len(batch_sql))
    print(
        f"owner page SQL private={private_trials} size=1,4 "
        f"list={page_counts} batch={batch_counts}"
    )
    assert page_counts[0] == page_counts[1]
    assert batch_counts[0] == batch_counts[1]
