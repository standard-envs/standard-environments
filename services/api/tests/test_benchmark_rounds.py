"""A custom benchmark's rounds side by side, and Run again over its current tasks."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from test_run_groups_custom_source import OWNER, STRANGER, _custom_benchmark, _request

from ge_api.db.tables import (
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    RunGroup,
    Task,
    Trial,
    TrialReward,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.models.trial import RewardStatus


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _config(harness: str, model: str) -> dict:
    """An evaluation config as the ingest records it, under one judge."""
    return {
        "model_provider": "openai",
        "model_name": model,
        "harness": harness,
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
        "agent_options": {},
        "credential_source": "byo_api_key",
        "environment": {"type": "docker"},
        "judge": {"backend": "claude-code", "model": "sonnet", "effort": "high"},
    }


async def _launch(client, benchmark_id: UUID, selection: dict, key: str) -> dict:
    """POST a nop run group over the benchmark as its owner."""
    response = await client.post(
        "/run-groups",
        json=_request(benchmark_id, selection, key),
        headers=as_user(OWNER),
    )
    assert response.status_code == 202, response.text
    return response.json()


async def _score(
    session, job_id: UUID, task: Task, config: dict, reward: float | None
) -> None:
    """One trial of *task* under *config* in *job_id*, as ingest stores it; a None
    *reward* is a grading error."""
    if await session.get(Job, job_id) is None:
        session.add(Job(job_id=job_id, harbor_payload={}))
        await session.flush()
    finished = datetime(2026, 10, 11, tzinfo=UTC)
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=f"trial-{uuid4()}",
        started_at=finished - timedelta(minutes=1),
        finished_at=finished,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name=config["harness"],
        model_name=config["model_name"],
        evaluation_config=config,
        evaluation_config_digest=_digest(repr(sorted(config.items()))),
        submitted_by=OWNER,
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=reward,
            status=RewardStatus.SCORED,
        )
        if reward is not None
        else TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            status=RewardStatus.ERRORED,
            error="judge timed out",
            kind="timeout",
        )
    )
    await session.flush()


async def _jobs(group: dict) -> dict[UUID, UUID]:
    """Each task's child job in a launched group."""
    return {
        UUID(child["task_id"]): UUID(child["job_id"]) for child in group["children"]
    }


async def _rounds(client, benchmark_id: UUID) -> list[dict]:
    """The benchmark's rounds as its owner reads them."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark_id}/rounds", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    return response.json()["rounds"]


async def test_rounds_line_up_each_config_per_task_with_the_best_marked(
    client, session, users
) -> None:
    """One column per config the group's trials ran under; a task's highest cell and
    the highest column mean are marked best."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-one")
    jobs = {
        UUID(child["task_id"]): UUID(child["job_id"]) for child in group["children"]
    }
    codex, claude = _config("codex", "gpt-5.4"), _config("claude-code", "sonnet")
    for fork, (codex_reward, claude_reward) in zip(
        forks, [(1.0, 0.0), (0.0, 0.5)], strict=True
    ):
        await _score(session, jobs[fork.task_id], fork, codex, codex_reward)
        await _score(session, jobs[fork.task_id], fork, claude, claude_reward)
    await session.commit()

    response = await client.get(
        f"/custom-benchmarks/{benchmark_id}/rounds", headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    [round_] = response.json()["rounds"]
    assert round_["group_id"] == group["group_id"]
    assert [task["key"] for task in round_["tasks"]] == [
        f"{fork.org}/{fork.name}" for fork in forks
    ]
    columns = {column["harness"]: column for column in round_["columns"]}
    assert columns["codex"]["mean_reward"] == 0.5
    assert columns["claude-code"]["mean_reward"] == 0.25
    assert columns["codex"]["best"] is True and columns["claude-code"]["best"] is False
    assert columns["codex"]["judge"] == {
        "backend": "claude-code",
        "model": "sonnet",
        "effort": "high",
    }
    best = {
        (cell["task_key"], cell["config_digest"])
        for cell in round_["cells"]
        if cell["best"]
    }
    assert best == {
        (f"{forks[0].org}/{forks[0].name}", columns["codex"]["config_digest"]),
        (f"{forks[1].org}/{forks[1].name}", columns["claude-code"]["config_digest"]),
    }


async def test_rounds_are_the_owners_alone(client, session, users) -> None:
    """Another user's benchmark reads as not found."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)

    response = await client.get(
        f"/custom-benchmarks/{benchmark_id}/rounds", headers=as_user(STRANGER)
    )

    assert response.status_code == 404


async def test_run_again_replays_the_launch_over_the_benchmark_now(
    client, session, users
) -> None:
    """Run again submits the stored launch as a new group; a subset runs each task's
    current version, so the new round lines up with the old one by `org/name`."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-first",
    )
    # A private save mints the next version and repoints the benchmark to it.
    edited = Task(
        org=forks[0].org,
        name=forks[0].name,
        version=2,
        digest=_digest(f"edited-{uuid4()}"),
        archive_digest=_digest("edited-archive"),
        contributor_id=OWNER,
        title="Edited",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest=forks[0].forked_from_digest,
    )
    session.add(edited)
    await session.flush()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == forks[0].task_id)
        .values(task_id=edited.task_id, task_digest=edited.digest)
    )
    await session.commit()

    again = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-again"},
        headers=as_user(OWNER),
    )
    replayed = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-again"},
        headers=as_user(OWNER),
    )

    assert again.status_code == 202, again.text
    second = again.json()
    assert second["group_id"] != first["group_id"]
    assert [child["task_id"] for child in second["children"]] == [str(edited.task_id)]
    assert second["targets"] == first["targets"]
    assert second["n_attempts"] == first["n_attempts"]
    assert replayed.json()["group_id"] == second["group_id"]


async def test_run_again_of_a_whole_benchmark_runs_all_of_it(
    client, session, users
) -> None:
    """A group that ran every member runs every member again, added ones included."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-all")

    again = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-all-again"},
        headers=as_user(OWNER),
    )

    assert again.status_code == 202, again.text
    assert again.json()["selected_task_count"] == len(forks)


async def test_run_again_refuses_a_run_from_before_launches_were_kept(
    client, session, users
) -> None:
    """A group with no stored launch cannot be replayed exactly, so it is refused."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-legacy")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = None
    await session.commit()

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-legacy-again"},
        headers=as_user(OWNER),
    )
    hidden = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-stranger"},
        headers=as_user(STRANGER),
    )

    assert refused.status_code == 409, refused.text
    assert "before runs kept their launch" in refused.json()["detail"]
    assert hidden.status_code == 404
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 1


async def test_a_round_with_nothing_scored_has_no_columns_and_rounds_run_newest_first(
    client, session, users
) -> None:
    """A group whose trials have not landed is still a round, with no columns or best;
    a later subset round lists only its own tasks, ahead of it, and a limit keeps it."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-empty")
    second = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[1].task_id)]},
        "rounds-subset",
    )
    codex = _config("codex", "gpt-5.4")
    await _score(session, (await _jobs(second))[forks[1].task_id], forks[1], codex, 0.5)
    # Both launches share the test's transaction clock; the first ran a day earlier.
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == UUID(first["group_id"]))
        .values(created_at=RunGroup.created_at - timedelta(days=1))
    )
    await session.commit()

    newest, oldest = await _rounds(client, benchmark_id)
    limited = await client.get(
        f"/custom-benchmarks/{benchmark_id}/rounds?limit=1", headers=as_user(OWNER)
    )

    assert [newest["group_id"], oldest["group_id"]] == [
        second["group_id"],
        first["group_id"],
    ]
    assert [round_["group_id"] for round_ in limited.json()["rounds"]] == [
        second["group_id"]
    ]
    assert [task["key"] for task in newest["tasks"]] == [
        f"{forks[1].org}/{forks[1].name}"
    ]
    assert len(oldest["tasks"]) == 2
    assert oldest["columns"] == [] and oldest["cells"] == []
    [column] = newest["columns"]
    assert column["mean_reward"] == 0.5 and column["best"] is True


async def test_a_config_that_scored_fewer_tasks_is_never_best_overall(
    client, session, users
) -> None:
    """A target missing on a task, or whose trial errored there, is scored over fewer
    tasks; its higher mean over them does not beat a config that scored every task."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-missing")
    jobs = await _jobs(group)
    codex, claude = _config("codex", "gpt-5.4"), _config("claude-code", "sonnet")
    await _score(session, jobs[forks[0].task_id], forks[0], codex, 0.5)
    await _score(session, jobs[forks[1].task_id], forks[1], codex, 0.5)
    await _score(session, jobs[forks[0].task_id], forks[0], claude, 1.0)
    await _score(session, jobs[forks[1].task_id], forks[1], claude, None)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    columns = {column["harness"]: column for column in round_["columns"]}
    assert columns["claude-code"]["mean_reward"] == 1.0
    assert columns["claude-code"]["scored_task_count"] == 1
    assert columns["claude-code"]["best"] is False
    assert columns["codex"]["scored_task_count"] == 2
    assert columns["codex"]["best"] is True
    errored = [
        cell
        for cell in round_["cells"]
        if cell["config_digest"] == columns["claude-code"]["config_digest"]
    ]
    assert [cell["task_key"] for cell in errored] == [f"{forks[0].org}/{forks[0].name}"]


async def test_ties_are_all_best_and_a_cell_means_its_trials(
    client, session, users
) -> None:
    """Equal cells and equal column means are all marked best; two trials of one task
    under one config are one cell holding their mean."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-ties")
    job = (await _jobs(group))[forks[0].task_id]
    codex, claude = _config("codex", "gpt-5.4"), _config("claude-code", "sonnet")
    await _score(session, job, forks[0], codex, 1.0)
    await _score(session, job, forks[0], codex, 0.0)
    await _score(session, job, forks[0], claude, 0.5)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    assert all(column["best"] for column in round_["columns"])
    assert all(cell["best"] for cell in round_["cells"])
    trials = {cell["config_digest"]: cell for cell in round_["cells"]}
    codex_cell = next(cell for cell in trials.values() if cell["trial_count"] == 2)
    assert codex_cell["mean_reward"] == 0.5


async def test_run_again_refuses_when_none_of_its_tasks_is_left(
    client, session, users
) -> None:
    """A subset whose every task left the benchmark has nothing to run again."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-gone",
    )
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == forks[0].task_id
        )
    )
    await session.commit()

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-gone-again"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "none of the tasks this run ran" in refused.json()["detail"]


async def test_run_again_refuses_a_stored_launch_the_form_no_longer_takes(
    client, session, users
) -> None:
    """A launch stored under an older form is refused, never a server error."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-stale")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = {**stored.launch_request, "retired_field": True}
    await session.commit()

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-stale-again"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "no longer fits the launch form" in refused.json()["detail"]
