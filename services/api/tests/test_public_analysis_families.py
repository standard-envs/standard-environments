"""Each term of a public listing's Analysis part names the tasks it counts, which the
page lights when that term's chip is picked."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from custom_benchmark_rounds_api_support import FINISHED, _group, _trial
from public_analysis_support import (
    CAPABILITIES,
    DOMAINS,
    SIZES,
    _going_run,
    _label,
    _labelled,
    _pass,
)
from test_public_benchmarks import _parts
from test_public_listing_shape import _retag

from ge_api.db.tables import CustomBenchmarkTask, Task
from ge_api.services.public_benchmarks import ANALYSIS
from ge_api.testing import drain_score_queue
from ge_core.ports.runner import RunStatus


def _domains_naming(analysis: dict, name: str) -> list[str]:
    """The domain terms whose `task_keys` name *name*."""
    return [s["key"] for s in analysis["domains"] if name in s["task_keys"]]


async def test_each_term_names_exactly_the_tasks_it_counts(session, users):
    """A term names, by `org/name`, every task its count counts and no other, so the
    page lights as many rows as the term's chip shows."""
    listing, benchmark, tasks = await _labelled(session)
    await _pass(session, listing, benchmark)
    analysis = (await _parts(session, listing))[ANALYSIS]
    plan = [(d, j % 2) for d, size in enumerate(SIZES) for j in range(size)]
    names = [f"{task.org}/{task.name}" for task in tasks]
    for axis, at, keys in (("domains", 0, DOMAINS), ("capabilities", 1, CAPABILITIES)):
        for sector in analysis[axis]:
            expected = {
                n
                for n, terms in zip(names, plan, strict=True)
                if keys[terms[at]] == sector["key"]
            }
            assert set(sector["task_keys"]) == expected
            assert len(sector["task_keys"]) == sector["tasks"]


async def test_a_family_scored_on_two_versions_is_named_once_under_the_newest(
    session, users
):
    """A family scored on two versions labelled apart is named once, under its newest
    version's term, so both of its task rows light under that one term."""
    listing, benchmark, tasks = await _labelled(session, newest=2)
    held = tasks[0]
    newer = Task(
        org=held.org,
        name=held.name,
        version=held.version + 1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=held.contributor_id,
        title=held.title,
    )
    session.add(newer)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=len(tasks),
            task_id=newer.task_id,
            task_digest=newer.digest,
        )
    )
    await _label(session, newer, DOMAINS[3], CAPABILITIES[1])
    group = await _group(session, benchmark, [newer])
    await _trial(session, group, newer, finished_at=FINISHED + timedelta(hours=2))
    await drain_score_queue(session)
    await _pass(session, listing, benchmark)
    analysis = (await _parts(session, listing))[ANALYSIS]
    name = f"{held.org}/{held.name}"
    assert _domains_naming(analysis, name) == [DOMAINS[3]]
    assert [s["task_keys"].count(name) for s in analysis["domains"]].count(1) == 1


async def test_a_held_part_names_a_relabelled_task_where_it_counts_it(session, users):
    """A task relabelled mid-run stays named under the term the held part counts it
    in, then moves with the count once the run ends."""
    listing, benchmark, tasks = await _labelled(session)
    await _pass(session, listing, benchmark)
    name = f"{tasks[0].org}/{tasks[0].name}"
    going = await _going_run(session, benchmark, tasks[0])
    await _retag(session, tasks[0], DOMAINS[3])
    await _pass(session, listing, benchmark)
    assert _domains_naming((await _parts(session, listing))[ANALYSIS], name) == [
        DOMAINS[0]
    ]
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await _pass(session, listing, benchmark)
    assert _domains_naming((await _parts(session, listing))[ANALYSIS], name) == [
        DOMAINS[3]
    ]
