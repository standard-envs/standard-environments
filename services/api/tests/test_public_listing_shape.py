"""How a public listing's stored shape and `SOURCED` digests lead the control worker's
start to ask its pass, and what that pass records (moved from test_public_analysis)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from test_public_analysis import DOMAINS, _going_run, _labelled, _pass, _startup
from test_public_benchmarks import _listed, _parts, _refresh

from ge_api.db.tables import PublicBenchmarkPart, TaskTaxonomyAssignment
from ge_api.services import analyze_stats, public_benchmarks
from ge_api.services.public_benchmarks import ANALYSIS, LEADERBOARD, MEASURES
from ge_core.ports.runner import RunStatus


async def _retag(session, task, term: str) -> None:
    """Move *task*'s domain label to *term*, which moves the analysis part's source."""
    await session.execute(
        sa.update(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == task.task_id,
            TaskTaxonomyAssignment.axis == "domain",
        )
        .values(term_key=term)
    )


async def test_a_listing_on_an_older_shape_is_asked_once_and_gains_the_new_fields(
    session, users, monkeypatch
):
    """A listing stored before the per-round token split is asked once at start-up; its
    pass adds the fields with the page digest unchanged, and then nothing is asked."""
    added = (
        "input_tokens_per_round",
        "cached_tokens_per_round",
        "output_tokens_per_round",
    )
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    board = (await _parts(session, listing))[LEADERBOARD]
    for row in board["rows"]:
        for field in added:
            del row[field]
    await session.execute(
        sa.update(PublicBenchmarkPart)
        .where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part == LEADERBOARD,
        )
        .values(content=board, digest=public_benchmarks._digest(board))
    )
    # A listing's digests as every pass wrote them before the shape key existed.
    listing.source_digests = {
        part: source
        for part, source in listing.source_digests.items()
        if part != public_benchmarks.SHAPE
    }
    page = listing.source_digests[LEADERBOARD]
    await session.flush()
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    await _pass(session, listing, benchmark)
    rows = (await _parts(session, listing))[LEADERBOARD]["rows"]
    assert rows and all(set(added) <= set(row) for row in rows)
    assert listing.source_digests[LEADERBOARD] == page
    assert await _startup(session, monkeypatch) == set()
    assert await _refresh(session, listing) == 0


async def test_a_listing_on_an_older_shape_mid_run_rebuilds_its_analysis_then_holds_it(
    session, users, monkeypatch
):
    """Mid-run, an older-shape listing's pass builds its analysis from the scores so far
    and records the shape; a later change then holds the part until the run ends."""
    listing, benchmark, tasks = await _labelled(session)
    await _pass(session, listing, benchmark)
    built = await _parts(session, listing)
    going = await _going_run(session, benchmark, tasks[0])
    await _retag(session, tasks[0], DOMAINS[3])
    listing.source_digests = {
        part: source
        for part, source in listing.source_digests.items()
        if part != public_benchmarks.SHAPE
    }
    await session.flush()
    await _pass(session, listing, benchmark)
    rebuilt, kept = await _parts(session, listing), listing.source_digests[ANALYSIS]
    assert rebuilt[ANALYSIS] != built[ANALYSIS]
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert await _startup(session, monkeypatch) == set()
    assert await _refresh(session, listing) == 0
    await _retag(session, tasks[0], DOMAINS[2])
    await _pass(session, listing, benchmark)
    assert (await _parts(session, listing))[ANALYSIS] == rebuilt[ANALYSIS]
    assert listing.source_digests[ANALYSIS] == kept
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await _pass(session, listing, benchmark)
    assert (await _parts(session, listing))[ANALYSIS] != rebuilt[ANALYSIS]


@pytest.mark.parametrize(
    ("dropped", "stored"),
    [(LEADERBOARD, None), (public_benchmarks.SHAPE, None), (None, "older-shape")],
)
async def test_only_the_control_start_asks_an_owed_listing_pass(
    session, users, monkeypatch, dropped, stored
):
    """A listing missing a `SOURCED` digest or the shape, or on an older shape, is asked
    by the control worker's start alone; once its pass records them, nothing is."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    digests = {k: v for k, v in listing.source_digests.items() if k != dropped}
    if stored:
        digests[public_benchmarks.SHAPE] = stored
    listing.source_digests = digests
    await session.flush()
    step = analyze_stats.backfill_board_sections
    assert await _startup(session, monkeypatch, step) == set()
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    await _pass(session, listing, benchmark)
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert LEADERBOARD in listing.source_digests
    assert await _startup(session, monkeypatch) == set()


async def test_a_listing_on_the_current_shape_is_never_asked(
    session, users, monkeypatch
):
    """A pass records the current shape, so a start-up after it asks no pass."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    assert listing.source_digests[public_benchmarks.SHAPE]
    assert await _startup(session, monkeypatch) == set()


async def test_an_unchanged_analysis_on_an_older_shape_is_rebuilt_mid_run(
    session, users
):
    """A shape change alone rebuilds a built analysis while a run goes on, so a field a
    deployment added is stored at once and the shape is recorded."""
    listing, benchmark, tasks = await _labelled(session)
    going = await _going_run(session, benchmark, tasks[0])
    await _pass(session, listing, benchmark)
    built, kept = await _parts(session, listing), listing.source_digests[ANALYSIS]
    assert await _refresh(session, listing) == 0
    dropped = next(iter(built[ANALYSIS]))
    older = {key: value for key, value in built[ANALYSIS].items() if key != dropped}
    await session.execute(
        sa.update(PublicBenchmarkPart)
        .where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part == ANALYSIS,
        )
        .values(content=older, digest="older-shape")
    )
    listing.source_digests = {
        **listing.source_digests,
        public_benchmarks.SHAPE: "older-shape",
    }
    await session.flush()
    await _pass(session, listing, benchmark)
    assert dropped in (await _parts(session, listing))[ANALYSIS]
    assert listing.source_digests[ANALYSIS] == kept
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert going.status == RunStatus.RUNNING


async def test_a_listing_with_no_analysis_part_builds_mid_run_on_an_older_shape(
    session, users
):
    """With no stored analysis there is nothing to hold: mid-run, an older-shape pass
    builds the first part from the scores so far and records the shape."""
    listing, benchmark, tasks = await _labelled(session)
    await _going_run(session, benchmark, tasks[0])
    listing.source_digests = {public_benchmarks.SHAPE: "older-shape"}
    await session.flush()
    await _pass(session, listing, benchmark)
    assert ANALYSIS in await _parts(session, listing)
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )


async def test_an_absent_analysis_and_no_measures_on_an_older_shape_record_it_mid_run(
    session, users
):
    """With only the `none:` analysis marker and no `measures` part stored, nothing is
    held: mid-run, an older-shape pass builds the parts and records the shape."""
    listing, benchmark, tasks, _ = await _listed(session)
    going = await _going_run(session, benchmark, tasks[0])
    listing.source_digests = {public_benchmarks.SHAPE: "older-shape"}
    await session.flush()
    await _pass(session, listing, benchmark)
    parts = await _parts(session, listing)
    assert ANALYSIS not in parts
    assert listing.source_digests[ANALYSIS].startswith(public_benchmarks._ABSENT)
    assert MEASURES in parts
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert going.status == RunStatus.RUNNING


async def test_an_older_shape_measures_part_and_its_task_parts_rebuild_mid_run(
    session, users
):
    """The `none:` marker is kept; the built `measures` part and a task part, stored
    under an older shape, are rebuilt mid-run and the shape is recorded."""
    listing, benchmark, tasks, _ = await _listed(session)
    going = await _going_run(session, benchmark, tasks[0])
    await _pass(session, listing, benchmark)
    absent = listing.source_digests[ANALYSIS]
    assert absent.startswith(public_benchmarks._ABSENT)
    built = await _parts(session, listing)
    task_part = f"{public_benchmarks.BYTASK}:{next(iter(public_benchmarks.MEASURED))}"
    for name in (MEASURES, task_part):
        older = {k: v for k, v in built[name].items() if k != next(iter(built[name]))}
        await session.execute(
            sa.update(PublicBenchmarkPart)
            .where(
                PublicBenchmarkPart.listing_id == listing.listing_id,
                PublicBenchmarkPart.part == name,
            )
            .values(content=older, digest="older-shape")
        )
    listing.source_digests = {
        **listing.source_digests,
        public_benchmarks.SHAPE: "older-shape",
    }
    await session.flush()
    await _pass(session, listing, benchmark)
    parts = await _parts(session, listing)
    assert ANALYSIS not in parts
    assert listing.source_digests[ANALYSIS] == absent
    assert (parts[MEASURES], parts[task_part]) == (built[MEASURES], built[task_part])
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert going.status == RunStatus.RUNNING
