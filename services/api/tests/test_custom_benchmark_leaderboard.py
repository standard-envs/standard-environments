"""Overall private scores preserve membership, configuration and attempt lineage."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _group,
    _replaced_slot,
    _slot_revision,
    _trial,
)

from ge_api import leaderboard_admission
from ge_api.db.tables import CustomBenchmarkTask
from ge_api.services.custom_benchmark_leaderboard import snapshot_digest
from ge_api.services.run_groups import (
    custom_benchmark_digest,
    retain_benchmark_snapshot,
)
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    status_read_first,
)


async def _launch(session, benchmark, tasks, full):
    """Retain full membership on a selected launch."""
    group = await _group(session, benchmark, tasks)
    group.total_task_count = len(full)
    group.dataset_manifest_digest = custom_benchmark_digest(
        benchmark.benchmark_id, list(enumerate(full))
    )
    group.benchmark_snapshot_digest = await retain_benchmark_snapshot(
        session, benchmark.benchmark_id, {str(t.task_id): t.digest for t in full}
    )
    await session.flush()
    return group


async def _read(client, benchmark, user=OWNER, **params):
    """Read a revision as the selected principal."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        headers=as_user(user),
        params=params,
    )


async def test_ten_single_task_launches_complete_one_round(client, session, users):
    """Nine tasks stay unranked; a graded zero on day ten completes the round."""
    benchmark, tasks = await _benchmark(session, 10)
    for index, task in enumerate(tasks[:9]):
        group = await _launch(session, benchmark, [task], tasks)
        await _trial(
            session,
            group,
            task,
            reward=0.2,
            finished_at=FINISHED + timedelta(days=index),
        )
    page = (await _read(client, benchmark)).json()
    assert page["items"] == []
    assert page["incomplete"][0]["covered_tasks"] == 9
    group = await _launch(session, benchmark, tasks[-1:], tasks)
    await _trial(
        session, group, tasks[-1], reward=0, finished_at=FINISHED + timedelta(days=10)
    )
    page = (await _read(client, benchmark)).json()
    row = page["items"][0]
    assert row["completed_rounds"] == 1
    assert row["mean_score"] == pytest.approx(0.18)
    assert row["pass_at_k"] == {}
    assert len(row["evidence"]) == 10


async def test_a_slot_replacement_completes_the_round(client, session, users):
    """A graded replacement of a launch that failed before any trial covers its task."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=1)
    replaced = await _replaced_slot(session, group, tasks[1], reward=0)
    page = (await _read(client, benchmark)).json()
    assert page["incomplete"] == []
    row = page["items"][0]
    assert row["completed_rounds"] == 1
    assert row["mean_score"] == pytest.approx(0.5)
    assert str(replaced.trial_id) in {e["trial_id"] for e in row["evidence"]}


async def test_balanced_samples_mean_and_standard_pass_at_k(client, session, users):
    """Keep fractional means and exclude unfinished samples."""
    benchmark, tasks = await _benchmark(session, 2)
    for round_index, grades in enumerate([(0.2, 1), (0.6, 0), (1, 0)]):
        group = await _launch(session, benchmark, tasks, tasks)
        for task, reward in zip(tasks, grades, strict=True):
            await _trial(
                session,
                group,
                task,
                reward=reward,
                finished_at=FINISHED + timedelta(days=round_index),
            )
    group = await _launch(session, benchmark, tasks[:1], tasks)
    await _trial(
        session, group, tasks[0], reward=1, finished_at=FINISHED + timedelta(days=4)
    )
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["mean_score"] == pytest.approx(2.8 / 6)
    assert row["pass_at_k"] == {"2": pytest.approx(2 / 3), "3": pytest.approx(1)}
    assert row["completed_rounds"] == 3
    assert row["next_round_covered_tasks"] == 1
    assert sum(e["included"] for e in row["evidence"]) == 6


@pytest.mark.parametrize(
    "field,value",
    [
        ("reasoning_effort", "xhigh"),
        ("harness_version", "2.0"),
        ("harness", "claude-code"),
        ("model_parameters", {"temperature": 0.8}),
        ("model_load_settings", {"cache_type_kv": "q8_0"}),
        ("model_quantization", "q4"),
    ],
)
async def test_configuration_differences_never_pool(
    client, session, users, field, value
):
    """Matching model names cannot fill each other's differently configured slots."""
    benchmark, tasks = await _benchmark(session, 2)
    for index, task in enumerate(tasks):
        group = await _launch(session, benchmark, [task], tasks)
        _, trial = await _trial(session, group, task)
        if index:
            trial.evaluation_config = {**trial.evaluation_config, field: value}
            trial.evaluation_config_digest = _digest(field)
    await session.flush()
    page = (await _read(client, benchmark)).json()
    assert not page["items"]
    assert len(page["incomplete"]) == 2


async def test_removal_recalculates_and_reordering_preserves_revision(
    client, session, users
):
    """Removal reuses exact-version grades and keeps the original task set readable."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _trial(session, group, task)
    before = (await _read(client, benchmark)).json()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        .values(ordinal=1 - CustomBenchmarkTask.ordinal)
    )
    assert (await _read(client, benchmark)).json()["revision"] == before["revision"]
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    current = (await _read(client, benchmark)).json()
    assert current["revision"] != before["revision"]
    assert current["items"][0]["task_count"] == 1
    assert current["items"][0]["mean_score"] == 1.0
    historical = (await _read(client, benchmark, revision=before["revision"])).json()
    assert historical["items"][0]["task_count"] == 2
    assert (await _read(client, benchmark, revision="unknown")).status_code == 404


async def test_legacy_full_launch_proves_partial_launch_membership(
    client, session, users
):
    """A retained full manifest proves older subsets after membership changes."""
    benchmark, tasks = await _benchmark(session, 2)
    full = await _launch(session, benchmark, tasks, tasks)
    full.benchmark_snapshot_digest = None
    for task in tasks:
        group = await _launch(session, benchmark, [task], tasks)
        group.benchmark_snapshot_digest = None
        await _trial(session, group, task)
    await session.flush()
    old = snapshot_digest({str(t.task_id): t.digest for t in tasks})
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    page = (await _read(client, benchmark, revision=old)).json()
    assert page["items"][0]["completed_rounds"] == 1
    assert page["unresolved_group_ids"] == []


async def test_unproven_history_is_disclosed_not_guessed(client, session, users):
    """A legacy subset with an unknown manifest cannot become today's full round."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0])
    page = (await _read(client, benchmark)).json()
    assert not page["items"]
    assert page["unresolved_group_ids"] == [str(group.group_id)]


async def test_owner_isolation_pagination_and_ties(client, session, users):
    """Owner/admin reads share rankings; equal scores share ranks across pages."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    for model in ("a", "b", "c"):
        await _trial(session, group, tasks[0], model=model, reward=0.5)
    stranger = await _group(session, benchmark, tasks, submitted_by=STRANGER)
    stranger.benchmark_snapshot_digest = group.benchmark_snapshot_digest
    await _trial(session, stranger, tasks[0], model="outsider", submitted_by=STRANGER)
    await session.flush()
    assert (await _read(client, benchmark, user=STRANGER)).status_code == 404
    page = (await _read(client, benchmark, user=ADMIN, limit=1, offset=1)).json()
    assert page["total"] == 4
    assert len(page["items"]) == 1
    assert page["items"][0]["rank"] == 2
    assert page["items"][0]["configuration"]["model_name"] in {"a", "b", "c"}


async def test_retry_replaces_a_sample_without_adding_rounds(client, session, users):
    """A successful infrastructure replacement owns its root's one sample."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, _ = await _trial(session, group, tasks[0], reward=None, failed=True)
    _, replacement = await _trial(
        session,
        group,
        tasks[0],
        reward=0.6,
        retry_of=failed,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["completed_rounds"] == 1
    assert row["mean_score"] == 0.6
    assert [e["trial_id"] for e in row["evidence"]] == [str(replacement.trial_id)]


async def test_regrade_changes_grade_without_creating_an_attempt(
    client, session, users
):
    """A regrade uses its source sample rather than increasing n for pass@k."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    source, original = await _trial(session, group, tasks[0], reward=0.2)
    regrade, final = await _trial(
        session,
        group,
        tasks[0],
        reward=0.6,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    regrade.retry_of_trial_id = original.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["completed_rounds"] == 1
    assert row["mean_score"] == 0.6
    assert row["pass_at_k"] == {}
    assert [e["trial_id"] for e in row["evidence"]] == [str(final.trial_id)]


@pytest.mark.parametrize("score,expected", [(0, 0), (0.6, 0), (1, 1)])
async def test_pass_at_k_extremes_preserve_mean(
    client, session, users, score, expected
):
    """Full marks alone supply success, independently of the ranking mean."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    for index in range(5):
        await _trial(
            session,
            group,
            tasks[0],
            reward=score,
            finished_at=FINISHED + timedelta(days=index),
        )
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["mean_score"] == pytest.approx(score)
    assert row["pass_at_k"] == {"2": expected, "4": expected, "5": expected}


async def test_changed_task_content_is_a_distinct_revision(client, session, users):
    """Even the same task id cannot combine grades from different executed bytes."""
    benchmark, tasks = await _benchmark(session, 1)
    original = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, original, tasks[0], reward=0.2)
    changed = await _launch(session, benchmark, tasks, tasks)
    digest = await _slot_revision(session, changed, tasks[0])
    changed.benchmark_snapshot_digest = await retain_benchmark_snapshot(
        session, benchmark.benchmark_id, {str(tasks[0].task_id): digest}
    )
    await _trial(session, changed, tasks[0], reward=0.8, digest=digest)
    await session.flush()
    page = (await _read(client, benchmark)).json()
    assert page["items"][0]["mean_score"] == 0.2
    other = next(r["digest"] for r in page["revisions"] if not r["current"])
    row = (await _read(client, benchmark, revision=other)).json()["items"][0]
    assert row["mean_score"] == 0.8
    assert row["completed_rounds"] == 1


async def test_legacy_draft_override_retains_full_revision(client, session, users):
    """Legacy draft bytes replace only their slot in the proven full membership."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    group.benchmark_snapshot_digest = None
    digest = await _slot_revision(session, group, tasks[0])
    await _trial(session, group, tasks[0], reward=0.8, digest=digest)
    await _trial(session, group, tasks[1], reward=0.4)
    await session.flush()
    current = (await _read(client, benchmark)).json()
    assert current["items"] == []
    revision = snapshot_digest(
        {str(tasks[0].task_id): digest, str(tasks[1].task_id): tasks[1].digest}
    )
    row = (await _read(client, benchmark, revision=revision)).json()["items"][0]
    assert row["completed_rounds"] == 1
    assert row["mean_score"] == pytest.approx(0.6)


async def test_retained_wildcard_of_a_deleted_task_reads_as_empty(
    client, session, users
):
    """A retained legacy `*` member whose task was deleted matches no samples, so its
    revision reads as an empty page instead of failing."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    deleted = str(uuid4())
    group.benchmark_snapshot_digest = await retain_benchmark_snapshot(
        session, benchmark.benchmark_id, {deleted: "*"}
    )
    await _trial(session, group, tasks[0], reward=0.5)
    await session.flush()
    response = await _read(client, benchmark, revision=snapshot_digest({deleted: "*"}))
    assert response.status_code == 200
    assert response.json()["items"] == []


async def test_a_wildcard_revision_past_the_bind_limit_still_reads(
    client, session, users
):
    """Legacy `*` members are looked up through one array bind, so a revision with more
    than asyncpg's 32,767 parameters still reads instead of failing to bind."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    members = {str(uuid4()): "*" for _ in range(32_768)}
    group.benchmark_snapshot_digest = await retain_benchmark_snapshot(
        session, benchmark.benchmark_id, members
    )
    await session.flush()
    response = await _read(client, benchmark, revision=snapshot_digest(members))
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


async def test_equal_means_tie_despite_float_representation(client, session, users):
    """Equivalent decimal means keep one rank even across different round counts."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    for model, scores in [("a", [0.1]), ("b", [0.1, 0.1, 0.1])]:
        for i, score in enumerate(scores):
            await _trial(
                session,
                group,
                tasks[0],
                model=model,
                reward=score,
                finished_at=FINISHED + timedelta(days=i),
            )
    rows = (await _read(client, benchmark)).json()["items"]
    assert [row["rank"] for row in rows] == [1, 1]


def test_harbor_binary_adapter_matches_combinatorial_estimator():
    """Pin the Harbor helper contract across available k values and success counts."""
    from math import comb

    from ge_api.services.custom_benchmark_leaderboard import binary_pass_at_k

    assert binary_pass_at_k([]) == {}
    assert binary_pass_at_k([[True]]) == {}
    for n in (2, 4, 5, 8, 10):
        for c in range(n + 1):
            result = binary_pass_at_k([[True] * c + [False] * (n - c)])
            assert set(result) == {str(k) for k in (2, 4, 5, 8, 10) if k <= n}
            for k, score in result.items():
                assert score == pytest.approx(1 - comb(n - c, int(k)) / comb(n, int(k)))


def test_pass_at_k_includes_the_completed_round_count():
    """Three rounds show pass@3 even though Harbor's k ladder skips 3."""
    from math import comb

    from ge_api.services.custom_benchmark_leaderboard import binary_pass_at_k

    result = binary_pass_at_k([[True, False, False]], include_pass_at_1=True)
    assert set(result) == {"1", "2", "3"}
    assert result["3"] == pytest.approx(1 - comb(2, 3) / comb(3, 3))
    assert set(binary_pass_at_k([[True, False, True]])) == {"2", "3"}


async def test_unrelated_value_error_is_not_reported_as_missing_revision(
    client, session, users, monkeypatch
):
    """Only a missing revision becomes 404; other service failures stay visible."""
    benchmark, _ = await _benchmark(session, 1)

    async def broken(*args, **kwargs):
        """Represent an unrelated failure while decoding retained evidence."""
        raise ValueError("invalid retained evidence")

    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.benchmark_leaderboard", broken
    )
    with pytest.raises(ValueError, match="invalid retained evidence"):
        await _read(client, benchmark)


async def test_empty_revision_is_not_an_implicit_current_revision(
    client, session, users
):
    """Only an omitted revision selects current membership by default."""
    benchmark, _ = await _benchmark(session, 1)
    assert (await _read(client, benchmark, revision="")).status_code == 404


def test_public_trials_do_not_compute_private_sample_ranks():
    """Public reads do not pay for the private cross-launch ordering window."""
    from uuid import uuid4

    from ge_api.services.dataset_leaderboard import (
        community_scope,
        eligible_round_trials,
    )

    query = eligible_round_trials(community_scope(uuid4()))
    assert "sample_rank" not in str(query.select())


@pytest.mark.parametrize("blocked", [False, True])
async def test_private_leaderboard_deadline_includes_ownership_and_queue(
    client, session, users, monkeypatch, blocked
):
    """Admission precedes ownership reads; both waits have the shared deadline."""
    import asyncio
    from unittest.mock import AsyncMock

    from ge_api.routers import custom_benchmarks

    benchmark, _ = await _benchmark(session, 1)
    original = custom_benchmarks.owned_detail

    async def slow_owned(*args, **kwargs):
        """Delay the first read beyond the configured request deadline."""
        await asyncio.sleep(0.1)
        return await original(*args, **kwargs)

    owned = AsyncMock(side_effect=slow_owned)
    monkeypatch.setattr(custom_benchmarks, "owned_detail", owned)
    monkeypatch.setattr(leaderboard_admission, "DEADLINE_SECONDS", 0.01)
    monkeypatch.setattr(leaderboard_admission, "PRINCIPAL_SLOTS", {})
    if blocked:
        leaderboard_admission.PRINCIPAL_SLOTS[OWNER] = asyncio.Semaphore(0)
    response = await _read(client, benchmark)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    if blocked:
        owned.assert_not_called()


@pytest.mark.parametrize(
    "bound",
    ["MAX_READ_ROWS", "MAX_READ_BYTES", "MAX_AGGREGATION_CELLS", "MAX_RESPONSE_BYTES"],
)
async def test_leaderboard_has_no_capacity_limit(
    client, session, users, monkeypatch, bound
):
    """The leaderboard reads stored outcomes with no row, byte or cell cap; the
    bounds that remain belong to task QA alone."""
    from ge_api import leaderboard_budget

    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0])
    monkeypatch.setattr(leaderboard_budget, bound, 0)
    response = await _read(client, benchmark)
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1


async def test_many_historical_snapshots_still_score(
    client, session, users, monkeypatch
):
    """Repeated historical snapshots no longer count against an aggregation cap."""
    from ge_api import leaderboard_budget

    benchmark, tasks = await _benchmark(session, 2)
    for task in tasks:
        await _launch(session, benchmark, [task], tasks)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    monkeypatch.setattr(leaderboard_budget, "MAX_AGGREGATION_CELLS", 3)
    response = await _read(client, benchmark)
    assert response.status_code == 200, response.text
    revisions = response.json()["revisions"]
    shown = [(revision["task_count"], revision["current"]) for revision in revisions]
    assert shown == [(0, True), (2, False)]


async def test_small_retained_revisions_survive_current_membership_growth(
    client, session, users, monkeypatch
):
    """Budget actual historical membership rather than the current benchmark size."""
    from ge_api import leaderboard_budget

    benchmark, tasks = await _benchmark(session, 3)
    for _ in range(2):
        await _launch(session, benchmark, tasks[:1], tasks[:1])
    monkeypatch.setattr(leaderboard_budget, "MAX_AGGREGATION_CELLS", 3)
    response = await _read(client, benchmark)
    assert response.status_code == 200


@pytest.mark.parametrize("endpoint", ["rounds", "leaderboard"])
@pytest.mark.parametrize("marker", ["group", "trial", "job", "overlay_job"])
async def test_benchmark_aggregates_preserve_private_execution_scope(
    client, session, users, endpoint, marker
):
    """Peer admins retain ordinary scores but cannot aggregate private evidence."""
    benchmark, tasks = await _benchmark(session, 1)
    ordinary = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, ordinary, tasks[0], reward=0.8)
    private = await _launch(session, benchmark, tasks, tasks)
    job, trial = await _trial(
        session, private, tasks[0], reward=0.2, cost=19.0, tokens=(999, 33, 444)
    )
    if marker == "group":
        private.owner_only = True
    elif marker == "trial":
        trial.owner_only = True
    else:
        job.harbor_job_config = (
            {"owner_only": True}
            if marker == "job"
            else {"skill_overlay": {"owner_only": True}}
        )
    await session.commit()
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/{endpoint}"
    owner = await client.get(path, headers=as_user(OWNER))
    peer = await client.get(path, headers=as_user(ADMIN))
    assert owner.status_code == peer.status_code == 200
    assert str(trial.trial_id) not in peer.text
    assert str(job.job_id) not in peer.text
    if endpoint == "rounds":
        assert owner.json()["total"] == 2
        assert peer.json()["total"] == 1
        assert peer.json()["items"][0]["group_id"] == str(ordinary.group_id)
        assert peer.json()["items"][0]["score"] == pytest.approx(0.8)
        filtered = await client.get(
            path, headers=as_user(ADMIN), params={"group_id": str(private.group_id)}
        )
        assert filtered.json()["items"] == []
        assert filtered.json()["unattributed_failures"] == []
        later = await client.get(path, headers=as_user(ADMIN), params={"offset": 1})
        assert later.json()["total"] == 1 and later.json()["items"] == []
    else:
        assert owner.json()["items"][0]["mean_score"] == pytest.approx(0.5)
        assert peer.json()["items"][0]["mean_score"] == pytest.approx(0.8)
        assert len(peer.json()["items"][0]["evidence"]) == 1


async def test_private_groups_do_not_disclose_leaderboard_revision_metadata(
    client, session, users
):
    """Hidden groups cannot disclose historical membership or unresolved group IDs."""
    benchmark, tasks = await _benchmark(session, 2)
    private = await _launch(session, benchmark, tasks[:1], tasks[:1])
    private.owner_only = True
    unknown = await _group(session, benchmark, tasks[:1])
    unknown.owner_only = True
    await session.commit()
    owner = await _read(client, benchmark)
    peer = await _read(client, benchmark, ADMIN)
    assert len(owner.json()["revisions"]) == 2
    assert owner.json()["unresolved_group_ids"] == [str(unknown.group_id)]
    assert len(peer.json()["revisions"]) == 1
    assert peer.json()["unresolved_group_ids"] == []
    assert str(private.group_id) not in peer.text
    historical = next(
        r["digest"] for r in owner.json()["revisions"] if not r["current"]
    )
    assert (
        await _read(client, benchmark, ADMIN, revision=historical)
    ).status_code == 404


@pytest.mark.parametrize("marker", ["group", "trial", "job", "overlay_job"])
async def test_private_unconfigured_failures_do_not_leak_through_rounds(
    client, session, users, marker
):
    """Failure-only groups retain the same evidence policy as scored rounds."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    job, trial = await _trial(session, group, tasks[0], failed=True, configured=False)
    if marker == "group":
        group.owner_only = True
    elif marker == "trial":
        trial.owner_only = True
    else:
        job.harbor_job_config = (
            {"owner_only": True}
            if marker == "job"
            else {"skill_overlay": {"owner_only": True}}
        )
    await session.commit()
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/rounds"
    owner = await client.get(path, headers=as_user(OWNER))
    peer = await client.get(path, headers=as_user(ADMIN))
    assert owner.status_code == peer.status_code == 200
    assert owner.json()["unattributed_failures"] == [
        {"group_id": str(group.group_id), "failed_trials": 1}
    ]
    assert peer.json()["unattributed_failures"] == []
    assert peer.json()["total"] == 0


async def test_leaderboard_reads_its_status_before_its_scores(client, session, users):
    """A projection that commits mid-read leaves the page saying "updating", never
    calling replaced scores current: the status is read before any stored outcome."""
    session.info["score_projector"] = False
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=0.5)
    await drain_score_queue(session)
    with statement_log(session) as statements:
        assert (await _read(client, benchmark)).status_code == 200
    assert status_read_first(statements)
