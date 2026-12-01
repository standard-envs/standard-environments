"""The public `bytask:<measure>:<n>` parts hold each carried measure's mean per member
task and model group, behind the page's By task card, over the stranger's pool only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from public_analysis_support import (
    MODELS,
    _going_run,
    _labelled,
    _pass,
    _signed_out_page,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_public_benchmarks import (
    _expire,
    _listed,
    _parts,
    _refresh,
    _second_run,
    _users,
)

from ge_api.db.tables import CustomBenchmarkTask, PublicBenchmark, PublicBenchmarkPart
from ge_api.services import analyze_stats, public_benchmarks
from ge_api.services.analyze_stats import BoardSource, _document, _group_windows
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.public_benchmarks import MEASURED, MEASURES, refresh_listing
from ge_api.services.public_benchmarks import STRANGER as PUBLIC_VIEWER
from ge_api.services.run_visibility import counted_trials
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _stranger_document(session, listing, benchmark):
    """The app's board document built over the stranger's own leaderboard rows."""
    items = await public_benchmarks._stranger_items(session, listing)
    source = BoardSource(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, PUBLIC_VIEWER),
        runs=True,
        counted=counted_trials(PUBLIC_VIEWER),
    )
    _, _, document, _ = await _document(
        session,
        source,
        [row for row in items if row.completed_rounds],
        [row for row in items if not row.completed_rounds],
        {"id": str(listing.settings_id), "kind": "model"},
        await _group_windows(session, listing.settings_id),
    )
    return document


@contextmanager
def _executed(session) -> Iterator[list[str]]:
    """Every SQL text run on the test's shared connection inside the block."""
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        """Keep the statement's text."""
        seen.append(statement)

    target = session.bind.sync_connection
    sa.event.listen(target, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa.event.remove(target, "before_cursor_execute", record)


async def _measured(session, listing, benchmark):
    """`public_measures` over the stranger's rows, with the statements it ran."""
    items = await public_benchmarks._stranger_items(session, listing)
    with _executed(session) as seen:
        found = await analyze_stats.public_measures(
            session,
            benchmark,
            listing.settings_id,
            PUBLIC_VIEWER,
            items,
            public_benchmarks.MEASURED,
        )
    return found, seen


def _unstored(monkeypatch) -> None:
    """Leave `public_measures` no stored board to copy, so it reads keyed."""

    async def unstored(*args, **kwargs):
        """No stored board to copy."""
        return None

    monkeypatch.setattr(analyze_stats, "_stored_measures", unstored)


def _rounded(value):
    """A mean as the part stores it."""
    return None if value is None else round(value, 4)


def _bytask(parts: dict) -> dict:
    """Join each measure's numbered parts as the public reader does."""
    prefix = f"{public_benchmarks.BYTASK}:"
    grouped = {}
    for name, part in parts.items():
        if name.startswith(prefix):
            measure, number = name.removeprefix(prefix).rsplit(":", 1)
            grouped.setdefault(measure, {})[int(number)] = part
    joined = {}
    for measure, chunks in grouped.items():
        assert sorted(chunks) == list(range(len(chunks)))
        groups = chunks[0]["groups"]
        assert all(chunk["groups"] == groups for chunk in chunks.values())
        joined[measure] = {
            "groups": groups,
            "tasks": [
                task for number in sorted(chunks) for task in chunks[number]["tasks"]
            ],
        }
    return joined


def _figures(part: dict) -> dict[tuple[str, str, str], tuple]:
    """Each (org, name, group key)'s mean and trial count, whatever the part's order."""
    return {
        (task["org"], task["name"], group): (mean, n)
        for task in part["tasks"]
        for group, mean, n in zip(part["groups"], task["means"], task["n"], strict=True)
    }


async def test_each_carried_measure_has_a_part_of_the_strangers_task_means(
    session, users
):
    """One part per `MEASURED` key; each task's mean and trial count per group are the
    cells of `_document` over the stranger's rows, under the rows' public keys."""
    listing, benchmark, tasks = await _labelled(session)
    await _second_run(session, benchmark, tasks[:20], by=STRANGER, reward=0.3)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    bytask = _bytask(parts)
    assert set(bytask) == set(MEASURED)
    document = await _stranger_document(session, listing, benchmark)
    keys = [c["key"] for c in document["configurations"]]
    public = dict(zip(keys, [r["group"] for r in parts[MEASURES]["rows"]], strict=True))
    for key in MEASURED:
        part = bytask[key]
        assert part["groups"] == list(public.values())
        found = _figures(part)
        want = {
            (*c["task"].split("/", 1), public[c["config"]]): (
                _rounded(c["mean"]),
                c["n"],
            )
            for c in document["cells"]
            if c["key"] == key
        }
        assert {k: v for k, v in found.items() if v != (None, 0)} == want
    assert len(bytask["reward"]["tasks"]) == len(tasks)


async def test_a_task_a_group_never_ran_is_null_on_no_trial(session, users):
    """model-b never ran the first task: its entry there is null on 0, never 0."""
    listing, _, tasks = await _labelled(session, unrun={"model-b": (0,)})
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    group = {r["model"]: r["group"] for r in parts[MEASURES]["rows"]}
    found = _figures(_bytask(parts)["reward"])
    first = (tasks[0].org, tasks[0].name)
    assert found[(*first, group["model-b"])] == (None, 0)
    assert found[(*first, group["model-a"])][1] > 0


async def test_a_task_no_group_ran_is_left_out(session, users):
    """A member task with no cell in any group has no entry, so no all-null row."""
    unrun = {model: (0,) for model in MODELS}
    listing, _, tasks = await _labelled(session, unrun=unrun)
    await _refresh(session, listing)
    part = _bytask(await _parts(session, listing))["reward"]
    named = {(task["org"], task["name"]) for task in part["tasks"]}
    assert (tasks[0].org, tasks[0].name) not in named
    assert len(named) == len(tasks) - 1


async def test_reordered_tasks_and_groups_keep_each_figure_under_its_own(
    session, users, monkeypatch
):
    """Reversing the members' saved order and the rows' order moves no figure from its
    task and group: a part names both, so a visitor's older parts cannot misplace it."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    stored = _bytask(await _parts(session, listing))
    before = {k: _figures(v) for k, v in stored.items()}
    ids = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    await set_member_order(session, admin, benchmark.benchmark_id, ids[::-1], ids)
    _expire(session, CustomBenchmarkTask)
    real = public_benchmarks._stranger_items

    async def reversed_rows(*args, **kwargs):
        """The stranger's rows in the opposite order."""
        return list(reversed(await real(*args, **kwargs)))

    monkeypatch.setattr(public_benchmarks, "_stranger_items", reversed_rows)
    # An order change moves no source digest, so forget it to rebuild the parts.
    listing.source_digests = {
        k: v for k, v in listing.source_digests.items() if k != MEASURES
    }
    await session.flush()
    await _refresh(session, listing)
    parts = _bytask(await _parts(session, listing))
    assert parts["reward"]["groups"] == list(reversed(stored["reward"]["groups"]))
    assert {k: _figures(v) for k, v in parts.items()} == before


async def test_the_parts_name_no_run_and_no_account(session, users):
    """Task names, means, counts and public group keys only: no id or submitter."""
    listing, benchmark, tasks = await _labelled(session)
    group, jobs = await _second_run(session, benchmark, tasks, by=STRANGER)
    await _refresh(session, listing)
    parts = _bytask(await _parts(session, listing))
    entries = [entry for part in parts.values() for entry in part["tasks"]]
    assert {frozenset(entry) for entry in entries} == {
        frozenset({"org", "name", "means", "n"})
    }
    # A task's org and name are what the `tasks` part publishes; the org is the owner's.
    for entry in entries:
        del entry["org"], entry["name"]
    text = json.dumps(parts)
    private = [
        STRANGER,
        OWNER,
        benchmark.name,
        str(benchmark.benchmark_id),
        str(listing.settings_id),
        str(group.group_id),
        *(str(job.job_id) for job, _ in jobs),
        *(str(trial.trial_id) for _, trial in jobs),
        *(str(task.task_id) for task in tasks),
        *(task.digest for task in tasks),
        *(task.name for task in tasks),
        *(task.title for task in tasks),
    ]
    assert [value for value in private if value in text] == []


async def test_an_owner_only_run_moves_no_task_mean(session, users):
    """The owner's own hidden run counts for no mean or count of any task."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before = _bytask(await _parts(session, listing))
    group, jobs = await _second_run(session, benchmark, tasks, by=OWNER, reward=0.0)
    group.owner_only = True
    for job, trial in jobs:
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
    await session.flush()
    await _refresh(session, listing)
    assert _bytask(await _parts(session, listing)) == before


async def test_the_copy_and_the_keyed_read_give_the_same_cells(
    session, users, monkeypatch
):
    """A settled board counting the stranger's trials gives the same cells as the keyed
    read, so the per-task parts are the same on either path."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    copied, _ = await _measured(session, listing, benchmark)
    _unstored(monkeypatch)
    read, _ = await _measured(session, listing, benchmark)
    members = await public_benchmarks._members(session, listing.benchmark_id)
    built = [
        public_benchmarks._by_task(found[4], found[2], found[3], members)
        for found in (copied, read)
    ]
    assert built[0] == built[1]
    assert built[0][f"{public_benchmarks.BYTASK}:reward:0"].tasks


async def test_a_held_measures_part_holds_every_task_part(session, users, monkeypatch):
    """Mid-run the per-task parts wait with `measures`; the run's end rebuilds them."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 10)
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    stored = await _parts(session, listing)
    before = _bytask(stored)
    before_chunks = {
        name: value for name, value in stored.items() if name.startswith("bytask:")
    }
    assert "bytask:reward:3" in before_chunks
    going = await _going_run(session, benchmark, tasks[0])
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await _refresh(session, listing)
    held = await _parts(session, listing)
    assert _bytask(held) == before
    assert {
        name: value for name, value in held.items() if name.startswith("bytask:")
    } == before_chunks
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await _refresh(session, listing)
    assert _bytask(await _parts(session, listing)) != before
    assert await refresh_listing(session, listing) == 0


async def test_groups_with_no_cells_still_get_every_task_part_empty(
    session, users, monkeypatch
):
    """A page asks `bytask` only once `measures` is stored, so each `MEASURED` key's
    part is stored with it even when no group has a cell: empty, never absent."""
    listing, *_ = await _labelled(session)
    real = public_benchmarks.public_measures

    async def no_cells(*args, **kwargs):
        """The read with every cell gone."""
        return (*(await real(*args, **kwargs))[:4], [])

    monkeypatch.setattr(public_benchmarks, "public_measures", no_cells)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert MEASURES in parts
    bytask = _bytask(parts)
    assert set(bytask) == set(MEASURED)
    assert all(part["tasks"] == [] and part["groups"] for part in bytask.values())


async def test_measures_and_its_task_parts_are_dropped_together(
    session, users, monkeypatch
):
    """With no row a stranger counts, the pass drops `measures` and every task part."""
    listing, *_ = await _labelled(session)
    await _refresh(session, listing)
    assert set(_bytask(await _parts(session, listing))) == set(MEASURED)

    async def no_rows(*args, **kwargs):
        """No row a stranger counts."""
        return []

    monkeypatch.setattr(public_benchmarks, "_stranger_items", no_rows)
    listing.source_digests = {
        k: v for k, v in listing.source_digests.items() if k != MEASURES
    }
    await session.flush()
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert MEASURES not in parts
    assert _bytask(parts) == {}


async def test_a_measures_part_missing_a_task_part_is_rebuilt_even_mid_run(
    session, users
):
    """A stored `measures` without all its task parts is never held: the pass writes
    them during a run, so a page never sees one without the other."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    await session.execute(
        sa.delete(PublicBenchmarkPart).where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part == f"{public_benchmarks.BYTASK}:reward:0",
        )
    )
    await _going_run(session, benchmark, tasks[0])
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert MEASURES in parts
    assert set(_bytask(parts)) == set(MEASURED)


async def test_the_signed_out_page_leaves_the_task_parts_for_their_own_query(
    session, users
):
    """`publicBenchmark.page` returns `measures` and no per-task part, which the page
    asks one measure at a time once See more opens."""
    listing, *_ = await _labelled(session)
    await _refresh(session, listing)
    page = await _signed_out_page(session, listing)
    assert MEASURES in page
    assert _bytask(page) == {}
    assert set(_bytask(await _parts(session, listing))) == set(MEASURED)


async def test_large_by_task_parts_round_trip_in_chunks(session, users, monkeypatch):
    """A board larger than one public chunk keeps every task exactly once."""
    import public_analysis_support as support

    monkeypatch.setattr(support, "SIZES", (20, 20, 10, 3))
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    legacy = f"{public_benchmarks.BYTASK}:reward"
    names = sorted(name for name in parts if name.startswith(f"{legacy}:"))
    assert names == [f"{legacy}:0", f"{legacy}:1"]
    assert legacy not in parts
    chunks = [parts[name] for name in names]
    assert all(len(part["tasks"]) <= public_benchmarks.CHUNK for part in chunks)
    assert chunks[0]["groups"] == chunks[1]["groups"]
    actual = [(task["org"], task["name"]) for part in chunks for task in part["tasks"]]
    assert actual == sorted((task.org, task.name) for task in tasks)
    assert len(actual) == len(set(actual)) == len(tasks)
    document = await _stranger_document(session, listing, benchmark)
    keys = [config["key"] for config in document["configurations"]]
    groups = [row["group"] for row in parts[MEASURES]["rows"]]
    public = dict(zip(keys, groups, strict=True))
    want = {
        (*cell["task"].split("/", 1), public[cell["config"]]): (
            _rounded(cell["mean"]),
            cell["n"],
        )
        for cell in document["cells"]
        if cell["key"] == "reward"
    }
    figures = _figures(_bytask(parts)["reward"])
    assert {key: value for key, value in figures.items() if value != (None, 0)} == want


async def test_a_missing_last_chunk_is_rebuilt_even_mid_run(
    session, users, monkeypatch
):
    """A lost final chunk is not mistaken for a complete, shorter measure."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 10)
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before = await _parts(session, listing)
    missing = "bytask:reward:3"
    assert missing in before
    await session.execute(
        sa.delete(PublicBenchmarkPart).where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part == missing,
        )
    )
    await _going_run(session, benchmark, tasks[0])
    await _refresh(session, listing)
    assert (await _parts(session, listing))[missing] == before[missing]


async def test_legacy_upgrade_and_shrink_are_atomic_for_readers(
    isolated_engine, monkeypatch
):
    """Readers see the complete legacy or chunked set across each committed change."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 1)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        listing, benchmark, tasks, _ = await _listed(seed)
        await _refresh(seed, listing)
        legacy = _bytask(await _parts(seed, listing))
        await seed.execute(
            sa.delete(PublicBenchmarkPart).where(
                PublicBenchmarkPart.listing_id == listing.listing_id,
                PublicBenchmarkPart.part.like("bytask:%"),
            )
        )
        seed.add_all(
            PublicBenchmarkPart(
                listing_id=listing.listing_id,
                part=f"bytask:{key}",
                content=content,
                digest=public_benchmarks._digest(content),
            )
            for key, content in legacy.items()
        )
        listing.source_digests = {
            key: value
            for key, value in listing.source_digests.items()
            if not key.startswith("bytask:")
        } | {
            public_benchmarks.SHAPE: (
                "1b833750f44914ae49ce8a374a227113f84e7db852b693a84db8986266695295"
            )
        }
        await seed.commit()

    async with factory() as reader, factory() as writer:
        old = await _parts(reader, listing)
        assert {key for key in old if key.startswith("bytask:")} == {
            f"bytask:{key}" for key in MEASURED
        }
        current = await writer.get(PublicBenchmark, listing.listing_id)
        await _refresh(writer, current)
        before_commit = await _parts(reader, listing)
        assert {k: v for k, v in before_commit.items() if k.startswith("bytask:")} == {
            k: v for k, v in old.items() if k.startswith("bytask:")
        }
        await writer.commit()
        upgraded = await _parts(reader, listing)
        assert not any(f"bytask:{key}" in upgraded for key in MEASURED)
        assert _bytask(upgraded) == legacy
        assert "bytask:reward:1" in upgraded

        await writer.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkTask.task_id == tasks[1].task_id,
            )
        )
        await _refresh(writer, current)
        before_shrink = await _parts(reader, listing)
        assert {k: v for k, v in before_shrink.items() if k.startswith("bytask:")} == {
            k: v for k, v in upgraded.items() if k.startswith("bytask:")
        }
        await writer.commit()
        shrunk = await _parts(reader, listing)
        assert "bytask:reward:1" not in shrunk
        assert "bytask:reward" not in shrunk
        assert len(_bytask(shrunk)["reward"]["tasks"]) == 1
