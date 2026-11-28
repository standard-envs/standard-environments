"""Model-group round gap and completion read the stored model page while settled."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _children, _versioned_codex_launch
from test_private_round_completion_api import (
    _add_medium_row,
    _begin_second_round,
    _model_group,
    _private_source,
)
from test_round_completion_api import (  # noqa: F401 (stored_bundle is a fixture)
    _score,
    stored_bundle,
)

from ge_api.db.tables import (
    AnalyzeModelStats,
    CustomBenchmark,
    ScoreRefreshQueue,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import CampaignModelGroupRound
from ge_api.services import round_completion
from ge_api.services.analyze_parts import DATA, DEFINITION, mark_boards
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.leaderboard_model_groups import ModelGroupOwner
from ge_api.testing import as_user, statement_log, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

#: A CTE only the live model-group build sends, so a read without it used the store.
LIVE_MODEL_BUILD = "model_group_evidence"
#: Tables only the stored model-group read touches.
STORED_BENCHMARK_TABLE = "analyze_model_stats"
STORED_DATASET_TABLE = "analyze_dataset_model_stats"


async def _save_model_groups(
    client,
    base: str,
    groups: list[dict],
    *,
    user: str = USER,
    task_ids: list[str] | None = None,
    **params,
) -> None:
    """Save one or more model groups over the offered (or given) tasks."""
    settings = await client.get(
        f"{base}/settings", params=params, headers=as_user(user)
    )
    assert settings.status_code == 200, settings.text
    saved = await client.put(
        f"{base}/settings",
        params=params,
        json={
            "version": settings.json()["version"],
            "task_ids": task_ids
            if task_ids is not None
            else [task["task_id"] for task in settings.json()["tasks"]],
            "groups": groups,
        },
        headers=as_user(user),
    )
    assert saved.status_code == 200, saved.text


def _times(page) -> list:
    """Each attempt's completion time the page's rows carry."""
    return [e.completion_seconds for r in page.scored_rows for e in r.evidence]


async def _benchmark_setup(
    client, session, fake_catalogs, *, ranked: bool = False, reverse_tasks: bool = False
):
    """A private benchmark with a built, settled stored model-group page."""
    benchmark, tasks, children, request = await _private_source(
        client, session, fake_catalogs, count=3 if reverse_tasks else 2
    )
    groups = [_model_group()]
    target = groups[0]
    if ranked:
        await _begin_second_round(client, session, benchmark, children, request)
        await _add_medium_row(client, session, benchmark, request)
        second = _model_group(name="Mini medium", reasoning_effort="medium")
        groups.append(second)
        target = second
    task_ids = [str(task.task_id) for task in tasks]
    if reverse_tasks:
        task_ids = list(reversed(task_ids))
    base = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    await _save_model_groups(client, base, groups, task_ids=task_ids)
    await rebuild_all_marked(worker_sessions(session))
    return benchmark, tasks, target, task_ids


async def _gap_both_ways(
    session, owner: ModelGroupOwner, group_id: UUID, round_number: int, monkeypatch
):
    """Run `model_group_round_gap` normally, then with the stored read disabled."""
    seen = []
    real = round_completion._row_gap

    async def watch(session, page, *args, **kwargs):
        """Record the page passed to `_row_gap`, then compute the gap."""
        seen.append(page)
        return await real(session, page, *args, **kwargs)

    monkeypatch.setattr(round_completion, "_row_gap", watch)

    async def gap():
        """Read the target model group's round gap."""
        return await round_completion.model_group_round_gap(
            session,
            owner,
            model_group_id=group_id,
            round_number=round_number,
            missing_limit=20,
            missing_offset=0,
        )

    with statement_log(session) as stored_statements:
        from_store = await gap()
    with monkeypatch.context() as patch:
        patch.setattr(
            round_completion, "_stored_model_page", AsyncMock(return_value=None)
        )
        with statement_log(session) as live_statements:
            from_live = await gap()
    stored_page, live_page = seen
    return (
        (from_store, stored_statements, stored_page),
        (from_live, live_statements, live_page),
    )


@pytest.mark.parametrize("route", ["round-gap", "completion"])
async def test_a_stored_benchmark_model_page_answers_without_a_live_build(
    client, session, users, fake_catalogs, route
) -> None:
    """With a settled stored model page, both round-gap and completion skip the live
    model-group build and read from `analyze_model_stats`."""
    benchmark, _, group, _ = await _benchmark_setup(client, session, fake_catalogs)
    url = (
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups/{route}"
    )

    with statement_log(session) as statements:
        response = await client.get(
            url,
            params={"model_group_id": group["group_id"], "round_number": 1},
            headers=as_user(USER),
        )

    assert response.status_code == 200, response.text
    assert not [s for s in statements if LIVE_MODEL_BUILD in s]
    assert [s for s in statements if STORED_BENCHMARK_TABLE in s]


@pytest.mark.parametrize("ranked", [False, True])
async def test_stored_and_live_benchmark_model_page_give_one_round_gap(
    client, session, users, fake_catalogs, monkeypatch, ranked
) -> None:
    """Stored and live model-group reads return the exact same gap (round, missing
    tasks, saved order) for both an unranked row and the second of two ranked rows."""
    benchmark, tasks, target, task_ids = await _benchmark_setup(
        client, session, fake_catalogs, ranked=ranked, reverse_tasks=not ranked
    )
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    owner = ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)

    (
        (from_store, stored_statements, stored_page),
        (
            from_live,
            live_statements,
            live_page,
        ),
    ) = await _gap_both_ways(
        session, owner, UUID(target["group_id"]), 2 if ranked else 1, monkeypatch
    )

    assert not [s for s in stored_statements if LIVE_MODEL_BUILD in s]
    assert [s for s in stored_statements if STORED_BENCHMARK_TABLE in s]
    assert [s for s in live_statements if LIVE_MODEL_BUILD in s]
    assert any(time is not None for time in _times(stored_page))
    assert all(time is None for time in _times(live_page))
    expected_missing = (
        [tasks[1].task_id]
        if ranked
        else [UUID(tid) for tid in task_ids if tid != str(tasks[0].task_id)]
    )
    assert from_store.missing == expected_missing
    assert from_store.covered
    assert from_store == from_live


async def test_convertible_round_on_a_model_group_reads_the_stored_page(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Convert to Campaign (`convertible_round`) reads the settled stored model page
    and produces the same gap as a live rebuild."""
    benchmark, tasks, target, _ = await _benchmark_setup(client, session, fake_catalogs)
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
        .values(visibility="public", published_at=sa.func.now())
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    round_ref = CampaignModelGroupRound(
        kind="model_group", model_group_id=UUID(target["group_id"]), round_number=1
    )

    with statement_log(session) as stored_statements:
        from_store = await round_completion.convertible_round(
            session,
            principal,
            round_completion.TaskSource(custom_benchmark_id=benchmark.benchmark_id),
            round_ref,
            page_size=20,
        )
    with monkeypatch.context() as patch:
        patch.setattr(
            round_completion, "_stored_model_page", AsyncMock(return_value=None)
        )
        with statement_log(session) as live_statements:
            from_live = await round_completion.convertible_round(
                session,
                principal,
                round_completion.TaskSource(custom_benchmark_id=benchmark.benchmark_id),
                round_ref,
                page_size=20,
            )

    assert not [s for s in stored_statements if LIVE_MODEL_BUILD in s]
    assert [s for s in stored_statements if STORED_BENCHMARK_TABLE in s]
    assert [s for s in live_statements if LIVE_MODEL_BUILD in s]
    assert from_store.missing == [tasks[1].task_id]
    assert from_store == from_live


@pytest.mark.parametrize("kind", ["custom", "public"])
async def test_stored_and_live_dataset_model_page_give_one_round_gap(
    client, session, users, fake_catalogs, monkeypatch, kind
) -> None:
    """Dataset model groups (both `Yours` and `Public`) read their settled stored page
    with zero live build statements and match the live rebuild."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=3
    )
    created = await client.post(
        "/run-groups",
        json=request(
            f"dataset-model-{kind}",
            run={
                "harness_versions": {"codex": "0.155.0"},
                "agent_options": {"reasoning_effort": "high"},
            },
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    await _score(session, children[0], harness_version="0.155.0")
    dataset_id = request("unused")["dataset_id"]
    base = f"/datasets/{dataset_id}/leaderboard/model-groups"
    group = _model_group()
    reversed_ids = [str(child.task_id) for child in reversed(children)]
    editor = "dev-admin" if kind == "public" else USER
    await _save_model_groups(
        client, base, [group], user=editor, task_ids=reversed_ids, kind=kind
    )
    await rebuild_all_marked(worker_sessions(session))

    principal = Principal(
        user_id=USER, role=Role.ADMIN if kind == "public" else Role.CONTRIBUTOR
    )
    owner = ModelGroupOwner(UUID(dataset_id), principal, None, kind)
    (
        (from_store, stored_statements, stored_page),
        (
            from_live,
            live_statements,
            live_page,
        ),
    ) = await _gap_both_ways(session, owner, UUID(group["group_id"]), 1, monkeypatch)

    assert not [s for s in stored_statements if LIVE_MODEL_BUILD in s]
    assert [s for s in stored_statements if STORED_DATASET_TABLE in s]
    assert [s for s in live_statements if LIVE_MODEL_BUILD in s]
    assert any(time is not None for time in _times(stored_page))
    assert all(time is None for time in _times(live_page))
    expected_missing = [
        UUID(tid) for tid in reversed_ids if tid != str(children[0].task_id)
    ]
    assert from_store.missing == expected_missing
    assert from_store == from_live

    for route in ("round-gap", "completion"):
        with statement_log(session) as http_statements:
            response = await client.get(
                f"{base}/{route}",
                params={
                    "model_group_id": group["group_id"],
                    "round_number": 1,
                    "kind": kind,
                },
                headers=as_user(USER),
            )
        assert response.status_code == 200, response.text
        assert not [s for s in http_statements if LIVE_MODEL_BUILD in s]
        assert [s for s in http_statements if STORED_DATASET_TABLE in s]


async def _mark_data(session, boards) -> None:
    """Mark the model setup's board as updating, as a new score or run end does."""
    await mark_boards(session, list(await session.scalars(boards)), DATA)


async def _mark_definition(session, boards) -> None:
    """Mark the model setup's board as building after a definition change."""
    await mark_boards(session, list(await session.scalars(boards)), DEFINITION)


async def _fail_score_refresh(session, boards) -> None:
    """Leave a failed score refresh for a task family of the stored page."""
    covered = await session.scalar(
        sa.select(AnalyzeModelStats.task_ids).where(
            AnalyzeModelStats.board_id.in_(boards)
        )
    )
    task = await session.get(Task, covered[0])
    session.add(
        ScoreRefreshQueue(
            task_org=task.org, task_name=task.name, failed_at=sa.func.now()
        )
    )
    await session.flush()


@pytest.mark.parametrize("settle", [_mark_data, _mark_definition, _fail_score_refresh])
async def test_an_unsettled_model_group_board_falls_back_to_live(
    client, session, users, fake_catalogs, monkeypatch, settle
) -> None:
    """A model page that is updating, building, or stale falls back to the live build
    and returns the same round gap."""
    benchmark, tasks, target, _ = await _benchmark_setup(client, session, fake_catalogs)
    boards = sa.select(AnalyzeModelStats.board_id).where(
        AnalyzeModelStats.benchmark_id == benchmark.benchmark_id
    )
    await settle(session, boards)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    owner = ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)

    (from_path, path_statements, path_page), (from_live, _, _) = await _gap_both_ways(
        session, owner, UUID(target["group_id"]), 1, monkeypatch
    )

    assert [s for s in path_statements if LIVE_MODEL_BUILD in s]
    assert all(time is None for time in _times(path_page))
    assert from_path.missing == [tasks[1].task_id]
    assert from_path == from_live


async def test_a_reader_refused_the_stored_model_page_reads_live(
    client, session, users, fake_catalogs
) -> None:
    """When the owner's stored page covers a task the viewer cannot read, the viewer
    is refused the stored page and reads live without leaking hidden coverage."""
    benchmark, tasks, target, _ = await _benchmark_setup(client, session, fake_catalogs)
    private_task = Task(
        org="dev-lab",
        name=tasks[1].name,
        version=2,
        digest=f"sha256:2{'e' * 63}",
        archive_digest=f"sha256:2{'f' * 63}",
        contributor_id=USER,
        title="Owner-only v2",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(private_task)
    await session.flush()
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id="dev-reviewer",
            can_edit=False,
            granted_by=USER,
        )
    )
    # Add private_task to stored coverage task_ids so viewer_sees_every_task refuses it.
    await session.execute(
        sa.update(AnalyzeModelStats)
        .where(AnalyzeModelStats.benchmark_id == benchmark.benchmark_id)
        .values(
            task_ids=sa.func.array_append(
                AnalyzeModelStats.task_ids, private_task.task_id
            )
        )
    )
    await session.commit()

    url = (
        f"/custom-benchmarks/{benchmark.benchmark_id}"
        "/leaderboard/model-groups/round-gap"
    )
    with statement_log(session) as statements:
        response = await client.get(
            url,
            params={"model_group_id": target["group_id"], "round_number": 1},
            headers=as_user("dev-reviewer"),
        )

    assert response.status_code == 200, response.text
    assert [s for s in statements if LIVE_MODEL_BUILD in s]
    assert [t["task_id"] for t in response.json()["missing_tasks"]] == [
        str(tasks[1].task_id)
    ]


async def test_a_stored_page_scored_over_fewer_tasks_falls_back_to_live(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """When the requester sees an extra benchmark member the owner's stored page did
    not score (lower `task_count`), `_model_gap_page` falls back to live."""
    benchmark, tasks, target, _ = await _benchmark_setup(client, session, fake_catalogs)
    # Add a third private member owned by dev-admin (owner cannot see it, admin can).
    extra = Task(
        org="dev-lab",
        name="extra-admin-task",
        version=1,
        digest=f"sha256:3{'a' * 63}",
        archive_digest=f"sha256:3{'b' * 63}",
        contributor_id="dev-admin",
        title="Admin-only member",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(extra)
    await session.flush()
    from ge_api.db.tables import CustomBenchmarkTask

    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=2,
            task_id=extra.task_id,
            task_digest=extra.digest,
        )
    )
    await session.commit()
    # Owner rebuilds without seeing `extra` (follows_members=True): stored task_count=2.
    await rebuild_all_marked(worker_sessions(session))
    admin = Principal(user_id="dev-admin", role=Role.ADMIN)
    owner = ModelGroupOwner(benchmark.benchmark_id, admin, benchmark)

    (from_path, path_statements, path_page), (from_live, _, _) = await _gap_both_ways(
        session, owner, UUID(target["group_id"]), 1, monkeypatch
    )

    assert [s for s in path_statements if LIVE_MODEL_BUILD in s]
    assert all(time is None for time in _times(path_page))
    assert extra.task_id in from_path.missing
    assert from_path == from_live


async def test_a_stored_page_with_unknown_evidence_key_falls_back_to_live(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """When a settled stored page carries an evidence `task_key` outside the caller's
    `setup_families`, `_model_gap_page` falls back to live instead of miscounting."""
    benchmark, tasks, target, _ = await _benchmark_setup(client, session, fake_catalogs)
    # Rewrite stored evidence part to name an alien task_key with matching digest.
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import EVIDENCE, Part

    found = (
        await session.execute(
            sa.select(AnalyzeModelStats.board_id, AnalyzeModelStats.page).where(
                AnalyzeModelStats.benchmark_id == benchmark.benchmark_id
            )
        )
    ).one()
    board_id, stored_page = found
    assert stored_page is not None
    parts = list(
        await session.scalars(
            sa.select(AnalyzeBoardPart).where(
                AnalyzeBoardPart.board_id == board_id,
                AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
            )
        )
    )
    alien = str(UUID("00000000-0000-0000-0000-000000000099"))
    page = dict(stored_page)
    updated_items = []
    part_digests: dict[str, str] = {}
    for part in parts:
        content = [{**item, "task_key": alien} for item in part.content]
        rebuilt = Part(part.part, content)
        part.content = content
        part.digest = rebuilt.digest
        part_digests[part.part] = rebuilt.digest
    for item in page["items"]:
        copy = dict(item)
        if copy.get("evidence_part") in part_digests:
            copy["evidence_digest"] = part_digests[copy["evidence_part"]]
        updated_items.append(copy)
    page["items"] = updated_items
    await session.execute(
        sa.update(AnalyzeModelStats)
        .where(AnalyzeModelStats.board_id == board_id)
        .values(page=page)
    )
    await session.commit()

    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    owner = ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    (from_path, path_statements, path_page), (from_live, _, _) = await _gap_both_ways(
        session, owner, UUID(target["group_id"]), 1, monkeypatch
    )

    assert [s for s in path_statements if LIVE_MODEL_BUILD in s]
    assert all(time is None for time in _times(path_page))
    assert from_path.missing == [tasks[1].task_id]
    assert from_path == from_live
