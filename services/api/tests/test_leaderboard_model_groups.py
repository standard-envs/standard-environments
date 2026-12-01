"""Independent model groups preserve eligible pooling, permissions and identities."""

from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _trial,
)
from dataset_groups_support import _pool
from leaderboard_groups_support import (
    comparison_document,
    page_with_evidence,
    seed_comparison_evidence,
)
from sqlalchemy.orm import undefer
from test_custom_benchmark_leaderboard import _launch, _read
from test_leaderboard_groups import _preview as _group_preview
from test_leaderboard_groups import _settings as _group_settings

from ge_api.db.tables import AnalyzeGroupStats, LeaderboardModelSettings
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.analyze_stats import mark_roundless_pages, mark_untimed_pages
from ge_api.services.leaderboard_usage import aggregate_usage
from ge_api.testing import (
    as_user,
    build_setup,
    drain_score_queue,
    setup_page,
    stored_setup,
    worker_sessions,
)


def _url(benchmark):
    """The independent model-group collection of this benchmark."""
    return f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"


def _group(name="Model A", **changes):
    """An exact model tuple pooling selected versions and harness releases."""
    return {
        "group_id": str(uuid4()),
        "name": name,
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0.0", "2.0.0"], "claude-code": ["1.0.0"]},
        **changes,
    }


async def _settings(client, url, user=OWNER, **params):
    """Read one audience's setup with its current optimistic token."""
    response = await client.get(f"{url}/settings", headers=as_user(user), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _body(settings, groups):
    """Select all offered task families and the requested ordered model rows."""
    return {
        "version": settings["version"],
        "task_ids": [task["task_id"] for task in settings["tasks"]],
        "groups": groups,
    }


@pytest.mark.parametrize("count", [0, 33])
def test_model_group_collection_takes_empty_and_long_lists(count):
    """An empty setup and the largest supported comparison remain valid."""
    body = LeaderboardModelSettingsWrite.model_validate(
        {
            "version": "current",
            "task_ids": [uuid4()],
            "groups": [_group(f"Model {index}") for index in range(count)],
        }
    )
    assert len(body.groups) == count


@contextmanager
def _locks_taken(session) -> Iterator[list[str]]:
    """Collect each advisory lock's key and where a setup row is locked, in order."""
    engine = session.bind.engine.sync_engine
    taken: list[str] = []

    def record(_connection, _cursor, statement, parameters, _context, _many):
        """Keep an advisory lock's key, or mark the setup row's FOR UPDATE."""
        if "pg_advisory_xact_lock" in statement:
            taken.append(str(parameters))
        elif "leaderboard_model_settings" in statement and "FOR UPDATE" in statement:
            taken.append("setup row")

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield taken
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def test_a_save_takes_its_owners_lock_and_no_setup_lock(client, session, users):
    """A save of a stored setup takes its owner's save lock, then its row, and never the
    setup's lock, which only builds take."""
    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    url = _url(benchmark)
    first = _body(await _settings(client, url), [_group()])
    saved = await client.put(f"{url}/settings", headers=as_user(OWNER), json=first)
    assert saved.status_code == 200, saved.text
    again = _body(await _settings(client, url), [_group(), _group("Model B")])
    with _locks_taken(session) as taken:
        saved = await client.put(f"{url}/settings", headers=as_user(OWNER), json=again)
    assert saved.status_code == 200, saved.text
    [key] = taken[: taken.index("setup row")]
    assert f"model-groups:{benchmark.benchmark_id}:" in key


async def test_settings_are_separate_and_stale_saves_conflict(client, session, users):
    """Model setup leaves legacy settings and the exact Standard page unchanged."""
    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    url = _url(benchmark)
    standard = (await _read(client, benchmark)).json()
    legacy_url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups"
    legacy = (await client.get(legacy_url, headers=as_user(OWNER))).json()
    settings = await _settings(client, url)
    assert settings["groups"] == [] and settings["task_ids"] == []
    body = _body(settings, [_group()])
    saved = await client.put(f"{url}/settings", headers=as_user(OWNER), json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings_id"] is not None
    stale = await client.put(f"{url}/settings", headers=as_user(OWNER), json=body)
    assert stale.status_code == 409
    assert (await _read(client, benchmark)).json() == standard
    assert (await client.get(legacy_url, headers=as_user(OWNER))).json() == legacy
    current = saved.json()
    deleted = await client.put(
        f"{url}/settings",
        headers=as_user(OWNER),
        json={
            "version": current["version"],
            "task_ids": current["task_ids"],
            "groups": [],
        },
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["task_ids"] == current["task_ids"]
    assert (await client.get(url, headers=as_user(OWNER))).json()["total"] == 0


async def test_pooling_identity_boundaries_and_zero_groups(client, session, users):
    """Exact tuples pool across days and allowed releases, keeping empty rows."""
    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    url = _url(benchmark)
    settings = await _settings(client, url)
    groups = [
        _group(),
        _group("Medium", reasoning_effort="medium"),
        _group("No evidence", model_name="future-model"),
        _group("Wrong provider", model_provider="other"),
    ]
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, groups)
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 4 and len(page["items"]) == 4
    rows = {row["model_group_name"]: row for row in page["items"]}
    high = rows["Model A"]
    assert high["mean_score"] == pytest.approx((0.2 + 0.8 + 0.6) / 3)
    assert high["completed_rounds"] == 3 and high["rank"] == 1
    assert high["pass_at_k"] == {"1": 0, "2": 0, "3": 0}
    assert len(high["evidence"]) == 6 and len(high["original_configurations"]) == 3
    assert {item["task_version"] for item in high["evidence"]} == {1, 2}
    assert rows["Medium"]["completed_rounds"] == 1
    for name in ("No evidence", "Wrong provider"):
        assert rows[name]["rank"] is None
        assert rows[name]["covered_tasks"] == 0
        assert rows[name]["mean_score"] is None
    assert {row["model_group_id"] for row in page["items"]} == {
        group["group_id"] for group in groups
    }


async def test_empty_group_names_every_allowed_harness_and_version(
    client, session, users
):
    """A group with no evidence shows its whole allowed set, never one first entry."""
    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    url = _url(benchmark)
    settings = await _settings(client, url)
    allowed = {
        "One": {"codex": ["1.0.0"]},
        "Versions": {"codex": ["2.0.0", "1.0.0"]},
        "Harnesses": {"codex": ["1.0.0"], "claude-code": ["3.0.0"]},
    }
    groups = [
        _group(name, model_name=f"future-{name}", harness_versions=harness_versions)
        for name, harness_versions in allowed.items()
    ]
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, groups)
    )
    assert response.status_code == 200, response.text
    shown = {
        row["model_group_name"]: (
            row["configuration"]["harness"],
            row["configuration"]["harness_version"],
        )
        for row in response.json()["items"]
    }
    assert shown == {
        "One": ("codex", "1.0.0"),
        "Versions": ("codex", "Mixed (1.0.0, 2.0.0)"),
        "Harnesses": ("Mixed (claude-code, codex)", "Mixed (1.0.0, 3.0.0)"),
    }


async def test_partial_groups_and_global_sort_before_page(client, session, users):
    """An incomplete group stays present with its mean so far but no rank, and sorting
    never recomputes global rank."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, tasks[0], model="partial", reward=1)
    for task in tasks:
        await _trial(session, run, task, model="low", reward=0.2)
        await _trial(session, run, task, model="high", reward=0.8)
    url = _url(benchmark)
    settings = await _settings(client, url)
    groups = [
        _group("Partial", model_name="partial"),
        _group("Low", model_name="low"),
        _group("High", model_name="high"),
    ]
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, groups)
    )
    assert saved.status_code == 200, saved.text
    response = await client.get(
        url,
        headers=as_user(OWNER),
        params={"sort": "mean_score:asc,model:desc", "limit": 1},
    )
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    assert row["model_group_name"] == "Low" and row["rank"] == 2
    partial = response.json()["incomplete"][0]
    assert partial["covered_tasks"] == 1 and partial["completed_rounds"] == 0
    assert partial["mean_score"] == 1.0 and partial["rank"] is None


@pytest.mark.parametrize("regrade", [False, True])
async def test_retry_and_regrade_keep_one_root_sample(client, session, users, regrade):
    """A retry or regrade supplies its root's one final fractional grade."""
    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    source, original = await _trial(
        session, run, tasks[0], reward=0.2 if regrade else None, failed=not regrade
    )
    replacement, final = await _trial(
        session,
        run,
        tasks[0],
        reward=0.6,
        member=False,
        retry_of=None if regrade else source,
        finished_at=FINISHED + timedelta(days=1),
    )
    if regrade:
        replacement.retry_of_trial_id = original.trial_id
        replacement.source_agent_job_id = source.job_id
    await session.flush()
    url = _url(benchmark)
    settings = await _settings(client, url)
    result = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert result.status_code == 200, result.text
    row = result.json()["items"][0]
    assert row["mean_score"] == 0.6 and row["completed_rounds"] == 1
    assert [item["trial_id"] for item in row["evidence"]] == [str(final.trial_id)]


async def test_prepared_page_reuses_scorer_and_checks_current_scope(
    client, session, users, monkeypatch
):
    """A reader who sees all a stored page covers reads it without scoring, under the
    benchmark's current permissions."""

    from ge_api.services import leaderboard_model_groups

    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    url = _url(benchmark)
    settings = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    stored = await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    await build_setup(session, stored)
    assert await setup_page(session, stored) is not None

    async def forbidden(*args, **kwargs):
        """Fail if a stored page the reader may see repeats the scoring query."""
        raise AssertionError("prepared page should reuse scoring")

    monkeypatch.setattr(leaderboard_model_groups, "score_samples", forbidden)
    response = await client.get(url, headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["completed_rounds"] == 3
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404


async def test_dataset_audiences_and_public_write_permissions(client, session, users):
    """Datasets share public setup with admin writes and keep creator setup private."""
    dataset, members, _families = await _pool(session)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    public = await _settings(client, url, kind="public")
    group = _group(model_name="gpt-test")
    body = _body(public, [group])
    refused = await client.put(
        f"{url}/settings", params={"kind": "public"}, headers=as_user(OWNER), json=body
    )
    assert refused.status_code == 403
    allowed = await client.put(
        f"{url}/settings", params={"kind": "public"}, headers=as_user(ADMIN), json=body
    )
    assert allowed.status_code == 200, allowed.text
    page = await client.get(url, params={"kind": "public"}, headers=as_user(STRANGER))
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["mean_score"] == 0.75
    own = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(own, [group])
    )
    assert saved.status_code == 200, saved.text
    other = await _settings(client, url, STRANGER)
    assert other["groups"] == []
    assert (await _settings(client, url, STRANGER, kind="public"))[
        "groups"
    ] == allowed.json()["groups"]


async def _summary(client, url, user=OWNER, **params):
    """Read one audience's saved setup without its editor choices."""
    response = await client.get(f"{url}/summary", headers=as_user(user), params=params)
    assert response.status_code == 200, response.text
    return response.json()


@contextmanager
def _evidence_reads(session) -> Iterator[list[str]]:
    """Collect each statement that reads the group evidence or loads run rows."""
    engine = session.bind.engine.sync_engine
    reads: list[str] = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        """Keep the statements naming the evidence CTE or selecting run history."""
        if "group_evidence" in statement or statement.lstrip().startswith(
            ("SELECT run_groups.", "SELECT run_group_tasks.")
        ):
            reads.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield reads
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def test_summary_answers_the_panel_without_reading_the_evidence(
    client, session, users
):
    """The summary holds the facts the settings read gives the closed panel, and only
    the settings read pays for the evidence, once, for its harness and model choices."""
    benchmark, _tasks = await _benchmark(session, 2)
    url = _url(benchmark)
    settings = await _settings(client, url)
    assert (await _summary(client, url))["settings_id"] is None
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    # The test client drains the score queue as a request's session closes, so the
    # save's rebuild runs on the next read; these windows measure the reads alone.
    await _summary(client, url)
    with _evidence_reads(session) as reads:
        summary = await _summary(client, url)
    assert reads == []
    with _evidence_reads(session) as reads:
        settings = await _settings(client, url)
    assert [read for read in reads if "group_evidence" in read] == reads
    assert len(reads) == 1
    assert summary == {key: settings[key] for key in summary}
    assert summary["settings_id"] and summary["task_count"] == 2


async def test_summary_refuses_whoever_may_not_read_the_setup(client, session, users):
    """A hidden benchmark and an unknown dataset answer 404, as `settings` does; an
    unavailable saved task reads as unavailable, not as a refusal."""
    benchmark, tasks = await _benchmark(session, 2)
    url = _url(benchmark)
    hidden = await client.get(f"{url}/summary", headers=as_user(STRANGER))
    assert hidden.status_code == 404
    missing = await client.get(
        "/datasets/00000000-0000-4000-8000-000000000000"
        "/leaderboard/model-groups/summary",
        headers=as_user(OWNER),
    )
    assert missing.status_code == 404
    body = _body(await _settings(client, url), [_group()])
    body["task_ids"] = [str(tasks[0].task_id)]
    saved = await client.put(f"{url}/settings", headers=as_user(OWNER), json=body)
    assert saved.status_code == 200, saved.text
    row = await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    row.definition = {**row.definition, "task_ids": [str(uuid4())]}
    await session.flush()
    summary = await _summary(client, url)
    assert summary["unavailable"] is True and summary["task_ids"] == []


async def test_default_names_each_audiences_saved_setup(client, session, users):
    """A page opens its stored row from this one read: each audience resolves its own
    setup, a viewer sees only theirs and the public one, and no setup names nothing."""
    dataset, _members, _families = await _pool(session)
    url = f"/datasets/{dataset}/leaderboard/model-groups"

    async def setups(user=OWNER):
        """The saved setup each audience names for *user*."""
        response = await client.get(f"{url}/default", headers=as_user(user))
        assert response.status_code == 200, response.text
        return response.json()["settings_ids"]

    assert await setups() == {}
    public = await client.put(
        f"{url}/settings",
        params={"kind": "public"},
        headers=as_user(ADMIN),
        json=_body(await _settings(client, url, ADMIN, kind="public"), [_group()]),
    )
    assert public.status_code == 200, public.text
    own = await client.put(
        f"{url}/settings",
        headers=as_user(OWNER),
        json=_body(await _settings(client, url), [_group()]),
    )
    assert own.status_code == 200, own.text
    assert await setups() == {
        "custom": own.json()["settings_id"],
        "public": public.json()["settings_id"],
    }
    assert await setups(STRANGER) == {"public": public.json()["settings_id"]}

    benchmark, _tasks = await _benchmark(session, 2)
    url = _url(benchmark)
    assert await setups() == {}
    saved = await client.put(
        f"{url}/settings",
        headers=as_user(OWNER),
        json=_body(await _settings(client, url), []),
    )
    assert saved.status_code == 200, saved.text
    assert await setups() == {"custom": saved.json()["settings_id"]}


async def _default(client, url, user=OWNER):
    """Read which audience a leaderboard opens on, or None for Standard."""
    response = await client.get(f"{url}/default", headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()["audience"]


async def test_benchmark_opens_on_model_groups_once_a_group_is_saved(
    client, session, users
):
    """A task selection alone keeps Standard; a saved group opens Model groups, for a
    read-only sharee too."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    benchmark, _tasks = await _benchmark(session, 2)
    url = _url(benchmark)
    assert await _default(client, url) is None
    settings = await _settings(client, url)
    tasks_only = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [])
    )
    assert tasks_only.status_code == 200, tasks_only.text
    assert await _default(client, url) is None
    saved = await client.put(
        f"{url}/settings",
        headers=as_user(OWNER),
        json=_body(tasks_only.json(), [_group()]),
    )
    assert saved.status_code == 200, saved.text
    assert await _default(client, url) == "custom"
    hidden = await client.get(f"{url}/default", headers=as_user(STRANGER))
    assert hidden.status_code == 404
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    assert await _default(client, url, STRANGER) == "custom"


async def test_dataset_opens_on_the_viewers_groups_before_public_groups(
    client, session, users
):
    """A viewer's own groups win; otherwise public groups; otherwise Standard."""
    dataset, _members, _families = await _pool(session)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    assert await _default(client, url) is None
    public = await _settings(client, url, ADMIN, kind="public")
    shared = await client.put(
        f"{url}/settings",
        params={"kind": "public"},
        headers=as_user(ADMIN),
        json=_body(public, [_group(model_name="gpt-test")]),
    )
    assert shared.status_code == 200, shared.text
    assert await _default(client, url) == "public"
    own = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(own, [_group()])
    )
    assert saved.status_code == 200, saved.text
    assert await _default(client, url) == "custom"
    assert await _default(client, url, STRANGER) == "public"
    missing = await client.get(
        "/datasets/00000000-0000-4000-8000-000000000000/leaderboard/model-groups/default",
        headers=as_user(OWNER),
    )
    assert missing.status_code == 404


async def test_overlapping_groups_keep_independent_rows_and_unique_roots(
    client, session, users
):
    """One exact model can occupy two stable named rows with overlapping evidence."""
    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    url = _url(benchmark)
    settings = await _settings(client, url)
    groups = [
        _group("Broad"),
        _group("Codex only", harness_versions={"codex": ["1.0.0", "2.0.0"]}),
    ]
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, groups)
    )
    assert response.status_code == 200, response.text
    page = response.json()
    rows = {row["model_group_name"]: row for row in page["items"]}
    assert page["total"] == 2 and len(rows) == 2
    assert rows["Broad"]["configuration_id"] == rows["Codex only"]["configuration_id"]
    assert rows["Broad"]["model_group_id"] != rows["Codex only"]["model_group_id"]
    assert rows["Broad"]["completed_rounds"] == 3
    assert rows["Codex only"]["completed_rounds"] == 2
    assert rows["Codex only"]["mean_score"] == pytest.approx(0.5)
    broad = [item["trial_id"] for item in rows["Broad"]["evidence"]]
    narrow = [item["trial_id"] for item in rows["Codex only"]["evidence"]]
    assert len(broad) == len(set(broad)) == 6
    assert len(narrow) == len(set(narrow)) == 4
    assert set(narrow) < set(broad)


@pytest.mark.parametrize("mode", ["standard", "model"])
async def test_in_progress_attempt_reports_its_stored_completion_time(
    client, session, users, mode
):
    """A next-round attempt shows its duration in evidence but adds no usage."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _trial(session, run, task, seconds=20)
    next_run = await _launch(session, benchmark, tasks[:1], tasks)
    _, extra = await _trial(
        session,
        next_run,
        tasks[0],
        seconds=900,
        finished_at=FINISHED + timedelta(days=1),
    )
    if mode == "standard":
        response = await _read(client, benchmark)
    else:
        url = _url(benchmark)
        settings = await _settings(client, url)
        response = await client.post(
            f"{url}/preview", headers=as_user(OWNER), json=_body(settings, [_group()])
        )
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    pending = [item for item in row["evidence"] if not item["included"]]
    assert [(item["trial_id"], item["completion_seconds"]) for item in pending] == [
        (str(extra.trial_id), 900)
    ]
    assert row["usage"]["total_completion_seconds"] == 40


async def _page(client, benchmark, mode):
    """The benchmark's leaderboard page as Standard (`revision`), a saved run group
    (`group`) or a model setup preview (`model`) reads it."""
    if mode == "revision":
        response = await _read(client, benchmark)
        assert response.status_code == 200, response.text
        return response.json()
    if mode == "group":
        settings = await _group_settings(client, benchmark)
        group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
        return await _group_preview(client, benchmark, group)
    url = _url(benchmark)
    settings = await _settings(client, url)
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("mode", ["revision", "group", "model"])
async def test_group_without_a_complete_round_reports_attempt_completion_times(
    client, session, users, mode
):
    """An unranked row with no complete round still shows its attempts' durations."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    _, attempt = await _trial(session, run, tasks[0], seconds=75)
    row = (await _page(client, benchmark, mode))["incomplete"][0]
    assert row["completed_rounds"] == 0
    assert [(e["trial_id"], e["completion_seconds"]) for e in row["evidence"]] == [
        (str(attempt.trial_id), 75)
    ]
    assert row["usage"]["scored_attempts"] == 1
    assert row["usage"]["per_round"]["completion_seconds"] == 75


@pytest.mark.parametrize("mode", ["revision", "group", "model"])
async def test_an_unfinished_row_reports_its_figures_so_far(
    client, session, users, mode
):
    """A row with no complete round stays unranked but shows its first attempts' mean,
    pass@1 over every attempt and each covered task's mean usage, on every lane."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(
        session, run, tasks[0], reward=1.0, cost=0.4, tokens=(300, 100, 50), seconds=30
    )
    again = await _launch(session, benchmark, tasks[:1], tasks)
    await _trial(
        session,
        again,
        tasks[0],
        reward=0,
        cost=9,
        tokens=(9000, 900, 900),
        seconds=900,
        finished_at=FINISHED + timedelta(days=1),
    )
    page = await _page(client, benchmark, mode)
    row = page["incomplete"][0]
    assert row["unfinished"] is True and row["rank"] is None
    assert row["completed_rounds"] == 0 and row["covered_tasks"] == 1
    assert row["mean_score"] == pytest.approx(1.0)
    # A revision page shows k >= 2 only, as for a complete row.
    assert row["pass_at_k"] == ({} if mode == "revision" else {"1": 0.5})
    usage = row["usage"]
    # Usage is the covered task's mean over both attempts (#1378): (350 + 9900) / 2.
    assert usage["rounds"] == 0 and usage["scored_attempts"] == 2
    assert usage["per_round"]["total_tokens"] == pytest.approx(5125)
    assert usage["per_round"]["cost_usd"] == pytest.approx(4.7)
    assert usage["per_round"]["completion_seconds"] == pytest.approx(465)


@pytest.mark.parametrize("mode", ["revision", "group", "model"])
async def test_a_row_with_no_complete_round_sums_its_covered_tasks_means(
    client, session, users, mode
):
    """With no complete round, usage is each covered task's mean summed: two attempts
    on the first of three tasks and one on the second give their means' sum."""
    benchmark, tasks = await _benchmark(session, 3)
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, tasks[0], cost=0.1, tokens=(100, 20, 50), seconds=30)
    await _trial(session, run, tasks[1], cost=0.4, tokens=(200, 40, 0), seconds=50)
    later = await _launch(session, benchmark, tasks[:1], tasks)
    await _trial(
        session,
        later,
        tasks[0],
        cost=0.3,
        tokens=(300, 60, 150),
        seconds=90,
        finished_at=FINISHED + timedelta(days=1),
    )
    row = (await _page(client, benchmark, mode))["incomplete"][0]
    assert (row["completed_rounds"], row["covered_tasks"], row["task_count"]) == (
        0,
        2,
        3,
    )
    usage = row["usage"]
    assert usage["scored_attempts"] == 3 and usage["rounds"] == 0
    # Tokens are (input, cached, output); a total is input plus output. The first task's
    # means: $0.1 and $0.3, 150 and 450 tokens, 30 and 90 s; the second has one attempt.
    assert usage["per_round"]["cost_usd"] == pytest.approx(0.2 + 0.4)
    assert usage["per_round"]["total_tokens"] == pytest.approx(300 + 200)
    assert usage["per_round"]["completion_seconds"] == pytest.approx(60 + 50)


async def test_a_row_with_no_complete_round_counts_one_mean_per_task_family(
    client, session, users
):
    """Model groups combine a task's versions into one selected task, so two versions'
    attempts there give that task one mean, as `covered_tasks` counts it once."""
    from custom_benchmark_rounds_api_support import _digest

    from ge_api.db.tables import Task

    benchmark, tasks = await _benchmark(session, 2)
    old = tasks[0]
    new = Task(
        org=old.org,
        name=old.name,
        version=2,
        digest=_digest("covered-family-v2"),
        archive_digest=_digest("covered-family-v2-archive"),
        contributor_id=old.contributor_id,
        title=old.title,
    )
    session.add(new)
    await session.flush()
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, old, cost=0.1, tokens=(100, 20, 50), seconds=30)
    later = await _launch(session, benchmark, [new], tasks)
    await _trial(
        session,
        later,
        new,
        cost=0.3,
        tokens=(300, 60, 150),
        seconds=90,
        finished_at=FINISHED + timedelta(days=1),
    )
    row = (await _page(client, benchmark, "model"))["incomplete"][0]
    assert (row["completed_rounds"], row["covered_tasks"]) == (0, 1)
    assert row["usage"]["scored_attempts"] == 2
    assert row["usage"]["per_round"]["cost_usd"] == pytest.approx(0.2)
    assert row["usage"]["per_round"]["total_tokens"] == pytest.approx(300)


async def _stored(client, session, benchmark, kind):
    """The row that stores the benchmark's page: its Standard board (`standard`) or its
    model setup's stored row (`model`), freshly built and unmarked."""
    if kind == "standard":
        await drain_score_queue(session)
        return await session.scalar(
            sa.select(AnalyzeGroupStats)
            .options(undefer(AnalyzeGroupStats.page))
            .execution_options(populate_existing=True)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(AnalyzeGroupStats.is_default.desc())
        )
    url = _url(benchmark)
    settings = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    setup = await _setup_row(session, benchmark)
    await build_setup(session, setup)
    return await stored_setup(session, setup)


async def _setup_row(session, benchmark):
    """The benchmark's saved model setup."""
    return await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )


@pytest.mark.parametrize("kind", ["standard", "model"])
async def test_a_page_stored_before_covered_usage_is_rebuilt_with_it(
    client, session, users, kind
):
    """The score worker's start marks only a stored page whose row with no complete
    round has no usage, as the build wrote it before, and the rebuild sums it."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, tasks[0], cost=0.1, tokens=(100, 20, 50), seconds=30)
    sessions = worker_sessions(session)
    stored = await _stored(client, session, benchmark, kind)
    setup = None if kind == "standard" else await _setup_row(session, benchmark)

    async def marked():
        """Whether the pass marked the page's board, and dirtied a model setup."""
        marks = await marks_of(session, [stored.board_id])
        board = stored.board_id in marks and marks[stored.board_id][1] == "data"
        if setup is None:
            return board
        await session.refresh(setup)
        return board and setup.dirty

    [row] = stored.page["incomplete"]
    assert row["completed_rounds"] == 0 and row["usage"]["scored_attempts"] == 1
    await mark_roundless_pages(sessions)
    assert not await marked()
    old = await page_with_evidence(session, stored)
    old["incomplete"][0]["usage"] = aggregate_usage([], 0).model_dump(mode="json")
    stored.page = old
    await session.flush()
    await mark_roundless_pages(sessions)
    assert await marked()
    if setup is None:
        await rebuild_all_marked(sessions)
        await session.refresh(stored)
        page = stored.page
    else:
        await build_setup(session, setup)
        page = await setup_page(session, setup)
    [rebuilt] = page["incomplete"]
    assert rebuilt["usage"]["per_round"]["cost_usd"] == pytest.approx(0.1)
    await mark_roundless_pages(sessions)
    assert not await marked()


async def test_a_model_page_stored_without_in_progress_times_is_marked(
    client, session, users
):
    """The score worker's start marks a model setup whose stored page lacks an
    in-progress attempt's time, and its rebuild stores the time again."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _trial(session, run, task)
    next_run = await _launch(session, benchmark, tasks[:1], tasks)
    await _trial(session, next_run, tasks[0], finished_at=FINISHED + timedelta(days=1))
    sessions = worker_sessions(session)
    stored = await _stored(client, session, benchmark, "model")
    setup = await _setup_row(session, benchmark)

    async def marked():
        """Whether the pass marked the page's board and dirtied the setup."""
        marks = await marks_of(session, [stored.board_id])
        await session.refresh(setup)
        return stored.board_id in marks and setup.dirty

    def pending(page):
        """The page's attempts outside its completed rounds."""
        return [e for r in page["items"] for e in r["evidence"] if not e["included"]]

    current = await page_with_evidence(session, stored)
    assert pending(current)
    assert all(e["completion_seconds"] is not None for e in pending(current))
    await mark_untimed_pages(sessions)
    assert not await marked()
    old = deepcopy(current)
    for attempt in pending(old):
        attempt["completion_seconds"] = None
    stored.page = old
    await session.flush()
    await mark_untimed_pages(sessions)
    assert await marked()
    await build_setup(session, setup)
    page = await page_with_evidence(session, await stored_setup(session, setup))
    assert all(e["completion_seconds"] is not None for e in pending(page))
    await mark_untimed_pages(sessions)
    assert not await marked()


async def test_a_model_page_stored_without_unfinished_rows_is_rebuilt(
    client, session, users
):
    """The score worker's start marks a model setup whose stored rows predate the
    `unfinished` field, once, and its rebuild stores the field again."""
    from ge_api.services.analyze_stats import mark_pages_missing_row_fields

    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, tasks[0])
    sessions = worker_sessions(session)
    stored = await _stored(client, session, benchmark, "model")
    setup = await _setup_row(session, benchmark)

    async def marked():
        """Whether the pass marked the page's board and dirtied the setup."""
        marks = await marks_of(session, [stored.board_id])
        await session.refresh(setup)
        return stored.board_id in marks and setup.dirty

    def rows(page):
        """Every row the page stores; a model page lists a group in both sections."""
        return page["items"] + page["incomplete"]

    assert rows(stored.page) and all(r["unfinished"] for r in rows(stored.page))
    await mark_pages_missing_row_fields(sessions)
    assert not await marked()
    old = deepcopy(stored.page)
    for row in rows(old):
        del row["unfinished"]
    stored.page = old
    await session.flush()
    await mark_pages_missing_row_fields(sessions)
    assert await marked()
    await build_setup(session, setup)
    page = await setup_page(session, setup)
    assert rows(page) and all(r["unfinished"] for r in rows(page))
    await mark_pages_missing_row_fields(sessions)
    assert not await marked()


async def test_uneven_next_round_keeps_balanced_score_and_usage(client, session, users):
    """Only a complete balanced round contributes grades and usage totals; every
    attempt, the extra one too, feeds pass@k."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    included = []
    for task, reward, cost, tokens, seconds in [
        (tasks[0], 1.0, 0.1, (100, 20, 50), 15),
        (tasks[1], 0.5, 0.2, (200, 40, 100), 25),
    ]:
        _, trial = await _trial(
            session, run, task, reward=reward, cost=cost, tokens=tokens, seconds=seconds
        )
        included.append(str(trial.trial_id))
    next_run = await _launch(session, benchmark, tasks[:1], tasks)
    _, extra = await _trial(
        session,
        next_run,
        tasks[0],
        reward=0,
        cost=9,
        tokens=(9000, 900, 9000),
        seconds=900,
        finished_at=FINISHED + timedelta(days=1),
    )
    url = _url(benchmark)
    settings = await _settings(client, url)
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    assert row["completed_rounds"] == 1 and row["next_round_covered_tasks"] == 1
    assert row["mean_score"] == pytest.approx(0.75)
    assert row["pass_at_k"] == {"1": 0.25}
    assert {item["trial_id"] for item in row["evidence"] if item["included"]} == set(
        included
    )
    assert [item["trial_id"] for item in row["evidence"] if not item["included"]] == [
        str(extra.trial_id)
    ]
    usage = row["usage"]
    assert usage["scored_attempts"] == 2 and usage["rounds"] == 1
    assert usage["input_tokens"] == 300 and usage["output_tokens"] == 150
    assert usage["cached_input_tokens"] == 60 and usage["total_tokens"] == 450
    assert usage["cost_usd"] == pytest.approx(0.3)
    assert usage["total_completion_seconds"] == 40
    assert usage["per_round"]["total_tokens"] == 450
    assert usage["per_round"]["cost_usd"] == pytest.approx(0.3)
    assert usage["per_round"]["completion_seconds"] == 40


async def test_shared_viewer_cannot_reuse_owner_private_prepared_evidence(
    client, session, users, monkeypatch
):
    """A shared viewer scores its subset instead of reading an owner's private cache."""

    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services import leaderboard_model_groups

    benchmark, tasks = await _benchmark(session, 1)
    public_run = await _launch(session, benchmark, tasks, tasks)
    _, public_trial = await _trial(session, public_run, tasks[0], reward=0.25)
    private_run = await _launch(session, benchmark, tasks, tasks)
    private_run.owner_only = True
    private_job, private_trial = await _trial(
        session,
        private_run,
        tasks[0],
        reward=1,
        finished_at=FINISHED + timedelta(days=1),
    )
    private_trial.owner_only = True
    private_job.harbor_job_config = {"owner_only": True}
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    url = _url(benchmark)
    settings = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    stored = await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    await build_setup(session, stored)
    page = await setup_page(session, stored)
    assert page["items"][0]["completed_rounds"] == 2
    assert page["items"][0]["mean_score"] == pytest.approx(0.625)
    scorer = leaderboard_model_groups.score_samples
    calls = []

    async def observed(*args, **kwargs):
        """Record that the shared reader receives a fresh authorized score."""
        calls.append(True)
        return await scorer(*args, **kwargs)

    monkeypatch.setattr(leaderboard_model_groups, "score_samples", observed)
    response = await client.get(url, headers=as_user(STRANGER))
    assert response.status_code == 200, response.text
    assert calls == [True]
    row = response.json()["items"][0]
    assert row["completed_rounds"] == 1 and row["mean_score"] == 0.25
    assert [item["trial_id"] for item in row["evidence"]] == [
        str(public_trial.trial_id)
    ]
    shared_settings = await _settings(client, url, STRANGER)
    assert shared_settings["editable"] is False
    refused = await client.put(
        f"{url}/settings",
        headers=as_user(STRANGER),
        json=_body(shared_settings, [_group()]),
    )
    assert refused.status_code == 404


async def test_unavailable_saved_scope_conflicts_without_hiding_benchmark(
    client, session, users
):
    """An unavailable model comparison preserves the accessible Standard benchmark."""
    benchmark, tasks = await _benchmark(session, 2)
    url = _url(benchmark)
    settings = await _settings(client, url)
    body = _body(settings, [_group()])
    body["task_ids"] = [str(tasks[0].task_id)]
    saved = await client.put(f"{url}/settings", headers=as_user(OWNER), json=body)
    assert saved.status_code == 200, saved.text
    # A saved task with no recorded family resolves to nothing; a removed member is
    # dropped instead, as the removed-member test below shows.
    row = await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    row.definition = {**row.definition, "task_ids": [str(uuid4())]}
    await session.flush()
    standard = await _read(client, benchmark)
    assert standard.status_code == 200, standard.text
    page = await client.get(url, headers=as_user(OWNER))
    assert page.status_code == 409, page.text
    assert "unavailable" in page.json()["detail"]
    current = await _settings(client, url)
    assert current["unavailable"] is True and current["editable"] is True
    assert current["task_ids"] == []
    after = await _read(client, benchmark)
    assert after.status_code == 200 and after.json() == standard.json()
    missing = await client.get(
        f"/custom-benchmarks/{uuid4()}/leaderboard/model-groups",
        headers=as_user(OWNER),
    )
    assert missing.status_code == 404


async def _drop_member(client, benchmark, kept, members):
    """Save the benchmark's member list as just *kept*, as the owner's editor does."""
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={
            "task_ids": [str(kept.task_id)],
            "expected_task_ids": [str(t.task_id) for t in members],
        },
    )
    assert response.status_code == 200, response.text


async def test_a_removed_member_leaves_the_model_groups_and_their_picker(
    client, session, users
):
    """A member the owner removes stops counting and is no longer offered, though it
    still has runs in the benchmark's run groups."""
    benchmark, versions, _runs = await seed_comparison_evidence(session)
    kept = versions[1][0]
    family = {
        str(t.task_id) for ts in versions.values() for t in ts if t.name == kept.name
    }
    url = _url(benchmark)
    settings = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    await _drop_member(client, benchmark, kept, versions[1])
    # The member change marked the setup's stored page; the worker rebuilds it.
    await rebuild_all_marked(worker_sessions(session))
    current = await _settings(client, url)
    assert current["unavailable"] is False
    assert [task["task_name"] for task in current["tasks"]] == [kept.name]
    assert len(current["task_ids"]) == 1 and current["task_ids"][0] in family
    page = await client.get(url, headers=as_user(OWNER))
    assert page.status_code == 200, page.text
    row = page.json()["items"][0]
    assert row["task_count"] == 1
    assert row["evidence"] and {e["task_id"] for e in row["evidence"]} <= family


async def test_a_model_setup_whose_tasks_all_left_reads_unavailable(
    client, session, users
):
    """A setup left with no task after its members were removed has nothing to
    compare, so it reads as unavailable rather than as an empty board."""
    benchmark, tasks = await _benchmark(session, 2)
    url = _url(benchmark)
    settings = await _settings(client, url)
    body = _body(settings, [_group()])
    body["task_ids"] = [str(tasks[0].task_id)]
    saved = await client.put(f"{url}/settings", headers=as_user(OWNER), json=body)
    assert saved.status_code == 200, saved.text
    await _drop_member(client, benchmark, tasks[1], tasks)
    page = await client.get(url, headers=as_user(OWNER))
    assert page.status_code == 409, page.text
    assert "left the benchmark" in page.json()["detail"]
    current = await _settings(client, url)
    assert current["unavailable"] is True and current["task_ids"] == []


@pytest.mark.parametrize("kind", ["standard", "model"])
async def test_a_board_whose_rounds_summed_retries_is_rebuilt(
    client, session, users, kind
):
    """The score worker's start marks a board, a model setup's too, whose usage rounds
    predate `retried` (their totals summed retries in), and the rebuild stores it."""
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import BOARD_PART
    from ge_api.services.analyze_stats import backfill_board_sections

    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, tasks[0], cost=0.1, tokens=(100, 20, 50), seconds=30)
    sessions = worker_sessions(session)
    stored = await _stored(client, session, benchmark, kind)
    setup = None if kind == "standard" else await _setup_row(session, benchmark)
    built = (AnalyzeBoardPart.board_id == stored.board_id) & (
        AnalyzeBoardPart.part == BOARD_PART
    )

    async def board():
        """The board's stored document part, read fresh."""
        return await session.scalar(
            sa.select(AnalyzeBoardPart)
            .where(built)
            .execution_options(populate_existing=True)
        )

    async def marked():
        """Whether the pass marked the board, and dirtied a model setup."""
        marks = await marks_of(session, [stored.board_id])
        if setup is None:
            return stored.board_id in marks
        await session.refresh(setup)
        return stored.board_id in marks and setup.dirty

    rounds = (await board()).content["usage"]["rounds"]
    assert rounds and all(r["retried"] == 0 for r in rounds)
    await backfill_board_sections(sessions)
    assert not await marked()
    part = await board()
    old = deepcopy(part.content)
    for row in old["usage"]["rounds"]:
        del row["retried"], row["retried_tasks"]
    # Its digest is the old content's, so the rebuild's part differs and is rewritten.
    part.content, part.digest = old, "before-retried"
    await session.flush()
    await backfill_board_sections(sessions)
    assert await marked()
    if setup is None:
        await rebuild_all_marked(sessions)
    else:
        await build_setup(session, setup)
    assert all("retried" in r for r in (await board()).content["usage"]["rounds"])
    await backfill_board_sections(sessions)
    assert not await marked()


async def _retried_task(session, benchmark, tasks, *, replacement_reward):
    """One task whose first attempt failed after spending (cost 5, 1000/100 tokens) and
    whose retry (cost 2, 200/20 tokens) is the counted attempt."""
    run = await _launch(session, benchmark, tasks, tasks)
    failed, _ = await _trial(
        session, run, tasks[0], reward=None, failed=True, tokens=(1000, 0, 100), cost=5
    )
    await _trial(
        session,
        run,
        tasks[0],
        reward=replacement_reward,
        tokens=(200, 0, 20),
        cost=2,
        retry_of=failed,
        member=False,
    )


@pytest.mark.parametrize("mode", ["revision", "group", "model"])
async def test_a_complete_round_leaves_out_a_tasks_retried_attempts(
    client, session, users, mode
):
    """A task's earlier retried attempt is in `retried_attempts`, not in the round."""
    benchmark, tasks = await _benchmark(session, 1)
    await _retried_task(session, benchmark, tasks, replacement_reward=1.0)
    row = (await _page(client, benchmark, mode))["items"][0]
    usage = row["usage"]
    assert row["completed_rounds"] == 1
    assert usage["retried_attempts"] == 1
    assert usage["per_round"]["cost_usd"] == pytest.approx(2)
    assert usage["per_round"]["total_tokens"] == pytest.approx(220)


@pytest.mark.parametrize("mode", ["revision", "group", "model"])
async def test_a_row_with_no_complete_round_leaves_out_retried_attempts(
    client, session, users, mode
):
    """The covered-tasks mean of a row short of a round counts each counted attempt."""
    benchmark, tasks = await _benchmark(session, 2)
    await _retried_task(session, benchmark, tasks, replacement_reward=1.0)
    row = (await _page(client, benchmark, mode))["incomplete"][0]
    usage = row["usage"]
    assert row["completed_rounds"] == 0
    assert usage["retried_attempts"] == 1
    assert usage["per_round"]["cost_usd"] == pytest.approx(2)
    assert usage["per_round"]["total_tokens"] == pytest.approx(220)


@pytest.mark.parametrize("kind", ["standard", "model"])
async def test_a_page_stored_before_retries_were_left_out_is_rebuilt(
    client, session, users, kind
):
    """The score worker's start marks a stored page whose rows lack `retried_attempts`
    (built when a round summed retried attempts), once; its rebuild stores the field."""
    from ge_api.services.analyze_stats import mark_pages_missing_row_fields

    benchmark, tasks = await _benchmark(session, 1)
    await _retried_task(session, benchmark, tasks, replacement_reward=1.0)
    sessions = worker_sessions(session)
    stored = await _stored(client, session, benchmark, kind)
    setup = None if kind == "standard" else await _setup_row(session, benchmark)

    async def marked():
        """Whether the pass marked the page's board, and dirtied a model setup."""
        marks = await marks_of(session, [stored.board_id])
        board = stored.board_id in marks and marks[stored.board_id][1] == "data"
        if setup is None:
            return board
        await session.refresh(setup)
        return board and setup.dirty

    def rows(page):
        """Every row the page stores; a model page lists a group in both sections."""
        return page["items"] + page["incomplete"]

    assert all(r["usage"]["retried_attempts"] == 1 for r in rows(stored.page))
    await mark_pages_missing_row_fields(sessions)
    assert not await marked()
    old = deepcopy(stored.page)
    for row in rows(old):
        del row["usage"]["retried_attempts"]
    stored.page = old
    await session.flush()
    await mark_pages_missing_row_fields(sessions)
    assert await marked()
    if setup is None:
        await rebuild_all_marked(sessions)
        await session.refresh(stored)
        page = stored.page
    else:
        await build_setup(session, setup)
        page = await setup_page(session, setup)
    assert all(r["usage"]["retried_attempts"] == 1 for r in rows(page))
    await mark_pages_missing_row_fields(sessions)
    assert not await marked()
