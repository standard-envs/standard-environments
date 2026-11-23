"""The public `measures` part holds each model group's figures behind the app's Ranked,
Per round, Reward against cost and wall time cards, over the stranger's pool only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import sqlalchemy as sa
from public_analysis_support import (
    _going_run,
    _labelled,
    _pass,
    _second_round,
    _signed_out_page,
    _startup,
)
from test_analyze_board import _copied, _metric_rows
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _group, _trial
from test_public_benchmarks import _listed, _parts, _refresh, _second_run, _settle

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    PublicBenchmark,
    Trial,
)
from ge_api.services import analyze_cells, analyze_stats, public_benchmarks
from ge_api.services import analyze_queries as q
from ge_api.services.analyze_rebuild import LISTING
from ge_api.services.analyze_stats import BoardSource, _document, _group_windows
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.public_benchmarks import MEASURES, SHAPE, refresh_listing
from ge_api.services.public_benchmarks import STRANGER as PUBLIC_VIEWER
from ge_api.services.run_visibility import counted_trials
from ge_api.testing import drain_score_queue
from ge_core.ports.runner import RunStatus

#: Digests of the board's own queries as they read before keyed reads (origin/main at
#: e9551e5514): an unkeyed fill must stay byte for byte the same.
_BOARD_QUERIES = {
    "BASE": "c45651297e6995a65b41d92d3f309e638582bbd019561f24a9902231afe70892",
    "CELLS": "01d9d7d72df906476393926ceb53334a43a5e3fdcdb53a1930a80972e9718949",
    "CONFIGS": "aff0dc6ed71b4789fa1db3d10e82d479ce6e0148f79a3e2f4e78dcfe668e3cda",
    "DIMENSIONS": "678c875141e2a52ff64db1c37adc69b3ea288967cf0375af7acc26ce62f17dae",
    "FRONTIER": "ec5ba482c6f0b9aa4fc76cdfc01e1e0b47249a14b09299f3e64f478c21d4c604",
    "JUDGED": "86329d386cba50001294ce4da3e91aeca4668b5a095ba891d3e4c53add2b40bc",
    "METRIC_FIELD": "ae4e0797a2f5ff686b336aa66d8ce48f4671e6a2f3f36fdfe6f1ad3247cf8aa8",
    "OUTCOMES": "4f823f10d94f650f75739a6296dd64f0fd95f5775db68fca9ed0c901a0607e51",
    "PAIRS": "2029cf92270ea24f3fc1e47d9079f16dfd0ac3de34b9b7388f310944e172166c",
    "RECORDED": "399c169d9f9225a5f438215da9795b43de7b8eb9d9cab8c59144d2112419777a",
    "REPEATS": "5bdd1037282ba088cc5fc11011cc571a62005e53dfe8f3a33abd2d426845ba7f",
    "RETRIED": "f421c1c18a2fc75eaed520adaed2bd387fc95386d0627d17edc7bb59fd39b47b",
    "REWARD_CELLS": "bafa4ef843a4c14d192b69343c764cac4c3572413adc0d710c9ff376fe1f5f27",
    "TASKS": "aeb7cafd57141f7306c3ffd895b2c0a017891bdfb6f2b529b8681eea13c1ad02",
    "TASK_FIELD": "a165bb73c1c151ed4a496a234349bc3a8086c68127b109d838d567f95e154923",
    "TOOL_NAMES": "ea5ecfd5bae552a7f5b29300e8cb93d2fef69b18eb4d4abf674d0d9a312a24fe",
    "TRIALS": "7829cd0035770d71e9aa5c016d8c9a7fb1355a68f19d8701104cb0de18a3c26c",
}
# Cells read the counted trials from arrays, not the stored table (2026-11-23).
_STORED = "7a07a73305234f2e9600c3fbfc7a33938ab1e163a80b253ef93a166848f27cba"

#: The figures each carried measure keeps from its `configs` row, by the part's name:
#: the page draws bars only, so no interval or quartile is carried.
_FIELDS = {"value": "value", "tasks": "n", "median": "median"}


#: A measure no task recorded, less its key: null figures on no task, never 0.
_NONE = {name: None for name in _FIELDS} | {"tasks": 0}


def _rounded(value):
    """A figure as the part stores it, rounded so float noise moves no digest."""
    return None if value is None else round(value, 4)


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


def _measuring(monkeypatch) -> list[int]:
    """Count the refresh's calls to `public_measures`, its measure work."""
    calls: list[int] = []
    real = public_benchmarks.public_measures

    async def counted(*args, **kwargs):
        """Record the call, then do the measure work."""
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(public_benchmarks, "public_measures", counted)
    return calls


async def test_the_part_is_the_apps_configs_and_rounds_over_the_strangers_pool(
    session, users
):
    """The keyed read's part equals the board's unkeyed figures: each row carries
    `_document`'s `configs` row of every carried measure and its usage `rounds`."""
    listing, benchmark, tasks = await _labelled(session)
    for row in await _metric_rows(session, "model-a", "output_tokens"):
        session.add(_copied(row, "reasoning_tokens", 150))
    await session.flush()
    await _second_run(session, benchmark, tasks[:20], by=STRANGER, reward=0.3)
    await _settle(session)
    await _refresh(session, listing)
    document = await _stranger_document(session, listing, benchmark)
    part = (await _parts(session, listing))[MEASURES]
    keys = [c["key"] for c in document["configurations"]]
    assert len(keys) == len(part["rows"]) == 2
    for row, key in zip(part["rows"], keys, strict=True):
        found = {
            c["key"]: {
                "key": c["key"],
                **{name: _rounded(c[field]) for name, field in _FIELDS.items()},
            }
            for c in document["configs"]
            if c["config"] == key and c["key"] in public_benchmarks.MEASURED
        }
        assert {"reward", "input_tokens", "cost_usd"} <= found.keys()
        assert [m["key"] for m in row["measures"]] == list(public_benchmarks.MEASURED)
        for measure in row["measures"]:
            assert measure == found.get(measure["key"], _NONE | {"key": measure["key"]})
        rounds = [r for r in document["usage"]["rounds"] if r["config"] == key]
        assert row["rounds"] == [
            {"key": r["key"], "total": _rounded(r["total"]), "tasks": r["tasks"]}
            for r in rounds
        ]
    by_model = {row["model"]: row for row in part["rows"]}
    reasoning = {r["key"]: r for r in by_model["model-a"]["rounds"]}["reasoning_tokens"]
    assert reasoning["total"] == 150 * reasoning["tasks"]
    assert "reasoning_tokens" not in {r["key"] for r in by_model["model-b"]["rounds"]}


async def test_a_measure_a_group_never_recorded_is_null_with_no_tasks_never_0(
    session, users
):
    """model-b recorded no reasoning tokens: its entry is null on 0 tasks, model-a's
    is the median of its task means on every task it ran."""
    listing, _, tasks = await _labelled(session)
    for row in await _metric_rows(session, "model-a", "output_tokens"):
        session.add(_copied(row, "reasoning_tokens", 150))
    await session.flush()
    # The score drain that writes metric values marks their boards, as this does.
    await analyze_stats.mark_family_boards(session, {(t.org, t.name) for t in tasks})
    await _refresh(session, listing)
    rows = {r["model"]: r for r in (await _parts(session, listing))[MEASURES]["rows"]}
    found = {
        model: {m["key"]: m for m in row["measures"]} for model, row in rows.items()
    }
    assert found["model-b"]["reasoning_tokens"] == _NONE | {"key": "reasoning_tokens"}
    assert found["model-a"]["reasoning_tokens"]["value"] == 150
    assert found["model-a"]["reasoning_tokens"]["tasks"] == len(tasks)


async def test_a_signed_out_page_read_returns_the_part_once_and_a_second_pass_skips(
    session, users, monkeypatch
):
    """The page query a signed-out visitor runs returns the part; a second pass over
    the same source does no measure work and writes nothing."""
    listing, *_ = await _labelled(session)
    calls = _measuring(monkeypatch)
    await _refresh(session, listing)
    page = await _signed_out_page(session, listing)
    leaderboard = page["leaderboard"]["rows"]
    assert [
        {key: row[key] for key in ("model", "harness", "reasoning", "unfinished")}
        for row in page[MEASURES]["rows"]
    ] == [
        {key: row[key] for key in ("model", "harness", "reasoning", "unfinished")}
        for row in leaderboard
    ]
    assert [row["scored"] for row in page[MEASURES]["rows"]] == [
        row["covered_tasks"] for row in leaderboard
    ]
    assert len(calls) == 1
    assert await refresh_listing(session, listing) == 0
    assert len(calls) == 1


async def test_a_benchmark_under_the_sector_gate_still_gets_the_part(session, users):
    """The sector gate keeps `analysis` absent; the measures need no labels."""
    listing, *_ = await _listed(session)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert public_benchmarks.ANALYSIS not in parts
    assert [row["model"] for row in parts[MEASURES]["rows"]] == [
        row["model"] for row in parts["leaderboard"]["rows"]
    ]


async def test_the_part_names_no_task_no_run_and_no_account(session, users):
    """Figures, model names and group keys only: no task, id or submitter."""
    listing, benchmark, tasks = await _labelled(session)
    group, jobs = await _second_run(session, benchmark, tasks, by=STRANGER)
    await _refresh(session, listing)
    text = json.dumps((await _parts(session, listing))[MEASURES])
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


async def test_a_draft_revision_run_moves_no_measure(session, users):
    """A draft revision's trials count for no stranger, so its round moves no figure."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before = (await _parts(session, listing))[MEASURES]
    digest, jobs = await _second_round(session, benchmark, tasks, draft=True)
    revision = await session.scalar(
        sa.select(DraftRevision.revision_id).where(
            DraftRevision.harbor_digest == digest
        )
    )
    session.add(
        DraftRevisionRun(job_id=jobs[0][0].job_id, revision_id=revision, digest=digest)
    )
    await session.flush()
    await _refresh(session, listing)
    assert (await _parts(session, listing))[MEASURES] == before


async def test_an_owner_only_run_moves_no_measure(session, users):
    """The owner's own hidden run counts for no figure of the stranger's part."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before = (await _parts(session, listing))[MEASURES]
    group, jobs = await _second_run(session, benchmark, tasks, by=OWNER, reward=0.0)
    group.owner_only = True
    for job, trial in jobs:
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
    await session.flush()
    await _refresh(session, listing)
    assert (await _parts(session, listing))[MEASURES] == before


async def test_a_score_landing_mid_run_holds_the_part_until_the_run_ends(
    session, users, monkeypatch
):
    """While a run on a member is going, a pass keeps the part and its source; the
    run's end builds it once, and a pass after that does no measure work."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before, kept = (
        (await _parts(session, listing))[MEASURES],
        listing.source_digests[MEASURES],
    )
    going = await _going_run(session, benchmark, tasks[0])
    calls = _measuring(monkeypatch)
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await _refresh(session, listing)
    assert (await _parts(session, listing))[MEASURES] == before
    assert listing.source_digests[MEASURES] == kept
    assert calls == []
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await _refresh(session, listing)
    assert (await _parts(session, listing))[MEASURES] != before
    assert len(calls) == 1
    assert await refresh_listing(session, listing) == 0
    assert len(calls) == 1


async def test_a_listing_never_measured_builds_the_part_during_a_run(session, users):
    """The hold keeps a built part; a listing's first pass builds it whatever runs."""
    listing, benchmark, tasks = await _labelled(session)
    await _going_run(session, benchmark, tasks[0])
    await _refresh(session, listing)
    assert MEASURES in await _parts(session, listing)


async def test_a_listing_with_no_rows_stores_no_part_and_redoes_no_work(
    session, users, monkeypatch
):
    """With no row a stranger counts there is nothing to measure: the `none:` marker
    is kept, so a second pass does no measure work and writes nothing."""
    listing, _, _ = await _labelled(session)

    async def nothing(*args, **kwargs):
        """No leaderboard row a stranger counts."""
        return []

    monkeypatch.setattr(public_benchmarks, "_stranger_items", nothing)
    await _refresh(session, listing)
    assert MEASURES not in await _parts(session, listing)
    assert listing.source_digests[MEASURES].startswith(public_benchmarks._ABSENT)
    calls = _measuring(monkeypatch)
    assert await refresh_listing(session, listing) == 0
    assert calls == []


async def test_a_listing_stored_before_the_part_is_asked_one_pass_that_builds_it(
    session, users, monkeypatch
):
    """A listing a deployment finds with no `measures` digest is asked at the control
    worker's start; the asked pass builds the part and a second start asks nothing."""
    listing, benchmark, _ = await _labelled(session)
    await _refresh(session, listing)
    await session.execute(
        sa.update(PublicBenchmark)
        .where(PublicBenchmark.listing_id == listing.listing_id)
        .values(
            source_digests={
                k: v for k, v in listing.source_digests.items() if k != MEASURES
            }
        )
    )
    await session.execute(
        sa.delete(public_benchmarks.PublicBenchmarkPart).where(
            public_benchmarks.PublicBenchmarkPart.listing_id == listing.listing_id,
            public_benchmarks.PublicBenchmarkPart.part == MEASURES,
        )
    )
    await session.flush()
    await session.refresh(listing)
    assert await _startup(session, monkeypatch) == {(LISTING, benchmark.benchmark_id)}
    await drain_score_queue(session)
    await _pass(session, listing, benchmark)
    assert MEASURES in await _parts(session, listing)
    assert SHAPE in listing.source_digests
    assert await _startup(session, monkeypatch) == set()


def test_the_boards_own_queries_read_byte_for_byte_as_before():
    """Keyed reads are opt-in: every query the board runs unkeyed is unchanged."""
    found = {
        name: hashlib.sha256(getattr(q, name).encode()).hexdigest()
        for name in _BOARD_QUERIES
    }
    assert found == _BOARD_QUERIES
    assert hashlib.sha256(analyze_cells.STORED.encode()).hexdigest() == _STORED
    assert "{ONLY_" not in q.BASE + q.KEYED_BASE
    assert ":keys" in q.KEYED_MEASURES


def test_a_public_key_is_a_digest_and_no_prefix_of_the_id():
    """A published key is `config_keys`' rule over a sha256 of the same input, so it
    names no group id or configuration digest."""
    group, digest = uuid4().hex, hashlib.sha256(b"configuration").hexdigest()
    ids = [f"group:{group}", f"sha256:{digest}"]
    public, private = analyze_cells.public_keys(ids), analyze_cells.config_keys(ids)
    for found, tail in ((f"group:{group}", group), (f"sha256:{digest}", digest)):
        key = public[found]
        assert key == "c" + hashlib.sha256(tail.encode()).hexdigest()[: len(key) - 1]
        assert len(key) == 9
        assert not tail.startswith(key[1:])
        assert key != private[found]


async def test_a_rows_group_is_its_public_key_never_its_group_id(session, users):
    """Each row is shown under the public key of its saved model group, and the group's
    id and its config key's prefix appear nowhere in the part."""
    listing, benchmark, _ = await _labelled(session)
    await _refresh(session, listing)
    part = (await _parts(session, listing))[MEASURES]
    items = await public_benchmarks._stranger_items(session, listing)
    ids = [analyze_stats._row_id(row) for row in items]
    public = analyze_cells.public_keys(ids)
    assert [row["group"] for row in part["rows"]] == [public[i] for i in ids]
    text = json.dumps(part)
    for i in ids:
        tail = i.rpartition(":")[2]
        assert i.startswith("group:")
        assert tail[:8] not in text
        assert analyze_cells.config_keys(ids)[i] not in text


def test_the_carried_measures_are_stored_board_metrics():
    """Every measure the part carries is one the board stores, so none stays empty."""
    stored = {m.key for m in analyze_stats.STORED_METRICS} | {"reward"}
    assert set(public_benchmarks.MEASURED) <= stored


#: Text only the keyed read carries; asyncpg's compiled `$n` binds hide `:keys`, and
#: `RAW`'s `metric_key = ANY(...)` is in every board read.
_KEYED = "json_agg(a ORDER BY a.key, a.config)"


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


def _keyed(seen: list[str]) -> bool:
    """Whether the keyed read (`KEYED_MEASURES`) ran among these statements."""
    return any(_KEYED in statement for statement in seen)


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


async def _unbuilt_refresh(session, listing) -> int:
    """A pass after the drain projects the scores, before the marked boards rebuild:
    `_settle`'s drain rebuilds them, so no board would lag or stay marked."""
    await drain_score_queue(session, rebuild=False)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
    return await refresh_listing(session, listing)


async def test_a_settled_board_counting_the_same_trials_is_copied_with_no_read(
    session, users
):
    """After the owner's rebuild, a board counting exactly the stranger's trials gives
    the part, and the pass runs no keyed `CELLS` or `CONFIGS` statement."""
    listing, benchmark, _ = await _labelled(session)
    with _executed(session) as seen:
        await _pass(session, listing, benchmark)
    assert MEASURES in await _parts(session, listing)
    assert not _keyed(seen)


async def test_a_copied_part_equals_the_keyed_reads_part(session, users, monkeypatch):
    """On one fixture the copy and the keyed read build the same part byte for byte,
    the copy running no keyed statement."""
    listing, benchmark, tasks = await _labelled(session)
    for row in await _metric_rows(session, "model-a", "output_tokens"):
        session.add(_copied(row, "reasoning_tokens", 150))
    await session.flush()
    await analyze_stats.mark_family_boards(session, {(t.org, t.name) for t in tasks})
    await _pass(session, listing, benchmark)
    items = await public_benchmarks._stranger_items(session, listing)
    copied, seen = await _measured(session, listing, benchmark)
    assert not _keyed(seen)
    _unstored(monkeypatch)
    read, seen = await _measured(session, listing, benchmark)
    assert _keyed(seen)
    built = [public_benchmarks._measures(*found[:4], items) for found in (copied, read)]
    # Byte for byte, order included: a path change must move no digest.
    assert built[0].model_dump_json() == built[1].model_dump_json()
    (row,) = [r for r in built[0].rows if r.model == "model-a"]
    assert {m.key: m for m in row.measures}["reasoning_tokens"].value == 150


async def test_an_owner_only_trial_in_a_public_group_takes_the_keyed_read(
    session, users
):
    """The owner's board counts its owner-only trials, so the sets differ: the pass
    reads keyed, and those trials move no figure and no task count of the part."""
    listing, benchmark, tasks = await _labelled(session)
    with _executed(session) as seen:
        await _pass(session, listing, benchmark)
    assert not _keyed(seen)
    before = (await _parts(session, listing))[MEASURES]
    group, jobs = await _second_run(session, benchmark, tasks, by=OWNER, reward=0.0)
    group.owner_only = True
    for job, trial in jobs:
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
    await session.flush()
    with _executed(session) as seen:
        await _pass(session, listing, benchmark)
    assert _keyed(seen)
    assert (await _parts(session, listing))[MEASURES] == before


async def test_a_group_only_the_owner_sees_is_absent_either_way(
    session, users, monkeypatch
):
    """The owner's own group of a model no stranger sees is on the owner's board only:
    the copy drops its row, the keyed read never reads it, and neither part names it."""
    listing, benchmark, tasks = await _labelled(session)
    group = await _group(session, benchmark, tasks, submitted_by=OWNER)
    group.owner_only = True
    for task in tasks:
        job, trial = await _trial(session, group, task, model="model-c", reward=0.1)
        job.harbor_job_config = {**(job.harbor_job_config or {}), "owner_only": True}
        trial.owner_only = True
    await session.flush()
    await _pass(session, listing, benchmark)
    items = await public_benchmarks._stranger_items(session, listing)
    assert "model-c" not in {row.configuration.model_name for row in items}
    for read in (False, True):
        if read:
            _unstored(monkeypatch)
        (configs, rounds, keys, published, _), seen = await _measured(
            session, listing, benchmark
        )
        assert _keyed(seen) is read
        assert {c["config"] for c in configs} <= set(keys)
        assert {r["config"] for r in rounds} <= set(keys)
        part = public_benchmarks._measures(configs, rounds, keys, published, items)
        assert "model-c" not in {row.model for row in part.rows}


async def test_a_row_whose_trials_are_all_owner_only_takes_the_keyed_read(
    session, users
):
    """A stranger's row the owner's board counts owner-only trials for has unequal
    trial sets, so the pass reads keyed and the row carries no figure of theirs."""
    listing, benchmark, _ = await _labelled(session)
    for trial in await session.scalars(
        sa.select(Trial).where(Trial.model_name == "model-b")
    ):
        trial.owner_only = True
        job = await session.get(JobSubmission, trial.job_id)
        job.harbor_job_config = {**(job.harbor_job_config or {}), "owner_only": True}
    await session.flush()
    await _pass(session, listing, benchmark)
    items = await public_benchmarks._stranger_items(session, listing)
    (configs, rounds, keys, *_), seen = await _measured(session, listing, benchmark)
    assert _keyed(seen)
    hidden = {
        key
        for key, row in zip(keys, items, strict=True)
        if row.configuration.model_name == "model-b"
    }
    assert {c["config"] for c in configs} <= set(keys) - hidden
    assert {r["config"] for r in rounds} <= set(keys) - hidden


async def test_a_correction_the_leaderboard_page_never_shows_rebuilds_the_part(
    session, users
):
    """Reasoning tokens backfilled onto counted trials move no leaderboard figure; the
    board's rebuild still rebuilds the part, so it never keeps the old value."""
    listing, benchmark, tasks = await _labelled(session)
    await _pass(session, listing, benchmark)
    for row in await _metric_rows(session, "model-a", "output_tokens"):
        session.add(_copied(row, "reasoning_tokens", 150))
    await session.flush()
    await analyze_stats.mark_family_boards(session, {(t.org, t.name) for t in tasks})
    await _pass(session, listing, benchmark)
    rows = {r["model"]: r for r in (await _parts(session, listing))[MEASURES]["rows"]}
    found = {m["key"]: m for m in rows["model-a"]["measures"]}
    assert found["reasoning_tokens"]["value"] == 150


async def test_a_copy_and_a_keyed_read_of_fewer_keys_give_the_same_rounds(
    session, users, monkeypatch
):
    """Both paths sum rounds of the asked keys only, so a usage key the part does not
    carry is on neither path and the part never depends on which one ran."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    keys = [k for k in public_benchmarks.MEASURED if k != "cached_tokens"]
    items = await public_benchmarks._stranger_items(session, listing)
    found = []
    for read in (False, True):
        if read:
            _unstored(monkeypatch)
        with _executed(session) as seen:
            found.append(
                await analyze_stats.public_measures(
                    session, benchmark, listing.settings_id, PUBLIC_VIEWER, items, keys
                )
            )
        assert _keyed(seen) is read
    assert found[0][1] == found[1][1]
    assert "cached_tokens" not in {r["key"] for r in found[0][1]}


async def test_a_marked_board_counting_the_same_trials_takes_the_keyed_read(
    session, users
):
    """A rescore the board has not rebuilt for keeps every trial id and moves a value:
    its mark sends a pass that rebuilds the part to the keyed read, which counts it."""
    listing, benchmark, tasks = await _labelled(session)
    with _executed(session) as seen:
        await _pass(session, listing, benchmark)
    assert not _keyed(seen)
    for row in await _metric_rows(session, "model-a", "output_tokens"):
        session.add(_copied(row, "reasoning_tokens", 150))
    await session.flush()
    await analyze_stats.mark_family_boards(session, {(t.org, t.name) for t in tasks})
    # A pass that must rebuild the part while the mark stands, before any rebuild.
    listing.source_digests = {
        k: v for k, v in listing.source_digests.items() if k != MEASURES
    }
    await session.flush()
    with _executed(session) as seen:
        await _unbuilt_refresh(session, listing)
    assert _keyed(seen)
    rows = {r["model"]: r for r in (await _parts(session, listing))[MEASURES]["rows"]}
    found = {m["key"]: m for m in rows["model-a"]["measures"]}
    assert found["reasoning_tokens"]["value"] == 150


async def test_a_pass_building_both_sections_takes_the_selection_once(
    session, users, monkeypatch
):
    """`analysis` and `measures` read the same stranger selection, so a pass that builds
    both takes `page_selection` once and hands it to each."""
    listing, benchmark, _ = await _labelled(session)
    calls = []
    real = analyze_stats.page_selection

    async def counted(*args, **kwargs):
        """The selection, counted."""
        calls.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(analyze_stats, "page_selection", counted)
    monkeypatch.setattr(public_benchmarks, "page_selection", counted)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert {public_benchmarks.ANALYSIS, MEASURES} <= set(parts)
    assert len(calls) == 1


async def test_the_keyed_read_reads_the_trials_in_one_statement(
    session, users, monkeypatch
):
    """The keyed fallback's cells and configs come from one statement, so its trial
    and metric reads run once per rebuild."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    _unstored(monkeypatch)
    _, seen = await _measured(session, listing, benchmark)
    assert sum(_KEYED in statement for statement in seen) == 1


async def test_a_new_run_reaches_the_copied_part_through_the_rebuild(session, users):
    """A new run moves the leaderboard's source only with the board's rebuild, so the
    pass copies a board that already counts its trials; nothing lags it."""
    listing, benchmark, tasks = await _labelled(session)
    with _executed(session) as seen:
        await _pass(session, listing, benchmark)
    assert not _keyed(seen)
    before = (await _parts(session, listing))[MEASURES]
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await _unbuilt_refresh(session, listing)
    assert (await _parts(session, listing))[MEASURES] == before
    with _executed(session) as seen:
        await _refresh(session, listing)
    assert not _keyed(seen)
    assert (await _parts(session, listing))[MEASURES] != before
