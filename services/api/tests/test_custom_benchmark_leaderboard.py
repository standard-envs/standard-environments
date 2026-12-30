"""Unit tests for the custom benchmark leaderboard: the membership each run counts
toward, the samples that match it, and the page a viewer reads, with no database."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import EARLIER, OWNER, task
from custom_benchmarks_unit_support import benchmark as owned_benchmark
from selected_reads_support import Reads, bound

from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardTaskTotals,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
)
from ge_api.schemas import BenchmarkLeaderboardPage, LeaderboardComparisonGroup
from ge_api.services import custom_benchmark_leaderboard as lb
from ge_api.services.leaderboard_facets import FacetFilter
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    ScoredConfiguration,
)
from ge_api.services.leaderboard_totals import stored_evidence
from ge_api.services.run_groups import (
    custom_benchmark_membership_digest,
    snapshot_digest,
)

# What each read selects: an entity it reads whole, else its column names.
MEMBERS = ("CustomBenchmarkTask",)
RUNS = ("RunGroup",)
SLOTS = ("RunGroupTask",)
OVERRIDES = ("RunGroupTaskRevision",)
RETAINED = ("BenchmarkMembershipSnapshot",)
COUNTS = ("digest", "jsonb_array_length")
FAMILIES = ("task_id", "org", "name")
SOURCE = ("group_id", "created_at", "task_id", "coalesce", "name")
USAGE = ("trial_id", "usage")
SORT = [("model", True)]
CONFIG: dict[str, Any] = {
    "model_provider": "openai",
    "model_quantization": None,
    "harness": "codex",
    "harness_version": "1.0.0",
    "reasoning_effort": "high",
    "agent_options": {},
}


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The reads the module imports by name, answered from what a test sets: score state
    by task id, scored configurations, a stored page and a saved comparison's page."""
    state = SimpleNamespace(
        queued=set(),
        failed=set(),
        scored={},
        scored_over=[],
        matched=[],
        stored=None,
        stored_asked=[],
        compared=[],
    )

    async def scores_state(_session: object, task_ids: Iterable[UUID]) -> Any:
        """Updating while a task's score is queued, stale while one failed."""
        ids = set(task_ids)
        return bool(ids & state.queued), bool(ids & state.failed)

    async def score_samples(_session: object, samples: Any, keys: Any) -> Any:
        """The configurations the test scored, noting the matched samples and the task
        keys asked for."""
        state.scored_over.append(list(keys))
        state.matched.append(samples)
        return state.scored

    async def stored_leaderboard_page(*_args: object, **asked: object) -> Any:
        """The page the store holds, if the test stored one, noting what was asked."""
        state.stored_asked.append(asked)
        return state.stored

    async def comparison_leaderboard(
        _session: object,
        held: Any,
        viewer: Any,
        group: Any,
        partition_id: str | None,
        limit: int,
        offset: int,
        **options: object,
    ) -> Any:
        """A saved comparison's page, noting what was asked."""
        state.compared.append(
            {
                "group_id": group.group_id,
                "partition_id": partition_id,
                "limit": limit,
                "offset": offset,
                **options,
            }
        )
        return answered(held, "comparison")

    for seam in (
        scores_state,
        score_samples,
        stored_leaderboard_page,
        comparison_leaderboard,
    ):
        monkeypatch.setattr(lb, seam.__name__, seam)
    return state


def board(**columns: Any) -> CustomBenchmark:
    """An owned benchmark with the leaderboard settings its table defaults to."""
    defaults = {
        "leaderboard_task_ids": None,
        "leaderboard_source_group_id": None,
        "leaderboard_ignore_task_versions": False,
    }
    return owned_benchmark(**(defaults | columns))


def member(held: CustomBenchmark, ordinal: int, version: Task) -> tuple[Any]:
    """*version* as the benchmark's member at *ordinal*, as its read returns it."""
    return (
        CustomBenchmarkTask(
            benchmark_id=held.benchmark_id,
            ordinal=ordinal,
            task_id=version.task_id,
            task_digest=version.digest,
        ),
    )


def digest() -> str:
    """A fresh content digest."""
    return f"sha256:{sha256(uuid4().bytes).hexdigest()}"


def exact(*versions: Task) -> dict[str, str]:
    """The exact membership of *versions*: each task id and its digest."""
    return {str(version.task_id): version.digest for version in versions}


def launched(
    held: CustomBenchmark,
    versions: list[Task],
    *,
    stamped: bool = True,
    retained: str | None = None,
) -> tuple[RunGroup, list[tuple[RunGroupTask]]]:
    """A run of *versions* and its slot reads, stamped with the membership digest a
    launch writes, or an older launch's unless *stamped*; *retained* is its snapshot."""
    group_id = uuid4()
    slots = [
        RunGroupTask(
            group_id=group_id,
            ordinal=ordinal,
            task_id=version.task_id,
            task_digest=version.digest,
            archive_digest=digest(),
        )
        for ordinal, version in enumerate(versions)
    ]
    manifest = custom_benchmark_membership_digest(
        held.benchmark_id,
        [(slot.ordinal, str(slot.task_id), slot.task_digest) for slot in slots],
    )
    run = RunGroup(
        group_id=group_id,
        custom_benchmark_id=held.benchmark_id,
        dataset_manifest_digest=manifest if stamped else digest(),
        benchmark_snapshot_digest=retained,
        created_at=EARLIER,
    )
    return run, [(slot,) for slot in slots]


def revised(run: RunGroup, version: Task) -> tuple[tuple[RunGroupTaskRevision], str]:
    """The read of a draft revision of *version* that *run* executed, and its digest."""
    ran = digest()
    revision = RunGroupTaskRevision(
        group_id=run.group_id,
        task_id=version.task_id,
        draft_id=uuid4(),
        revision_id=uuid4(),
        revision_digest=ran,
        manifest_digest=digest(),
    )
    return (revision,), ran


def snapshot(
    held: CustomBenchmark, members: dict[str, str]
) -> BenchmarkMembershipSnapshot:
    """The retained comparison of *members*, as a launch writes it."""
    return BenchmarkMembershipSnapshot(
        benchmark_id=held.benchmark_id,
        digest=snapshot_digest(members),
        members=[
            {"task_id": key, "task_digest": value}
            for key, value in sorted(members.items())
        ],
        comparison_source_group_ids=None,
        independent_comparison=False,
    )


def attempt(key: str, pool: str, version: Task) -> dict[str, Any]:
    """One passing first-round attempt of configuration *key* on *version* in run
    *pool*, with the sample columns the page reads."""
    trial = uuid4()
    return {
        "config": CONFIG | {"model_name": key},
        "config_digest": key,
        "config_key": key,
        "executed_task_id": version.task_id,
        "task_digest": version.digest,
        "task_name": version.name,
        "task_key": str(version.task_id),
        "trial_id": trial,
        "root_trial_id": trial,
        "job_id": uuid4(),
        "round_pool": pool,
        "sample_round": 1,
        "reward": 1.0,
        "included": True,
    }


def scored(key: str, pool: str, versions: list[Task], rounds: int) -> Any:
    """Configuration *key* as `score_samples` counts it: one passing attempt on each of
    *versions*, with *rounds* complete rounds."""
    keys = [str(version.task_id) for version in versions]
    return ScoredConfiguration(
        rounds=rounds,
        covered_tasks=len(keys),
        next_round_covered_tasks=0,
        mean_score=1.0,
        attempts=dict.fromkeys(keys, 1),
        successes=dict.fromkeys(keys, 1),
        judges=[],
        samples=[attempt(key, pool, version) for version in versions],
    )


def answered(held: CustomBenchmark, revision: str) -> BenchmarkLeaderboardPage:
    """An empty page whose revision names where it came from."""
    return BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=10,
        offset=0,
        benchmark_id=held.benchmark_id,
        revision=revision,
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    )


def saved(group: LeaderboardComparisonGroup, versions: list[Task]) -> dict[str, Any]:
    """*group*'s definition as a save stores it, with each chosen task's family."""
    return {
        **group.model_dump(mode="json"),
        "task_families": {str(v.task_id): [v.org, v.name] for v in versions},
    }


def asked_digests(session: Reads) -> set[Any]:
    """Every snapshot digest the retained-snapshot reads asked for."""
    return {
        value
        for read in session.asked[RETAINED]
        for values in bound(read)
        if isinstance(values, list)
        for value in values
    }


async def test_a_run_is_proven_only_when_its_slots_hash_to_its_stamp() -> None:
    """A run whose slots hash to its launch's stamp is proven with those slots, an
    older stamp proves nothing; draft revisions key by run, the snapshot by digest."""
    held, first, second = board(), task("first"), task("second")
    proven, proven_slots = launched(held, [first, second])
    older, older_slots = launched(held, [first], stamped=False)
    revision, ran = revised(proven, second)
    kept = snapshot(held, exact(first))
    session = Reads(
        {
            SLOTS: [[*proven_slots, *older_slots]],
            OVERRIDES: [[revision]],
            RETAINED: [[(kept,)]],
        }
    )

    known, overrides, retained = await lb._snapshot_evidence(
        session, held.benchmark_id, [proven, older], kept.digest, OWNER
    )

    assert known == {proven.dataset_manifest_digest: exact(first, second)}
    assert overrides == {proven.group_id: {str(second.task_id): ran}}
    assert retained == {kept.digest: kept.members}
    assert kept.digest in asked_digests(session)


async def test_each_run_counts_toward_the_membership_it_ran() -> None:
    """A run that kept a snapshot counts toward it, a proven run toward its slots with
    its draft revisions though a task joined later; an unproven run is unresolved."""
    held, first, second, third = board(), task("first"), task("second"), task("third")
    kept = snapshot(held, exact(first))
    narrow, narrow_slots = launched(held, [first, second], retained=kept.digest)
    full, full_slots = launched(held, [first, second])
    revision, ran = revised(full, second)
    older, _ = launched(held, [first, second], stamped=False)
    session = Reads(
        {
            MEMBERS: [
                [
                    member(held, 0, first),
                    member(held, 1, second),
                    member(held, 2, third),
                ]
            ],
            RUNS: [[(narrow,), (full,), (older,)]],
            SLOTS: [[*narrow_slots, *full_slots]],
            OVERRIDES: [[revision]],
            RETAINED: [[(kept,)]],
        }
    )

    current, snapshots, pools, unresolved, unavailable = await lb.leaderboard_snapshots(
        session, held, None, OWNER
    )

    ran_revision = exact(first) | {str(second.task_id): ran}
    assert current == snapshot_digest(exact(first, second, third))
    assert snapshots == {
        current: exact(first, second, third),
        kept.digest: exact(first),
        snapshot_digest(ran_revision): ran_revision,
    }
    assert pools == {
        str(narrow.group_id): kept.digest,
        str(full.group_id): snapshot_digest(ran_revision),
    }
    assert unresolved == [older.group_id]
    assert unavailable is False
    assert kept.digest in asked_digests(session)


@pytest.mark.parametrize("setting", ["source", "versions", "tasks", "revision"])
async def test_an_explicit_comparison_counts_an_unproven_run_toward_it(
    setting: str,
) -> None:
    """A source run, combined versions or selected tasks shape the current comparison,
    which counts unproven runs, as it does when a retained revision is asked for."""
    first, second, source = task("first"), task("second"), uuid4()
    settings: dict[str, dict[str, Any]] = {
        "source": {"leaderboard_source_group_id": source},
        "versions": {"leaderboard_ignore_task_versions": True},
        "tasks": {"leaderboard_task_ids": [second.task_id]},
        "revision": {},
    }
    held = board(**settings[setting])
    kept = snapshot(held, exact(first))
    older, _ = launched(held, [first, second], stamped=False)
    ran = digest()
    expected = {
        "source": {str(first.task_id): ran},
        "versions": {
            str(first.task_id): '*["acme","first"]',
            str(second.task_id): '*["acme","second"]',
        },
        "tasks": exact(second),
        "revision": exact(first, second),
    }[setting]
    session = Reads(
        {
            MEMBERS: [[member(held, 0, first), member(held, 1, second)]],
            SOURCE: [[(source, EARLIER, first.task_id, ran, first.name)]],
            FAMILIES: [
                [
                    (first.task_id, first.org, first.name),
                    (second.task_id, second.org, second.name),
                ]
            ],
            RUNS: [[(older,)]],
            RETAINED: [[(kept,)] if setting == "revision" else []],
        }
    )

    current, snapshots, pools, unresolved, _ = await lb.leaderboard_snapshots(
        session, held, kept.digest if setting == "revision" else None, OWNER
    )

    asked = {kept.digest: exact(first)} if setting == "revision" else {}
    assert snapshots == {current: expected} | asked
    assert pools == {str(older.group_id): current}
    assert unresolved == []


@pytest.mark.parametrize(
    ("members", "runs"),
    [({}, {str(uuid4()): "current"}), ({str(uuid4()): digest()}, {})],
)
async def test_nothing_is_matched_without_a_run_or_a_member(
    members: dict[str, str], runs: dict[str, str]
) -> None:
    """With no run to count or no member to match, there are no samples to score."""
    assert await lb._matching_samples(Reads({}), board(), OWNER, members, runs) is None


@pytest.mark.parametrize("gone", [False, True])
async def test_an_any_version_member_matches_the_family_its_task_names(
    gone: bool,
) -> None:
    """A member saved as any version matches its task row's family beside exact and
    family members; with only such members and their tasks gone, nothing matches."""
    pinned, family, legacy = task("pinned"), task("family"), task("legacy")
    if gone:
        members = {str(legacy.task_id): "*"}
    else:
        members = exact(pinned) | {
            str(family.task_id): '*["acme","family"]',
            str(legacy.task_id): "*",
        }
    rows = [] if gone else [(legacy.task_id, legacy.org, legacy.name)]
    pool = str(uuid4())

    samples = await lb._matching_samples(
        Reads({FAMILIES: [rows]}), board(), OWNER, members, {pool: "c"}
    )

    if gone:
        assert samples is None
    else:
        assert samples is not None
        assert exact(pinned) in bound(samples)
        assert {
            str(family.task_id): ["acme", "family"],
            str(legacy.task_id): ["acme", "legacy"],
        } in bound(samples)
        assert [pool] in bound(samples)


async def test_given_evidence_is_matched_without_its_executed_version() -> None:
    """Samples come from the stored evidence a caller passes, less its executed version,
    since the private scope numbers every version as one."""
    pinned, owner_id, pool = task("pinned"), uuid4(), str(uuid4())
    totals = LeaderboardTaskTotals
    given = stored_evidence(
        sa.select(totals).where(totals.owner_id == owner_id).subquery()
    )

    samples = await lb._matching_samples(
        Reads({}), board(), OWNER, exact(pinned), {pool: "c"}, given
    )

    assert samples is not None
    assert owner_id in bound(samples)
    assert "executed_version" in given.c
    assert "executed_version" not in samples.c


async def test_a_page_ranks_complete_configurations_and_lists_the_rest_apart(
    seams: SimpleNamespace,
) -> None:
    """A configuration with a complete round is ranked and counted, one short of a
    round is listed apart, and the page keeps both and the task keys they scored."""
    held, first, second = board(), task("first"), task("second")
    run, slots = launched(held, [first, second])
    pool = str(run.group_id)
    seams.scored = {
        "done": scored("done", pool, [first, second], rounds=1),
        "short": scored("short", pool, [first], rounds=0),
    }
    session = Reads(
        {
            MEMBERS: [[member(held, 0, first), member(held, 1, second)]],
            RUNS: [[(run,)]],
            SLOTS: [slots],
        }
    )

    page = await lb.benchmark_leaderboard(
        session, held, OWNER, revision=None, limit=10, offset=0, include_usage=False
    )

    assert [row.configuration_id for row in page.items] == ["done"]
    assert page.total == 1
    assert [row.configuration_id for row in page.incomplete] == ["short"]
    assert sorted(row.configuration_id for row in page.scored_rows) == [
        "done",
        "short",
    ]
    assert seams.scored_over == [page.task_keys] == [list(exact(first, second))]
    assert page.admitted_runs == {pool}


async def test_a_board_with_no_runs_scores_nothing(seams: SimpleNamespace) -> None:
    """A benchmark nobody has run gives an empty page without scoring anything."""
    held, first = board(), task("first")
    session = Reads({MEMBERS: [[member(held, 0, first)]]})

    page = await lb.benchmark_leaderboard(
        session, held, OWNER, revision=None, limit=10, offset=0, include_usage=False
    )

    assert (page.items, page.total, page.incomplete) == ([], 0, [])
    assert seams.scored_over == []


async def test_a_page_scores_the_evidence_given_then_sorts_and_pages_it(
    seams: SimpleNamespace,
) -> None:
    """The board is scored over the stored evidence a caller passes, then sorted and
    paged as asked, and its stored usage is read only when asked for."""
    held, first, owner_id = board(), task("first"), uuid4()
    run, slots = launched(held, [first])
    pool = str(run.group_id)
    seams.scored = {key: scored(key, pool, [first], rounds=1) for key in "abcd"}
    root = seams.scored["c"].samples[0]["root_trial_id"]
    usage = {
        "source_started_at": "2026-12-01T10:00:00+00:00",
        "source_finished_at": "2026-12-01T10:01:00+00:00",
    }
    session = Reads(
        {
            MEMBERS: [[member(held, 0, first)]],
            RUNS: [[(run,)]],
            SLOTS: [slots],
            USAGE: [[(root, usage)]],
        }
    )
    totals = LeaderboardTaskTotals
    given = stored_evidence(
        sa.select(totals).where(totals.owner_id == owner_id).subquery()
    )

    page = await lb.benchmark_leaderboard(
        session,
        held,
        OWNER,
        revision=None,
        limit=2,
        offset=1,
        include_usage=False,
        sort=SORT,
        evidence=given,
    )

    assert owner_id in bound(seams.matched[0])
    assert [row.configuration_id for row in page.items] == ["c", "b"]
    assert (page.total, page.limit, page.offset) == (4, 2, 1)
    assert [e.completion_seconds for row in page.items for e in row.evidence] == [
        None,
        None,
    ]


# Review finding shown invalid: `_snapshot_visible` decides which snapshots a viewer
# may see in SQL with no Python decision, so only its SQL text could pin it, which
# STA-264 bars. The rows queued here are the ones that filter returns to the owner.
@pytest.mark.parametrize("asked", ["current", "unknown"])
async def test_a_page_lists_each_revision_a_viewer_can_see(
    seams: SimpleNamespace, asked: str
) -> None:
    """The page flags the current membership and lists each comparison a run counts
    toward or a stored snapshot holds, with its task count; any other is refused."""
    held, first, second, third = board(), task("first"), task("second"), task("t")
    kept = snapshot(held, exact(first))
    other = snapshot(held, exact(first, second, third))
    narrow, slots = launched(held, [first, second], retained=kept.digest)
    session = Reads(
        {
            MEMBERS: [[member(held, 0, first), member(held, 1, second)]],
            RUNS: [[(narrow,)]],
            SLOTS: [slots],
            RETAINED: [[(kept,)]],
            COUNTS: [[(kept.digest, 1), (other.digest, 3)]],
        }
    )
    read = lb.benchmark_leaderboard(
        session,
        held,
        OWNER,
        revision=None if asked == "current" else digest(),
        limit=10,
        offset=0,
        include_usage=False,
    )

    if asked == "unknown":
        with pytest.raises(
            BenchmarkRevisionNotFound, match="unknown benchmark revision"
        ):
            await read
    else:
        page = await read
        current = snapshot_digest(exact(first, second))
        assert page.revision == current
        assert {r.digest: (r.task_count, r.current) for r in page.revisions} == {
            current: (2, True),
            kept.digest: (1, False),
            other.digest: (3, False),
        }


@pytest.mark.parametrize(
    ("shown", "flags"), [("current", (True, True)), ("kept", (False, True))]
)
async def test_a_page_reports_score_updates_for_the_revision_it_shows(
    seams: SimpleNamespace, shown: str, flags: tuple[bool, bool]
) -> None:
    """Scores updating or stale are those of the shown revision's member tasks."""
    held, first, second = board(), task("first"), task("second")
    kept = snapshot(held, exact(first))
    narrow, slots = launched(held, [first, second], retained=kept.digest)
    seams.queued, seams.failed = {second.task_id}, {first.task_id}
    session = Reads(
        {
            MEMBERS: [[member(held, 0, first), member(held, 1, second)]],
            RUNS: [[(narrow,)]],
            SLOTS: [slots],
            RETAINED: [[(kept,)]],
        }
    )

    page = await lb.benchmark_leaderboard(
        session,
        held,
        OWNER,
        revision=kept.digest if shown == "kept" else None,
        limit=10,
        offset=0,
        include_usage=False,
    )

    assert (page.scores_updating, page.scores_stale) == flags


@pytest.mark.parametrize(
    ("combine", "members", "combined"),
    [(False, 2, False), (True, 2, True), (True, 0, False)],
)
async def test_a_page_reports_combined_versions_when_every_member_is_a_family(
    seams: SimpleNamespace, combine: bool, members: int, combined: bool
) -> None:
    """Combined versions are reported when every shown member is a task family, never
    for a membership with no members."""
    held = board(leaderboard_ignore_task_versions=combine)
    versions = [task("first"), task("second")][:members]
    session = Reads(
        {
            MEMBERS: [[member(held, i, v) for i, v in enumerate(versions)]],
            FAMILIES: [[(v.task_id, v.org, v.name) for v in versions]],
        }
    )

    page = await lb.benchmark_leaderboard(
        session, held, OWNER, revision=None, limit=10, offset=0, include_usage=False
    )

    assert page.ignore_task_versions is combined


@pytest.mark.parametrize("shown", ["current", "kept"])
async def test_a_missing_source_run_empties_and_flags_only_the_current_page(
    seams: SimpleNamespace, shown: str
) -> None:
    """When the chosen source run no longer reads back, the current comparison has no
    members, not every member, and only the current page says the source is gone."""
    held, first = board(leaderboard_source_group_id=uuid4()), task("first")
    kept = snapshot(held, exact(first))
    narrow, slots = launched(held, [first], retained=kept.digest)
    session = Reads(
        {
            MEMBERS: [[member(held, 0, first)]],
            RUNS: [[(narrow,)]],
            SLOTS: [slots],
            RETAINED: [[(kept,)]],
        }
    )

    page = await lb.benchmark_leaderboard(
        session,
        held,
        OWNER,
        revision=kept.digest if shown == "kept" else None,
        limit=10,
        offset=0,
        include_usage=False,
    )

    assert page.source_unavailable is (shown == "current")
    assert [r.task_count for r in page.revisions if r.current] == [0]


@pytest.mark.parametrize("untouched", [False, True])
async def test_a_group_page_comes_from_the_saved_group_asked_for(
    seams: SimpleNamespace, untouched: bool
) -> None:
    """Asking for a saved comparison returns its own page, and an untouched benchmark's
    is its legacy board over the current membership."""
    held, first = board(), task("first")
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Frontier", task_ids=[first.task_id]
    )
    session = Reads(
        {MEMBERS: [[member(held, 0, first)]]},
        scalars=[[] if untouched else [saved(group, [first])]],
    )
    given = stored_evidence(LeaderboardTaskTotals.__table__)

    page = await lb.benchmark_leaderboard(
        session,
        held,
        OWNER,
        revision=None,
        limit=7,
        offset=3,
        group_id=LEGACY_GROUP_ID if untouched else group.group_id,
        partition_id="frontier-a",
        include_usage=False,
        sort=SORT,
        evidence=given,
    )

    if untouched:
        assert page.revision == snapshot_digest(exact(first))
        assert seams.compared == []
    else:
        assert page.revision == "comparison"
        assert seams.compared == [
            {
                "group_id": group.group_id,
                "partition_id": "frontier-a",
                "limit": 7,
                "offset": 3,
                "include_usage": False,
                "sort": SORT,
                "evidence": given,
                "filters": None,
            }
        ]


@pytest.mark.parametrize("untouched", [False, True])
async def test_a_group_the_benchmark_never_saved_is_refused(
    seams: SimpleNamespace, untouched: bool
) -> None:
    """A group id the benchmark did not save is refused, as is any non-legacy id on a
    benchmark that has only its legacy group."""
    held, first = board(), task("first")
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Frontier", task_ids=[first.task_id]
    )
    session = Reads({}, scalars=[[] if untouched else [saved(group, [first])]])

    with pytest.raises(BenchmarkRevisionNotFound, match="unknown leaderboard group"):
        await lb.benchmark_leaderboard(
            session,
            held,
            OWNER,
            revision=None,
            limit=10,
            offset=0,
            group_id=group.group_id if untouched else uuid4(),
        )

    assert seams.compared == []


@pytest.mark.parametrize("stored", [True, False])
async def test_a_stored_page_answers_first_and_a_miss_reads_live(
    seams: SimpleNamespace, stored: bool
) -> None:
    """A viewer gets the stored page when there is one, and nothing is computed;
    otherwise the live page is computed directly."""
    held, first = board(), task("first")
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Frontier", task_ids=[first.task_id]
    )
    seams.stored = answered(held, "stored") if stored else None
    session = Reads({}, scalars=[[saved(group, [first])]])

    page = await lb.read_leaderboard(
        session,
        held,
        OWNER,
        revision=None,
        limit=7,
        offset=3,
        group_id=group.group_id,
        partition_id="frontier-a",
        include_usage=False,
        sort=SORT,
    )

    asked = {
        "partition_id": "frontier-a",
        "limit": 7,
        "offset": 3,
        "sort": SORT,
        "filters": None,
    }
    assert page.revision == ("stored" if stored else "comparison")
    assert seams.stored_asked == [
        asked | {"revision": None, "group_id": group.group_id}
    ]
    assert seams.compared == (
        []
        if stored
        else [
            asked
            | {
                "group_id": group.group_id,
                "include_usage": False,
                "evidence": None,
            }
        ]
    )


async def test_concurrent_leaderboard_reads_do_not_queue_behind_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five concurrent live reads for one viewer enter together without waiting on a
    per-principal or process-wide slot."""
    held, first = board(), task("first")
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Frontier", task_ids=[first.task_id]
    )
    barrier = asyncio.Barrier(5)

    async def no_stored(*_args: object, **_kwargs: object) -> None:
        """Force the live read path."""
        return None

    async def read_evidence(*_args: object, **_kwargs: object) -> str:
        """Hold until all five concurrent calls enter."""
        await barrier.wait()
        return "evidence"

    async def live_page(*_args: object, **_kwargs: object) -> BenchmarkLeaderboardPage:
        """Return a minimal page once evidence arrives."""
        return answered(held, "live")

    monkeypatch.setattr(lb, "stored_leaderboard_page", no_stored)
    monkeypatch.setattr(lb, "benchmark_read_evidence", read_evidence)
    monkeypatch.setattr(lb, "benchmark_leaderboard", live_page)

    pages = await asyncio.wait_for(
        asyncio.gather(
            *(
                lb.read_leaderboard(
                    Reads({}, scalars=[[saved(group, [first])]]),
                    held,
                    OWNER,
                    revision=None,
                    limit=7,
                    offset=0,
                    group_id=group.group_id,
                    partition_id="frontier-a",
                    include_usage=False,
                    sort=SORT,
                )
                for _ in range(5)
            )
        ),
        timeout=5,
    )
    assert [page.revision for page in pages] == ["live"] * 5


async def test_legacy_workflows_respect_member_visibility(
    seams: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hidden team in a full revision cannot turn on team mode for this viewer."""
    from custom_benchmarks_unit_support import Result
    from selected_reads_support import asked, selected_rows

    from ge_api.services import leaderboard_groups

    held = board()
    ordinary = task("first", tags=[], state="accepted", visibility="benchmark")
    team = task(
        "team",
        tags=["team-harness"],
        state="accepted",
        visibility="private",
        contributor_id="other",
    )
    members = [ordinary, team]

    class WorkflowReads(Reads):
        """Evaluate the flag predicate against the task rows behind the snapshot."""

        async def execute(self, statement: Any, *args: object) -> Result:
            """Answer from both tasks, subject to the issued filter."""
            if asked(statement)[0] == ("tags", "runtime_has_explicit_steps"):
                return Result(selected_rows(statement, members))
            return await super().execute(statement, *args)

    monkeypatch.setattr(
        leaderboard_groups,
        "visible_to",
        lambda viewer: Task.contributor_id == viewer.user_id,
    )
    for expected in (["single"], ["single", "team", "mixed"]):
        session = WorkflowReads(
            {MEMBERS: [[member(held, i, v) for i, v in enumerate(members)]]}
        )
        page = await lb.benchmark_leaderboard(
            session, held, OWNER, revision=None, limit=10, offset=0, include_usage=False
        )
        assert page.workflows is not None
        assert page.workflows.modes == expected
        assert page.revisions[0].task_count == 2
        team.contributor_id = OWNER.user_id


@pytest.mark.parametrize("case", ["saved", "legacy", "empty"])
async def test_stored_group_does_not_guess_missing_workflows(
    seams: SimpleNamespace, case: str
) -> None:
    """A pending comparison or empty snapshot cannot advertise current members."""
    ordinary = task("plain", tags=[])
    held = board(leaderboard_task_ids=[ordinary.task_id])
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Ordinary", task_ids=[ordinary.task_id]
    )
    seams.stored = answered(held, "")
    seams.stored.group_id = group.group_id if case == "saved" else LEGACY_GROUP_ID
    seams.stored.building = case != "empty"
    if case == "empty":
        seams.stored.task_keys = []
        seams.stored.source_unavailable = True
    session = Reads(
        {
            ("tags", "runtime_has_explicit_steps"): [
                [([], False), (["team-harness"], False)]
            ]
        },
        scalars=[[saved(group, [ordinary])] if case == "saved" else []],
    )
    page = await lb.read_leaderboard(
        session,
        held,
        OWNER,
        revision=None,
        group_id=seams.stored.group_id,
        limit=10,
        offset=0,
    )
    assert page.workflows is None
    assert "workflows" not in page.model_dump()
    assert not session.asked


@pytest.mark.parametrize(
    ("field", "other", "suffix"),
    [
        ("cli", "cursor", "lead cursor m high 1"),
        ("reasoning", "low", "lead codex m low 1"),
        ("harness_version", "2", "lead codex m high 2"),
    ],
)
async def test_live_lineup_labels_distinguish_off_page_seats(
    seams: SimpleNamespace, field: str, other: str, suffix: str
) -> None:
    """Two lineups sharing a short label stay distinct across page boundaries."""
    from ge_api.services.evaluation_config import team_lineup

    held, first = board(), task("team", tags=["team-harness"])
    run, slots = launched(held, [first])
    seat = {"cli": "codex", "model": "m", "reasoning": "high", "harness_version": "1"}
    for key, plan in (("a", seat), ("b", seat | {field: other})):
        lineup = team_lineup({"lead": plan})
        assert lineup is not None
        seats, digest = lineup
        entry = scored(key, str(run.group_id), [first], rounds=1)
        entry.samples[0]["config"].update(
            harness="team-harness",
            model_name=digest,
            agent_options={"lineup_digest": digest, "seats": seats},
        )
        seams.scored[key] = entry

    labels = []
    for offset in (0, 1):
        session = Reads(
            {MEMBERS: [[member(held, 0, first)]], RUNS: [[(run,)]], SLOTS: [slots]}
        )
        page = await lb.benchmark_leaderboard(
            session,
            held,
            OWNER,
            revision=None,
            limit=1,
            offset=offset,
            include_usage=False,
        )
        [row] = page.items
        assert row.rank == 1
        assert row.team is not None
        labels.append(row.team.label)
    assert labels == ["m [lead codex m high 1]", f"m [{suffix}]"]


@pytest.mark.parametrize("field", ["seats", "launcher"])
def test_projected_team_with_mixed_options_is_unresolved(field: str) -> None:
    """A merged comparison cannot borrow the first execution's roster or launcher."""
    from ge_api.services.leaderboard_groups import merge_original_configurations
    from ge_api.services.leaderboard_scoring import leaderboard_row
    from ge_api.services.leaderboard_workflows import live_workflows

    first = task("team", tags=["team-harness"])
    entry = scored("a", str(uuid4()), [first], rounds=1)
    config = entry.samples[0]["config"]
    seats = {"lead": {"cli": "codex", "model": "m"}}
    options = {"seats": seats, "launcher": "team"}
    config.update(
        harness="team-harness", model_provider="team-harness", agent_options=options
    )
    other = config | {
        "agent_options": options
        | {field: "package" if field == "launcher" else {"other": seats["lead"]}}
    }
    row = leaderboard_row("projected", entry, [str(first.task_id)])
    merge_original_configurations(row, [("a", config), ("b", other)], {})
    assert row.configuration.agent_options[field] == "Mixed"
    descriptor = live_workflows([first], [row])
    assert (row.competitor_kind, row.team) == ("unresolved", None)
    assert descriptor.counts["unresolved"] == 1


@pytest.mark.parametrize("merged", [False, True], ids=["separate", "merged"])
def test_unstamped_team_launchers_follow_the_scored_harness(merged: bool) -> None:
    """The same seats on hosted and custom harnesses have distinct launchers."""
    from test_evaluation_config_team import _codex

    from ge_api.services.evaluation_config import (
        UnrecordedReason,
        evaluate_configuration,
    )
    from ge_api.services.leaderboard_groups import merge_original_configurations
    from ge_api.services.leaderboard_scoring import leaderboard_row
    from ge_api.services.leaderboard_workflows import live_workflows
    from ge_cli_core.team import TEAM_HARNESS
    from ge_core.models.market import CredentialSource

    member_task = task("team", tags=["team-harness"])
    seats = {"lead": {"cli": "codex", "model": "gpt-6.3-astra"}}
    hosted = {"agent_info": {"name": TEAM_HARNESS, "version": "0.1.0"}}
    custom = _codex()
    custom["agent_result"] = {"metadata": {"team": {"seats": seats}}}
    rows = []
    originals = []
    for payload, source in (
        (hosted, CredentialSource.OWNER_KEYS),
        (custom, CredentialSource.BYO_API_KEY),
    ):
        result = evaluate_configuration(
            payload, credential_source=source, team_seats=seats
        )
        assert not isinstance(result, UnrecordedReason)
        config, digest = result
        originals.append((digest, config))
        entry = scored(digest, str(uuid4()), [member_task], rounds=1)
        entry.samples[0]["config"] = config
        rows.append(leaderboard_row(digest, entry, [str(member_task.task_id)]))
    if merged:
        row = rows[0]
        merge_original_configurations(row, originals, {})
        live_workflows([member_task], [row])
        assert (row.competitor_kind, row.team) == ("unresolved", None)
    else:
        live_workflows([member_task], rows)
        assert [(row.team.launcher, row.team.label) for row in rows if row.team] == [
            ("team", "gpt-6.3-astra [team]"),
            ("package", "gpt-6.3-astra [package]"),
        ]


@pytest.mark.parametrize("kind", ["team", "single", "unresolved", None])
async def test_round_gap_keeps_the_matched_competitor(
    monkeypatch: pytest.MonkeyPatch, kind: str | None
) -> None:
    """Progress keeps the row's public identity even when its newest trial differs."""
    from unittest.mock import AsyncMock

    from ge_api.services import round_completion as completion
    from ge_api.services.evaluation_config import team_lineup
    from ge_api.services.leaderboard_scoring import leaderboard_row
    from ge_api.services.leaderboard_workflows import live_workflows

    held, first, second = board(), task("first"), task("second")
    keys = list(exact(first, second))
    key = digest()
    entry = scored(key, str(uuid4()), [first], rounds=0)
    config = entry.samples[0]["config"]
    if kind != "single":
        lineup = team_lineup({"lead": {"cli": "codex", "model": "m"}})
        assert lineup is not None
        seats, lineup_digest = lineup
        config.update(
            harness="team-harness",
            model_provider="team-harness",
            model_name=lineup_digest,
            agent_options={"seats": seats, "lineup_digest": lineup_digest},
        )
    row = leaderboard_row(key, entry, keys)
    if kind == "unresolved":
        row.original_configurations = [config, config | {"harness": "codex"}]
    if kind is not None:
        live_workflows([first, second], [row])
    page = answered(held, digest()).with_scored([row], keys)
    page.incomplete = [row]
    current = {str(t.task_id): t for t in (first, second)}
    stats = completion._RoundTrials(config, key, [], [], [], EARLIER)
    monkeypatch.setattr(
        completion, "_current_tasks", AsyncMock(return_value=(current, {}))
    )
    monkeypatch.setattr(completion, "_round_trials", AsyncMock(return_value=stats))
    monkeypatch.setattr(completion, "observed_efforts", AsyncMock(return_value={}))

    gap = await completion._row_gap(
        AsyncMock(),
        page,
        lambda candidate: candidate.configuration_id == key,
        1,
        completion.TaskSource(custom_benchmark_id=held.benchmark_id),
        principal=OWNER,
        admitted=None,
        task_range=None,
        row_key=key,
        missing_limit=20,
        missing_offset=0,
    )
    progress = gap.progress.model_dump(mode="json")
    assert gap.missing == [second.task_id]
    if kind is None:
        assert "competitor_kind" not in progress
    else:
        assert progress.get("competitor_kind") == kind
    if kind == "team":
        assert progress["team"]["label"] == "m"
        assert progress["team"]["seats"][0]["name"] == "lead"
    else:
        assert "team" not in progress


def _team_attempts(versions: list[Task], pool: str, rounds: int = 1) -> Any:
    """Use the same frozen plan for each attempt, with grades on distinct trials."""
    from ge_api.services.evaluation_config import team_lineup

    lineup = team_lineup({"lead": {"cli": "codex", "model": "m", "reasoning": "high"}})
    assert lineup is not None
    seats, digest = lineup
    entry = scored(digest, pool, versions, rounds)
    for sample in entry.samples:
        sample["trial_id"] = uuid4()
        sample["original_config_digest"] = digest
        sample["config"].update(
            harness="team-harness",
            model_provider="team-harness",
            agent_options={"lineup_digest": digest, "seats": seats},
        )
    return entry


def _lead(
    sample: dict[str, Any], role: str, effort: str = "high", model: str = "m"
) -> dict[str, Any]:
    """The lead agent on the root of a graded attempt."""
    return dict(
        trial_id=sample["root_trial_id"],
        role=role,
        labels={"color": "blue", "job": role, "prompt": "private"},
        seat_name="lead",
        planned_cli="codex",
        planned_model=model,
        planned_reasoning="high",
        observed_cli="codex",
        observed_model=model,
        observed_reasoning=effort,
        observed_version="1",
    )


class _WorkflowReads(Reads):
    """Limit member and reward facts to the trial IDs requested by the scorer."""

    def __init__(
        self,
        seats: list[dict[str, Any]],
        rewards: list[tuple[Any, ...]],
        **kwargs: Any,
    ) -> None:
        """Keep roots and grades separate, including unselected attempts."""
        super().__init__(**kwargs)
        self.seats = seats
        self.rewards = rewards

    async def execute(self, statement: Any, *args: object) -> Any:
        """Project the two enrichment reads from their respective trials."""
        from custom_benchmarks_unit_support import Result
        from selected_reads_support import asked

        columns, _ = asked(statement)
        if "seat_name" in columns or "step_results" in columns:
            ids = {
                key
                for value in bound(statement)
                if isinstance(value, list)
                for key in value
            }
            if "seat_name" in columns:
                return Result(seat for seat in self.seats if seat["trial_id"] in ids)
            return Result(row for row in self.rewards if row[0] in ids)
        return await super().execute(statement, *args)


async def _workflow_page(
    seams: SimpleNamespace,
    versions: list[Task],
    entry: Any,
    seats: list[dict[str, Any]],
    rewards: list[tuple[Any, ...]] | None = None,
    *,
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage:
    """Score one comparison from the given attempt, root and grade facts."""
    held = board()
    run, slots = launched(held, versions)
    for sample in entry.samples:
        sample["round_pool"] = str(run.group_id)
    seams.scored = {"team": entry}
    session: Any = _WorkflowReads(
        seats,
        rewards or [],
        answers={
            MEMBERS: [[member(held, i, t) for i, t in enumerate(versions)]],
            RUNS: [[(run,)]],
            SLOTS: [slots],
            ("tags", "runtime_has_explicit_steps"): [
                [(t.tags or [], t.runtime_has_explicit_steps) for t in versions]
            ],
        },
    )
    return await lb.benchmark_leaderboard(
        session,
        held,
        OWNER,
        revision=None,
        limit=1,
        offset=0,
        include_usage=False,
        filters=filters,
    )


@pytest.mark.parametrize("frozen", [True, False])
async def test_enrichment_rejects_incompatible_root_plans(
    seams: SimpleNamespace,
    frozen: bool,
) -> None:
    """Two different lead models cannot form one team by sharing a seat name."""
    versions = [task("first"), task("second")]
    entry = _team_attempts(versions, str(uuid4()))
    a, b = entry.samples
    if not frozen:
        for sample in (a, b):
            sample["config"]["agent_options"] = {}
    page = await _workflow_page(
        seams, versions, entry, [_lead(a, "writer"), _lead(b, "writer", model="other")]
    )
    [row] = page.items
    assert (row.competitor_kind, row.team) == ("unresolved", None)
    assert page.workflows and page.workflows.counts["unresolved"] == 1


async def test_enrichment_agrees_across_root_orders(seams: SimpleNamespace) -> None:
    """An effort change on either root survives, a disputed role and label do not."""
    versions = [task("first"), task("second")]
    entry = _team_attempts(versions, str(uuid4()))
    a, b = entry.samples
    seats = [_lead(a, "writer"), _lead(b, "reviewer", "low")]
    for order in (seats, seats[::-1]):
        page = await _workflow_page(seams, versions, entry, order)
        [row] = page.items
        assert row.team is not None
        [seat] = row.team.seats
        assert seat.effective_reasoning == "Mixed (high, low)"
        assert seat.drifted and seat.reasoning == "high"
        assert seat.role is None and seat.labels == {"color": "blue"}
        assert page.workflows and page.workflows.label_keys == ["color"]
        assert page.workflows.roles == []


async def test_enrichment_uses_the_frozen_plan_for_an_unobserved_root(
    seams: SimpleNamespace,
) -> None:
    """Missing agents contribute their plan, without endorsing another root's labels."""
    versions = [task("first"), task("second")]
    entry = _team_attempts(versions, str(uuid4()))
    page = await _workflow_page(seams, versions, entry, [])
    assert page.items[0].team is not None
    assert page.items[0].team.seats[0].effective_reasoning == "high"
    observed = _lead(entry.samples[0], "writer", "low")
    page = await _workflow_page(seams, versions, entry, [observed])
    assert page.items[0].team is not None
    [seat] = page.items[0].team.seats
    assert seat.effective_reasoning == "Mixed (high, low)" and seat.drifted
    assert seat.role is None and seat.labels == {}


async def test_enrichment_averages_one_reward_per_counted_step(
    seams: SimpleNamespace,
) -> None:
    """Pick each step's preferred scored dimension before averaging across grades."""
    versions = [task("first"), task("second")]
    entry = scored("m", str(uuid4()), versions, 1)
    rows = []
    for sample, value in zip(entry.samples, (0.25, 0.75), strict=True):
        steps = [
            {
                "step_name": "review",
                "verifier_result": {"rewards": {"reward": value, "extra": 1}},
            },
            {
                "step_name": "review",
                "verifier_result": {"rewards": {"quality/score": 0.125}},
            },
        ]
        rewards = {
            "review[1]/reward": value,
            "review[1]/extra": 1,
            "review[2]/quality/score": 0.125,
            "review[2]/reward": 0.75,
        }
        rows.append((sample["trial_id"], steps, rewards))
    page = await _workflow_page(seams, versions, entry, [], rows)
    assert page.items[0].step_scores == {"review[1]": 0.5, "review[2]": 0.125}


async def test_enrichment_requires_counted_step_provenance(
    seams: SimpleNamespace,
) -> None:
    """A slash on a root and a step on an excluded grade both stay out."""
    single, multi = task("one"), task("two", runtime_has_explicit_steps=True)
    entry = scored("m", str(uuid4()), [single, multi], 1)
    first, replacement = entry.samples
    replacement["trial_id"] = uuid4()
    excluded = attempt("m", str(uuid4()), multi) | {
        "included": False,
        "sample_round": 2,
    }
    entry.samples.append(excluded)
    steps = [{"step_name": "verify", "verifier_result": {"rewards": {"reward": 0.25}}}]
    rewards = [
        (first["trial_id"], [], {"quality/score": 1.0}),
        (replacement["trial_id"], steps, {"verify/reward": 0.25, "verify/bonus": 1.0}),
        (excluded["trial_id"], steps, {"verify/reward": 0.75}),
    ]
    plain = scored("m", str(uuid4()), [single], 1)
    plain.samples[0] = first
    page = await _workflow_page(seams, [single], plain, [], rewards)
    assert page.items[0].step_scores is None
    assert page.workflows and page.workflows.modes == ["single"]
    page = await _workflow_page(seams, [single, multi], entry, [], rewards)
    assert page.items[0].step_scores == {"verify": 0.25}
    assert page.workflows and page.workflows.steps == ["verify"]
    assert page.workflows.modes == ["single", "multi_step"]


@pytest.mark.parametrize(("minimum", "total"), [(0.25, 1), (0.5, 0)])
async def test_step_filter_uses_the_counted_grade_before_paging(
    seams: SimpleNamespace, minimum: float, total: int
) -> None:
    """Filter by the replacement grade's verifier score, keeping the board's steps."""
    versions = [task("one", runtime_has_explicit_steps=True)]
    entry = scored("m", str(uuid4()), versions, 1)
    [sample] = entry.samples
    sample["trial_id"] = uuid4()
    rewards = [
        (
            trial,
            [
                {
                    "step_name": "verify",
                    "verifier_result": {"rewards": {"reward": score}},
                }
            ],
            {"verify/reward": score},
        )
        for trial, score in [(sample["root_trial_id"], 1.0), (sample["trial_id"], 0.25)]
    ]
    page = await _workflow_page(
        seams,
        versions,
        entry,
        [],
        rewards,
        filters=FacetFilter(step="verify", min_score=minimum),
    )
    assert page.total == len(page.items) == total
    assert page.workflows and page.workflows.steps == ["verify"]


async def test_enrichment_matches_stored_and_live_model_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An off-page incomplete group keeps its own role despite a shared config ID."""
    from unittest.mock import AsyncMock

    from ge_api.db.tables import AnalyzeDatasetModelStats, LeaderboardModelSettings
    from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
    from ge_api.services import analyze_stats
    from ge_api.services import leaderboard_model_groups as models

    tasks = [task(name, tags=["team-harness"]) for name in ("one", "two")]
    owner = models.ModelGroupOwner(uuid4(), None, kind="public")
    entries = [
        _team_attempts(tasks, str(owner.owner_id)),
        _team_attempts(tasks[:1], str(owner.owner_id), rounds=0),
    ]
    groups, seats = [], []
    for n, (role, entry) in enumerate(
        zip(("writer", "reviewer"), entries, strict=True), 1
    ):
        for sample in entry.samples:
            sample["config"]["harness_version"] = str(n)
            seats.append(_lead(sample, role))
        groups.append(
            LeaderboardModelGroupDefinition(
                group_id=uuid4(),
                name=role,
                model_provider="team-harness",
                model_name=entry.samples[0]["config"]["model_name"],
                reasoning_effort="high",
                task_version_from=1,
                task_version_to=1,
                harness_versions={"team-harness": [str(n)]},
            )
        )
    settings = LeaderboardModelSettings(
        id=uuid4(),
        dataset_id=owner.owner_id,
        kind="public",
        computed_at=EARLIER,
        definition={"task_ids": [str(t.task_id) for t in tasks]},
    )
    evidence = stored_evidence(LeaderboardTaskTotals.__table__)
    context = models.ModelGroupContext(owner, evidence, tasks, settings, groups)
    scores = {str(g.group_id): e for g, e in zip(groups, entries, strict=True)}
    monkeypatch.setattr(models, "score_samples", AsyncMock(return_value=scores))
    monkeypatch.setattr(models, "_stored_model_page", AsyncMock(return_value=None))
    monkeypatch.setattr(models, "_read_evidence", AsyncMock(return_value=evidence))
    for service in (models, analyze_stats):
        monkeypatch.setattr(
            service, "scores_state", AsyncMock(return_value=(False, False))
        )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    session: Any = _WorkflowReads(seats, [], answers={})
    live = await models.model_group_page(session, context, limit=1, include_usage=False)
    full = await models.model_group_page(
        session, context, use_prepared=False, include_usage=False
    )
    stored = AnalyzeDatasetModelStats(settings_id=settings.id, board_id=uuid4())
    await analyze_stats._keep_page(
        session,
        stored,
        full,
        (owner.owner_id, settings.id, ""),
        [],
        [],
        [],
        [t.task_id for t in tasks],
    )
    assert stored.page is not None
    assert len(live.items) == 1 and len(stored.page["items"]) == 2
    assert live.items[0].configuration_id == live.incomplete[0].configuration_id
    assert live.workflows and live.workflows.roles == ["reviewer", "writer"]
    assert live.workflows.counts["team"] == 2
    assert stored.page["workflows"] == live.workflows.model_dump(mode="json")
    for row, raw, role in zip(
        [live.items[0], live.incomplete[0]],
        stored.page["items"],
        ("writer", "reviewer"),
        strict=True,
    ):
        assert row.team and row.team.seats[0].role == role
        assert raw["team"] == row.team.model_dump(mode="json")
        assert raw["team"]["seats"][0]["labels"] == {"color": "blue", "job": role}


async def test_enrichment_keeps_an_empty_legacy_selection(
    seams: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup rewrite marks an empty page current without adding task modes."""
    from unittest.mock import AsyncMock

    from ge_api.db.tables import AnalyzeGroupStats
    from ge_api.services import analyze_stats

    held = board(leaderboard_task_ids=[uuid4()])
    hidden = task("unselected", tags=["team-harness"])
    session = Reads({MEMBERS: [[member(held, 0, hidden)]]})
    page = await lb.benchmark_leaderboard(
        session, held, OWNER, revision=None, limit=10, offset=0, include_usage=False
    )
    assert page.task_keys == []
    assert page.workflows and page.workflows.modes == []
    saved = AnalyzeGroupStats(
        benchmark_id=held.benchmark_id, group_id=LEGACY_GROUP_ID, partition_id=""
    )
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    await analyze_stats._keep_page(
        session, saved, page, (held.benchmark_id, LEGACY_GROUP_ID, ""), [], [], [], []
    )
    assert saved.page is not None
    assert saved.page["task_keys"] == [] and saved.page["workflow_enriched"] is True
    assert saved.page["workflows"]["modes"] == []
    query = analyze_stats._missing_row_fields("boards", "board_id", "page")
    assert "s.page -> 'workflow_enriched' IS DISTINCT FROM 'true'::jsonb" in query
