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
    session, job_id: UUID, task: Task, config: dict, reward: float
) -> None:
    """One scored trial of *task* under *config* in *job_id*, as ingest stores it."""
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
    )
    await session.flush()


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
