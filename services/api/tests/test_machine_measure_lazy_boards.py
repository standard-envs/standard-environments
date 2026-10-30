"""Lazy board rebuilds preserve captured machine roles and their raw evidence."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from test_analyze_board import _boards
from test_analyze_board import _read as _read_board
from test_analyze_board_public import _board as _public_board
from test_analyze_board_public import _group as _public_group
from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _benchmark, _trial
from test_dataset_reads_api import _member, _publication
from test_machine_measure_roles import _bind
from test_stored_leaderboard_page import _body, _live

from ge_api.db.tables import AnalyzeBoardPart, AnalyzeGroupStats
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.testing import as_user, drain_score_queue, worker_sessions


def _assert_measures(document, tasks, expected, expected_outcomes):
    """Check raw roles, quality-only rewards, retained usage and execution outcomes."""
    raw = {row["trial_id"]: row for row in document["machine_measures"]}
    assert set(raw) == set(expected)
    for trial_id, (role, value, status, executed, grading, root) in expected.items():
        row = raw[trial_id]
        assert (row["source"], row["role"], row["value"], row["status"]) == (
            "machine",
            role,
            value,
            status,
        )
        assert row["executed_task_digest"] == executed
        assert row["grading_task_digest"] == grading
        assert row["root_trial_id"] == root
    integrity = sum(row["role"] == "execution_integrity" for row in raw.values())
    assert document["machine_measure_coverage"] == {
        "execution_integrity": integrity,
        "task_score": len(raw) - integrity,
    }
    rewards = [row for row in document["cells"] if row["key"] == "reward"]
    assert [(row["task"], row["mean"], row["n"]) for row in rewards] == [
        (f"{tasks[1].org}/{tasks[1].name}", 0.4, 1)
    ]
    usage = {
        row["task"]: row["mean"]
        for row in document["cells"]
        if row["key"] == "uncached_input_tokens"
    }
    assert usage == {
        f"{tasks[0].org}/{tasks[0].name}": 600.0,
        f"{tasks[1].org}/{tasks[1].name}": 1500.0,
    }
    outcomes = {row["outcome_class"]: row["trials"] for row in document["outcomes"]}
    assert outcomes == expected_outcomes


def _assert_page(page, expected):
    """Mixed machine roles preserve completed coverage without numeric quality."""
    assert page["items"] == []
    [row] = page["incomplete"]
    assert row["completed_rounds"] == 1
    assert row["mean_score"] is None and row["pass_at_k"] == {}
    assert row["machine_measure_coverage"] == {
        "execution_integrity": 1,
        "task_score": 1,
    }
    assert {
        evidence["trial_id"]: (evidence["machine_result_role"], evidence["score"])
        for evidence in row["evidence"]
    } == expected


async def _assert_rest_parts(client, session, path, group_id, stored):
    """REST and the replicated document parts agree except viewer regrade counts."""
    parts = list(
        await session.execute(
            sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.content).where(
                AnalyzeBoardPart.board_id == stored.board_id
            )
        )
    )
    assert analyze_parts.MARK not in {part for part, _ in parts}
    assert analyze_parts.assemble(parts) == stored.document
    response = await client.get(
        path, params={"group_id": str(group_id)}, headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    board = body["board"]
    board["stats"].pop("regrades")
    assert board == stored.document
    assert body["scores_updating"] is False


async def _replacement_grade(session, group, task, source, original):
    """Match the native replacement grading's task, source, purpose and retry edge."""
    later = FINISHED + timedelta(days=1)
    job, trial = await _trial(
        session, group, task, reward=0.9, member=False, finished_at=later
    )
    job.retry_of_trial_id = original.trial_id
    job.source_agent_job_id = source.job_id
    job.grading_purpose = "replace"
    job.submitted_at = later
    await session.flush()
    return trial


@pytest.mark.parametrize("regrade", [False, True])
async def test_private_mixed_roles_survive_lazy_stored_rebuild(
    client, session, users, monkeypatch, regrade
):
    """A marked page rebuild retains roles, failures and original execution usage."""
    session.info["score_projector"] = False
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    await _bind(session, group, tasks[0])
    source, original = await _trial(
        session, group, tasks[0], reward=1.0, tokens=(1000, 400, 200)
    )
    source.submitted_at = FINISHED
    _, numeric = await _trial(
        session, group, tasks[1], reward=0.4, tokens=(2000, 500, 400)
    )
    await drain_score_queue(session)
    [before] = await _boards(session, benchmark)
    failed_job, failed = await _trial(
        session, group, tasks[0], reward=None, failed=True
    )
    assert failed_job.status.value == "failed"
    assert failed.exception_type == "RuntimeError"
    current = original
    if regrade:
        current = await _replacement_grade(session, group, tasks[0], source, original)
    await drain_score_queue(session, rebuild=False)
    marks = await analyze_parts.marks_of(session, [before.board_id])
    assert marks[before.board_id][1] == analyze_parts.DATA
    assert (
        await analyze_parts.read_document(session, before.board_id) == before.document
    )
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert (
        await session.scalar(
            sa.select(AnalyzeGroupStats.scores_updating).where(
                AnalyzeGroupStats.board_id == before.board_id
            )
        )
        is True
    )
    stale = await _read(client, benchmark, group_id=str(LEGACY_GROUP_ID))
    assert stale.status_code == 200, stale.text
    assert stale.json()["scores_updating"] is True
    assert stale.json()["computed_at"] is not None
    stale_board = await _read_board(client, benchmark)
    assert stale_board.status_code == 200, stale_board.text
    assert stale_board.json()["scores_updating"] is True
    assert (
        stale_board.json()["board"]["machine_measures"]
        == before.document["machine_measures"]
    )
    await analyze_stats.rebuild_benchmark(
        worker_sessions(session), benchmark.benchmark_id
    )
    [after] = await _boards(session, benchmark)
    assert after.board_id == before.board_id
    assert await analyze_parts.marks_of(session, [after.board_id]) == {}
    assert (
        await session.scalar(
            sa.select(AnalyzeGroupStats.scores_updating).where(
                AnalyzeGroupStats.board_id == after.board_id
            )
        )
        is False
    )
    expected = {
        str(current.trial_id): (
            "execution_integrity",
            0.9 if regrade else 1.0,
            "scored",
            original.task_digest,
            current.task_digest,
            str(original.trial_id),
        ),
        str(numeric.trial_id): (
            "task_score",
            0.4,
            "scored",
            numeric.task_digest,
            numeric.task_digest,
            str(numeric.trial_id),
        ),
        str(failed.trial_id): (
            "execution_integrity",
            None,
            "void",
            failed.task_digest,
            failed.task_digest,
            str(failed.trial_id),
        ),
    }
    _assert_measures(after.document, tasks, expected, {"scored": 2, "void": 1})
    await _assert_rest_parts(
        client,
        session,
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze",
        LEGACY_GROUP_ID,
        after,
    )
    stored = await _read(client, benchmark, group_id=str(LEGACY_GROUP_ID))
    live = await _live(client, monkeypatch, benchmark, group_id=str(LEGACY_GROUP_ID))
    assert _body(stored) == _body(live)
    assert stored.json()["computed_at"] is not None
    assert stored.json()["scores_updating"] is False
    _assert_page(
        stored.json(),
        {
            str(current.trial_id): ("execution_integrity", 0.9 if regrade else 1.0),
            str(numeric.trial_id): ("task_score", 0.4),
        },
    )


async def test_public_regrade_keeps_output_roles_through_lazy_board_rebuild(
    client, session, users
):
    """A public rebuild retains the output's frozen role and usage after a regrade."""
    session.info["score_projector"] = False
    dataset = await _publication(
        session, name="lazy-role-pool", seed="lazy-role", task_count=2
    )
    tasks = [
        await _member(session, dataset, ordinal=index, seed="lazy-role")
        for index in range(2)
    ]
    public_group = await _public_group(session, dataset, tasks)
    benchmark, _ = await _benchmark(session, 0)
    group = await _launch(session, benchmark, tasks, tasks)
    await _bind(session, group, tasks[0])
    source, original = await _trial(
        session, group, tasks[0], reward=1.0, tokens=(1000, 400, 200)
    )
    source.submitted_at = FINISHED
    _, numeric = await _trial(
        session, group, tasks[1], reward=0.4, tokens=(2000, 500, 400)
    )
    await drain_score_queue(session)
    before = await _public_board(session, dataset, public_group)
    current = await _replacement_grade(session, group, tasks[0], source, original)
    await drain_score_queue(session, rebuild=False)
    assert (await analyze_parts.marks_of(session, [before.board_id]))[before.board_id][
        1
    ] == analyze_parts.DATA
    path = f"/datasets/{dataset}/analyze"
    status = await client.get(
        f"{path}/status", params={"group_id": str(public_group)}, headers=as_user(OWNER)
    )
    assert status.status_code == 200, status.text
    assert status.json()["scores_updating"] is True
    assert (
        await analyze_parts.read_document(session, before.board_id) == before.document
    )
    await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    after = await _public_board(session, dataset, public_group)
    assert after.board_id == before.board_id
    assert await analyze_parts.marks_of(session, [after.board_id]) == {}
    _assert_measures(
        after.document,
        tasks,
        {
            str(current.trial_id): (
                "execution_integrity",
                0.9,
                "scored",
                original.task_digest,
                current.task_digest,
                str(original.trial_id),
            ),
            str(numeric.trial_id): (
                "task_score",
                0.4,
                "scored",
                numeric.task_digest,
                numeric.task_digest,
                str(numeric.trial_id),
            ),
        },
        {"scored": 2},
    )
    await _assert_rest_parts(client, session, path, public_group, after)
    page = await client.get(
        f"/datasets/{dataset}/leaderboard/groups/{public_group}/leaderboard",
        headers=as_user(OWNER),
    )
    assert page.status_code == 200, page.text
    _assert_page(
        page.json(),
        {
            str(current.trial_id): ("execution_integrity", 0.9),
            str(numeric.trial_id): ("task_score", 0.4),
        },
    )
