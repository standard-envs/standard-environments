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
    RunGroupAttemptExecution,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services.evaluation_config import round_identity_digest
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus

ADMIN = "dev-admin"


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
) -> Trial:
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
        evaluation_config_digest=round_identity_digest(config),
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
    return trial


async def _member(session, benchmark_id: UUID, like: Task, version: int = 1) -> Task:
    """A version of *like*'s lineage added to the benchmark's end, as an owner adds one;
    version 1 is a new task, a higher one the next version of *like* itself."""
    task = Task(
        org=like.org,
        name=like.name if version > 1 else f"{like.name}-added-{uuid4().hex[:6]}",
        version=version,
        digest=_digest(f"member-{uuid4()}"),
        archive_digest=_digest("member-archive"),
        contributor_id=OWNER,
        title="Member",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest=like.forked_from_digest,
    )
    session.add(task)
    await session.flush()
    last = await session.scalar(
        sa.select(sa.func.max(CustomBenchmarkTask.ordinal)).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id
        )
    )
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=(last or 0) + 1,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return task


async def _finish(session, group: dict) -> None:
    """Every child job of *group* finished, so Run again may start."""
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [UUID(child["job_id"]) for child in group["children"]]
            )
        )
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.commit()


async def _rerun(client, group: dict, key: str, user: str = OWNER):
    """POST Run again for *group* under *key* as *user*."""
    return await client.post(
        f"/run-groups/{group['group_id']}/rerun",
        json={"idempotency_key": key},
        headers=as_user(user),
    )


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
    assert columns["codex"]["judges"] == [
        {"backend": "claude-code", "model": "sonnet", "effort": "high"}
    ]
    assert columns["codex"]["task_default_judge"] is False
    best = {
        (cell["task_id"], cell["config_digest"])
        for cell in round_["cells"]
        if cell["best"]
    }
    assert best == {
        (str(forks[0].task_id), columns["codex"]["config_digest"]),
        (str(forks[1].task_id), columns["claude-code"]["config_digest"]),
    }
    assert round_["task_count"] == 2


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
    await _finish(session, first)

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
    added = await _member(session, benchmark_id, forks[0])
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-all-again")

    assert again.status_code == 202, again.text
    assert {child["task_id"] for child in again.json()["children"]} == {
        str(forks[0].task_id),
        str(added.task_id),
    }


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
    cells = {cell["task_id"]: cell for cell in errored}
    assert cells[str(forks[0].task_id)]["mean_reward"] == 1.0
    assert cells[str(forks[1].task_id)] | {"best": False} == {
        "task_id": str(forks[1].task_id),
        "config_digest": columns["claude-code"]["config_digest"],
        "mean_reward": None,
        "trial_count": 0,
        "error_count": 1,
        "best": False,
    }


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
    await _finish(session, first)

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
    stored.launch_request = {
        **stored.launch_request,
        "run": {**stored.launch_request["run"], "retired_field": True},
    }
    await session.commit()

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-stale-again"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "no longer fits the launch form" in refused.json()["detail"]


async def test_a_subset_that_held_every_member_stays_a_subset(
    client, session, users
) -> None:
    """The launch's own selection mode decides: a subset naming every member then
    reruns those tasks only, not a member added since."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(fork.task_id) for fork in forks]},
        "rerun-every-subset",
    )
    await _member(session, benchmark_id, forks[0])
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-every-subset-again")

    assert again.status_code == 202, again.text
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(fork.task_id) for fork in forks
    ]


async def test_a_retried_rerun_replays_before_members_are_read(
    client, session, users
) -> None:
    """A retry under the same key returns the group the first request made, even
    once the tasks it ran have left the benchmark."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-replay",
    )
    await _finish(session, first)
    again = await _rerun(client, first, "rerun-replay-again")
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == forks[0].task_id
        )
    )
    await session.commit()

    retried = await _rerun(client, first, "rerun-replay-again")

    assert retried.status_code == 202, retried.text
    assert retried.json()["group_id"] == again.json()["group_id"]


async def test_run_again_waits_for_every_task_to_finish(client, session, users) -> None:
    """A run with a task still going is refused, so no paid work starts twice."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-running")

    refused = await _rerun(client, first, "rerun-running-again")

    assert refused.status_code == 409, refused.text
    assert "still going" in refused.json()["detail"]


async def test_only_the_submitter_reruns_a_run_with_stored_credentials(
    client, session, users
) -> None:
    """An admin may read another user's run, but its stored credentials are the
    submitter's, so the admin's Run again is refused with the reason."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-credentialed")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = {
        **stored.launch_request,
        "run": {**stored.launch_request["run"], "credential_id": str(uuid4())},
    }
    await session.commit()
    await _finish(session, first)

    refused = await _rerun(client, first, "rerun-admin", user=ADMIN)

    assert refused.status_code == 403, refused.text
    assert "only they can run it again" in refused.json()["detail"]


async def test_only_the_submitter_reruns_a_run_given_a_credential_it_did_not_name(
    client, session, users
) -> None:
    """A launch that names no credential may still be given one, recorded on the
    group; that is the submitter's too, so an admin's Run again is refused."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-implicit")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None
    stored.judge_credential_id = uuid4()
    await session.commit()
    await _finish(session, first)

    refused = await _rerun(client, first, "rerun-implicit-admin", user=ADMIN)
    own = await _rerun(client, first, "rerun-implicit-own")

    assert refused.status_code == 403, refused.text
    assert "only they can run it again" in refused.json()["detail"]
    assert own.status_code == 202, own.text


async def test_rounds_show_only_the_groups_the_caller_may_read(
    client, session, users
) -> None:
    """An admin's run over the owner's benchmark is the admin's, so the owner's
    rounds leave it out while the admin's include it."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    owned = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-owner")
    response = await client.post(
        "/run-groups",
        json=_request(benchmark_id, {"mode": "all"}, "rounds-admin"),
        headers=as_user(ADMIN),
    )
    assert response.status_code == 202, response.text
    await session.commit()

    owner_view = await _rounds(client, benchmark_id)
    admin_view = await client.get(
        f"/custom-benchmarks/{benchmark_id}/rounds", headers=as_user(ADMIN)
    )

    assert [round_["group_id"] for round_ in owner_view] == [owned["group_id"]]
    assert len(admin_view.json()["rounds"]) == 2


async def test_two_versions_of_one_task_keep_their_own_cells(
    client, session, users
) -> None:
    """Rows are task versions: two versions of one `org/name` in one round keep their
    own cells, sharing only the key that lines rounds up."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    second = await _member(session, benchmark_id, forks[0], version=2)
    await session.commit()
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-versions")
    jobs = await _jobs(group)
    codex = _config("codex", "gpt-5.4")
    await _score(session, jobs[forks[0].task_id], forks[0], codex, 1.0)
    await _score(session, jobs[second.task_id], second, codex, 0.0)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    assert [task["key"] for task in round_["tasks"]] == [
        f"{forks[0].org}/{forks[0].name}"
    ] * 2
    means = {cell["task_id"]: cell["mean_reward"] for cell in round_["cells"]}
    assert means == {str(forks[0].task_id): 1.0, str(second.task_id): 0.0}


async def test_a_rounds_task_rows_are_capped_while_its_means_cover_every_task(
    client, session, users, monkeypatch
) -> None:
    """Past the row cap a round lists its first tasks and their cells, says how many it
    ran, and still means every task's cell into its columns."""
    from ge_api.services import benchmark_rounds

    monkeypatch.setattr(benchmark_rounds, "MAX_ROUND_TASKS", 1)
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-capped")
    jobs = await _jobs(group)
    codex = _config("codex", "gpt-5.4")
    await _score(session, jobs[forks[0].task_id], forks[0], codex, 1.0)
    await _score(session, jobs[forks[1].task_id], forks[1], codex, 0.0)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    assert round_["task_count"] == 2
    assert [task["task_id"] for task in round_["tasks"]] == [str(forks[0].task_id)]
    assert [cell["task_id"] for cell in round_["cells"]] == [str(forks[0].task_id)]
    [column] = round_["columns"]
    assert column["mean_reward"] == 0.5 and column["scored_task_count"] == 2


async def test_a_capped_round_returns_only_its_own_tasks_cells(
    client, session, users, monkeypatch
) -> None:
    """Each round's cells are its own listed tasks': a task another round lists, cut
    from this one by the cap, brings no cell without a row."""
    from ge_api.services import benchmark_rounds

    monkeypatch.setattr(benchmark_rounds, "MAX_ROUND_TASKS", 1)
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    whole = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-own-whole")
    later = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[1].task_id)]},
        "rounds-own-later",
    )
    codex = _config("codex", "gpt-5.4")
    for group in (whole, later):
        jobs = await _jobs(group)
        for fork in forks:
            if fork.task_id in jobs:
                await _score(session, jobs[fork.task_id], fork, codex, 1.0)
    await session.commit()

    rounds = {
        round_["group_id"]: round_ for round_ in await _rounds(client, benchmark_id)
    }

    cut = rounds[whole["group_id"]]
    assert [task["task_id"] for task in cut["tasks"]] == [str(forks[0].task_id)]
    assert [cell["task_id"] for cell in cut["cells"]] == [str(forks[0].task_id)]
    assert cut["columns"][0]["scored_task_count"] == 2
    assert [cell["task_id"] for cell in rounds[later["group_id"]]["cells"]] == [
        str(forks[1].task_id)
    ]


async def test_a_round_scores_only_its_current_executions(
    client, session, users
) -> None:
    """A retried task's superseded job keeps its trials, but only the replacement's
    reach the round's cell and column mean."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-retried")
    [old_job] = (await _jobs(group)).values()
    source = await session.get(JobSubmission, old_job)
    assert source is not None
    source.status = source.terminal_status = RunStatus.FAILED
    source.failure_stage, source.failure_reason = "agent", "model_execution"
    source.failure_retryable = False
    await session.commit()
    retried = await client.post(
        f"/run-groups/{group['group_id']}/retry",
        json={
            "idempotency_key": "rounds-retried-1",
            "reason_codes": ["platform_failure"],
            "max_replacements": 4,
        },
        headers=as_user(OWNER),
    )
    assert retried.status_code == 202, retried.text
    new_job = UUID(retried.json()["replacement_job_ids"][0])
    codex = _config("codex", "gpt-5.4")
    await _score(session, old_job, forks[0], codex, 0.0)
    await _score(session, new_job, forks[0], codex, 1.0)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    [cell] = round_["cells"]
    assert (cell["mean_reward"], cell["trial_count"]) == (1.0, 1)
    assert round_["columns"][0]["mean_reward"] == 1.0


async def test_a_round_says_while_its_scores_can_still_change(
    client, session, users
) -> None:
    """A round reads as running until every task has finished, so a page knows to
    read it again."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-running")
    await session.commit()

    [going] = await _rounds(client, benchmark_id)
    await _finish(session, group)
    [done] = await _rounds(client, benchmark_id)

    assert (going["running"], done["running"]) == (True, False)


async def test_a_rerun_key_names_one_rerun_of_one_run(client, session, users) -> None:
    """A key replays only the rerun of the run it was sent for: on another run it
    reruns that run, and it never answers with a first launch that used the key."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "shared-key",
    )
    second = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[1].task_id)]},
        "rerun-key-second",
    )
    await _finish(session, first)
    await _finish(session, second)

    of_first = await _rerun(client, first, "shared-key")
    of_second = await _rerun(client, second, "shared-key")
    replayed = await _rerun(client, second, "shared-key")

    assert of_first.status_code == 202 and of_second.status_code == 202
    ids = {first["group_id"], of_first.json()["group_id"], of_second.json()["group_id"]}
    assert len(ids) == 3
    assert [child["task_id"] for child in of_second.json()["children"]] == [
        str(forks[1].task_id)
    ]
    assert replayed.json()["group_id"] == of_second.json()["group_id"]


async def test_a_blank_rerun_key_is_refused(client, session, users) -> None:
    """A key of only whitespace is a validation error, as on every launch form."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-blank")
    await _finish(session, first)

    refused = await _rerun(client, first, " ")

    assert refused.status_code == 422, refused.text
    assert "must not be blank" in refused.text


async def test_run_again_waits_for_the_automatic_retry_decision(
    client, session, users
) -> None:
    """A failed task the scheduler may still replace is not finished: Run again waits
    for its decision, so the replacement and a rerun never both run."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-undecided")
    [job_id] = (await _jobs(first)).values()
    source = await session.get(JobSubmission, job_id)
    assert source is not None
    source.status = source.terminal_status = RunStatus.FAILED
    source.failure_stage, source.failure_reason = "agent", "runner_transport"
    source.failure_retryable = True
    await session.commit()

    undecided = await _rerun(client, first, "rerun-undecided-1")
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == UUID(first["group_id"]))
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    decided = await _rerun(client, first, "rerun-undecided-2")

    assert undecided.status_code == 409, undecided.text
    assert "may yet retry a failed task" in undecided.json()["detail"]
    assert decided.status_code == 202, decided.text


async def test_a_subset_rerun_keeps_one_member_per_task_it_ran(
    client, session, users
) -> None:
    """A benchmark may hold two versions of one name: a subset that ran one of them
    reruns that one, and never widens to the other."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    await _member(session, benchmark_id, forks[0], version=2)
    await session.commit()
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-one-version",
    )
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-one-version-again")

    assert again.status_code == 202, again.text
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(forks[0].task_id)
    ]


async def test_a_round_is_running_until_its_results_are_ingested(
    client, session, users
) -> None:
    """The runner's terminal status lands before the results are read in: until the
    job's own status is final the round still reads as running and is not rerun."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-ingesting")
    [job_id] = (await _jobs(group)).values()
    source = await session.get(JobSubmission, job_id)
    assert source is not None
    source.status, source.terminal_status = RunStatus.RUNNING, RunStatus.SUCCEEDED
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)
    early = await _rerun(client, group, "rounds-ingesting-again")

    assert round_["running"] is True
    assert early.status_code == 409, early.text


async def test_a_trial_regraded_on_its_own_keeps_its_cell(
    client, session, users
) -> None:
    """A regrade outside the group leaves the slot on its first job: the cell follows
    the trial to its successful replacement instead of losing its score."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-regraded")
    [job_id] = (await _jobs(group)).values()
    codex = _config("codex", "gpt-5.4")
    first = await _score(session, job_id, forks[0], codex, 0.0)
    regrade = JobSubmission(
        job_id=uuid4(),
        env=[],
        credentials=[],
        submitted_by=OWNER,
        kind="harbor_run",
        retry_of_trial_id=first.trial_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={},
    )
    session.add(regrade)
    await session.flush()
    await _score(session, regrade.job_id, forks[0], codex, 1.0)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    [cell] = round_["cells"]
    assert (cell["mean_reward"], cell["trial_count"]) == (1.0, 1)
    assert round_["columns"][0]["mean_reward"] == 1.0


async def test_a_column_names_every_judge_its_tasks_ran_under(
    client, session, users
) -> None:
    """A config's digest leaves the judge out, so two tasks of one column may be
    judged differently: the column names both, and says when one used its default."""
    benchmark_id, forks = await _custom_benchmark(session, count=3)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-judges")
    jobs = await _jobs(group)
    codex = _config("codex", "gpt-5.4")
    other = {
        **codex,
        "judge": {"backend": "codex", "model": "gpt-5.4", "effort": "low"},
    }
    default = {key: value for key, value in codex.items() if key != "judge"}
    for fork, config in zip(forks, (codex, other, default), strict=True):
        await _score(session, jobs[fork.task_id], fork, config, 1.0)
    await session.commit()

    [round_] = await _rounds(client, benchmark_id)

    [column] = round_["columns"]
    assert column["scored_task_count"] == 3
    assert sorted(judge["backend"] for judge in column["judges"]) == [
        "claude-code",
        "codex",
    ]
    assert column["task_default_judge"] is True


async def test_a_job_that_runs_several_slots_is_joined_to_its_trials_once(
    client, session, users
) -> None:
    """One job runs every attempt slot of its task: the rounds read lists it once, so
    its trials are not multiplied by its slots before they are aggregated."""
    from ge_api.db.tables import RunGroupAttemptSlot
    from ge_api.services.benchmark_rounds import current_jobs

    benchmark_id, _ = await _custom_benchmark(session, count=2)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rounds-slots")
    group_id = UUID(group["group_id"])

    slots = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
    )
    listed = await session.scalar(
        sa.select(sa.func.count()).select_from(current_jobs([group_id]))
    )

    assert slots == 4 and listed == 2
