"""Complete this round on a private benchmark's Standard rows and on model groups."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import comparison_document, store_groups
from run_groups_api_support import USER, _children, _versioned_codex_launch
from skill2env_support import stamp_historical_unapproved_tasks
from test_round_completion_api import (  # noqa: F401 (stored_bundle is a fixture)
    ROUND_DIGEST,
    _held_by_campaign,
    _score,
    _ungraded_trial,
    stored_bundle,
)

from ge_api.db.tables import (
    AnalyzeGroupStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    ScoreRefreshQueue,
    Task,
    TaskShare,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_stats, round_completion
from ge_api.services.analyze_parts import DATA, mark_boards
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.run_groups import execution_snapshot
from ge_api.testing import (
    as_user,
    build_benchmark_boards,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

#: A statement only the live group build sends, so a read that ran it was not stored.
LIVE_GROUP_BUILD = "group_filtered_evidence"
#: A table only the stored read touches, so a read without the live build used it.
STORED_PAGE_TABLE = "analyze_group_stats"

#: The digest a 0.156.1 attempt of the same model stores under; the CLI is identity.
NEWER_DIGEST = "sha256:" + "6" * 64
#: The digest the same model's medium-effort attempts store under: a second row.
MEDIUM_DIGEST = "sha256:" + "9" * 64


async def _private_source(client, session, fake_catalogs, *, count: int = 2):
    """A private benchmark over `count` accepted tasks, launched once through
    `POST /run-groups` on codex 0.155.0, whose first task scored."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=count
    )
    body = request(
        "private-round-source",
        run={
            "harness_versions": {"codex": "0.155.0"},
            "agent_options": {"reasoning_effort": "high"},
        },
    )
    benchmark = CustomBenchmark(
        owner_id=USER,
        name=f"private-round-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    tasks = []
    for ordinal, task_id in enumerate(body["selection"]["task_ids"]):
        task = await session.get(Task, UUID(task_id))
        assert task is not None
        tasks.append(task)
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()
    del body["dataset_id"]
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    created = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    await _score(session, children[0], harness_version="0.155.0")
    return benchmark, tasks, children, request


def _newer_version(task: Task) -> Task:
    """Version 2 of `task`'s family, with its own bundle, not yet added to a session."""
    return Task(
        org=task.org,
        name=task.name,
        version=2,
        digest="sha256:" + "7" * 64,
        archive_digest="sha256:" + "8" * 64,
        contributor_id=task.contributor_id,
        title=task.title,
        state=task.state,
        provenance=task.provenance,
        visibility=task.visibility,
    )


async def _hide_from_readers(session, task: Task, job_id: UUID) -> None:
    """Make `task` one a share reader cannot see: private, from an unapproved
    skill2env generation, as `task_access.shared_task` hides it."""
    from ge_api.db.tables.skill2env import (
        Skill2EnvGeneration,
        Skill2EnvSource,
        Skill2EnvTaskOrigin,
    )
    from ge_core.models.task import TaskVisibility

    task.visibility = TaskVisibility.PRIVATE
    source = Skill2EnvSource(owner_id=USER, manifest_digest=task.digest, snapshot={})
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job_id,
        source_id=source.source_id,
        owner_id=USER,
        idempotency_key=str(uuid4()),
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
        )
    )
    await stamp_historical_unapproved_tasks(session, task)


def _view_share(benchmark) -> CustomBenchmarkShare:
    """A view-only share of `benchmark` with the reviewer."""
    return CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id="dev-reviewer",
        can_edit=False,
        granted_by=USER,
    )


def _standard_url(benchmark, **params) -> tuple[str, dict]:
    """The private Standard completion route and its row identity."""
    return (
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/completion",
        {"configuration_id": ROUND_DIGEST, "round_number": 1, **params},
    )


async def _standard_page(client, benchmark) -> dict:
    """The benchmark's Standard leaderboard as its owner reads it."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        headers=as_user(USER),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_task_a_community_campaign_holds_is_not_planned(
    client, session, users, fake_catalogs
) -> None:
    """A live campaign on the benchmark holds the task it claimed out of the round's
    completion plan, so nobody pays for that task twice."""
    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    await _held_by_campaign(
        session, None, tasks[1].task_id, custom_benchmark_id=benchmark.benchmark_id
    )
    url, params = _standard_url(benchmark)

    plan = await client.get(url, params=params, headers=as_user(USER))

    assert plan.status_code == 409, plan.text
    assert "a campaign holds these tasks" in plan.text


async def test_a_running_completion_holds_its_tasks_only_for_the_model_it_runs(
    client, session, users, fake_catalogs
) -> None:
    """Another model's row on the same benchmark may still plan a task this caller's
    completion is running; the round's own model may not plan it twice."""
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import TaskSource, _tasks_in_flight
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(USER)
    )
    assert launched.status_code == 202, launched.text
    round_model = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    other_effort = round_model.model_copy(
        update={
            "reasoning_effort": "xhigh",
            "agent_options": {"reasoning_effort": "xhigh"},
        }
    )
    other_model = round_model.model_copy(update={"model_name": "gpt-5.5"})
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    held = await _tasks_in_flight(session, caller, source, round_model)

    assert set(held) == {tasks[1].task_id}
    assert await _tasks_in_flight(session, caller, source, other_effort) == {}
    assert await _tasks_in_flight(session, caller, source, other_model) == {}


async def test_a_running_completion_holds_only_rows_its_version_and_options_fill(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a running completion fills a pooled row that admits its version and
    no exact row at another; continuation is each task's own, so it is not compared."""
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import TaskSource, _tasks_in_flight
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(USER)
    )
    assert launched.status_code == 202, launched.text
    round_model = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    other_version = round_model.model_copy(update={"harness_version": "0.156.1"})
    continued = round_model.model_copy(
        update={
            "agent_options": {
                **round_model.agent_options,
                "continue_until_budget": True,
            }
        }
    )
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    assert await _tasks_in_flight(session, caller, source, other_version) == {}
    assert set(await _tasks_in_flight(session, caller, source, continued)) == {
        tasks[1].task_id
    }
    pooled = {"codex": ["0.156.1", round_model.harness_version]}
    held = await _tasks_in_flight(
        session, caller, source, other_version, admitted=pooled
    )
    assert set(held) == {tasks[1].task_id}


async def test_a_running_completion_holds_no_row_of_another_provider_overlay_or_list(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a completion fills no exact row under another provider or skill
    overlay, nor a pooled row whose model list for its version leaves the model out."""
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import TaskSource, _tasks_in_flight
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(USER)
    )
    assert launched.status_code == 202, launched.text
    round_model = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    other_provider = round_model.model_copy(update={"model_provider": "openrouter"})
    overlaid = round_model.model_copy(
        update={
            "agent_options": {
                **round_model.agent_options,
                "skill_overlay": f"sha256:{'a' * 64}",
            }
        }
    )
    version = round_model.harness_version
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    assert set(await _tasks_in_flight(session, caller, source, round_model)) == {
        tasks[1].task_id
    }
    assert await _tasks_in_flight(session, caller, source, other_provider) == {}
    assert await _tasks_in_flight(session, caller, source, overlaid) == {}
    assert (
        await _tasks_in_flight(
            session,
            caller,
            source,
            round_model,
            admitted={"codex": [version]},
            admitted_models={"codex": {version: [("openai", "gpt-5.5")]}},
        )
        == {}
    )


async def test_a_running_self_hosted_completion_holds_its_round_through_its_route(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a self-hosted completion targets the endpoint's `sh-` alias, so the
    running job's route model, the round's `self-hosted/` name, is what it fills."""
    from ge_api.db.tables import JobGatewayRoute, RunGroup
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import TaskSource, _tasks_in_flight
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(USER)
    )
    assert launched.status_code == 202, launched.text
    alias = "sh-a08ef901-unsloth-nvidia-nemotron-3.5-lightning-30b-ud-q4-k-xl"
    model = "self-hosted/unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    group = await session.get(RunGroup, UUID(launched.json()["group_id"]))
    run = {
        **group.launch_request["run"],
        "targets": [{"harness": "codex", "provider_model_id": alias}],
    }
    run.pop("agents", None), run.pop("models", None)
    group.launch_request = {**group.launch_request, "run": run}
    job_id = (await _children(session, launched))[0].job_id
    session.add(
        JobGatewayRoute(
            job_id=job_id,
            gateway_id="https://gateway.test",
            key_alias=f"ge-job-{job_id}",
            model=model,
            token_id=f"gateway-token-{job_id}",
            secret_ref=f"secret://gateway/{job_id}",
            funding_route="platform",
            deployment_alias=alias,
        )
    )
    await session.commit()
    round_model = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    provider, _, name = model.partition("/")
    self_hosted = round_model.model_copy(
        update={"model_provider": provider, "model_name": name}
    )
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    assert set(await _tasks_in_flight(session, caller, source, self_hosted)) == {
        tasks[1].task_id
    }
    assert await _tasks_in_flight(session, caller, source, round_model) == {}


async def test_a_pooled_row_holds_a_running_completion_of_any_option_it_merges(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a pooled row merges all options but effort, so a plain completion
    fills a round a continuation trial stands for; a run at another effort does not."""
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import TaskSource, _tasks_in_flight
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    launched = await client.post(
        "/run-groups", json=plan["requests"][0], headers=as_user(USER)
    )
    assert launched.status_code == 202, launched.text
    round_model = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    continued = round_model.model_copy(
        update={
            "agent_options": {
                **round_model.agent_options,
                "continue_until_budget": True,
            }
        }
    )
    other_effort = round_model.model_copy(
        update={
            "reasoning_effort": "xhigh",
            "agent_options": {"reasoning_effort": "xhigh"},
        }
    )
    pooled = {"codex": [round_model.harness_version]}
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    held = await _tasks_in_flight(session, caller, source, continued, admitted=pooled)

    assert set(held) == {tasks[1].task_id}
    assert (
        await _tasks_in_flight(session, caller, source, other_effort, admitted=pooled)
        == {}
    )


async def test_a_running_launch_naming_no_continuation_holds_either_exact_row(
    client, session, users, fake_catalogs
) -> None:
    """No launch names continuation, so each task decides and its trial may land in
    the exact row that continued or the one that did not."""
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import TaskSource, _tasks_in_flight
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    request = plan["requests"][0]
    assert "continue_until_budget" not in request["run"]
    launched = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert launched.status_code == 202, launched.text
    round_model = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    continued = round_model.model_copy(
        update={
            "agent_options": {
                **round_model.agent_options,
                "continue_until_budget": True,
            }
        }
    )
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    for row in (round_model, continued):
        held = await _tasks_in_flight(session, caller, source, row)
        assert set(held) == {tasks[1].task_id}


async def test_a_pooled_comparison_row_offers_only_versions_that_admit_its_model(
    client, session, users, fake_catalogs
) -> None:
    """A version whose model list leaves out the round's model could never count, so
    the plan does not offer it and refuses a pick of it; the others still launch."""
    benchmark, tasks, *_ = await _private_source(client, session, fake_catalogs)
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Pooled codex",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in tasks],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["0.155.0", "0.156.1"]},
                "harness_models": {"codex": {"0.156.1": [["openai", "gpt-5.5"]]}},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(USER),
    )
    assert page.status_code == 200, page.text
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )

    plan = await client.get(url, params=params, headers=as_user(USER))
    picked = await client.get(
        url, params={**params, "harness_version": "0.156.1"}, headers=as_user(USER)
    )

    assert plan.status_code == 200, plan.text
    assert plan.json()["harness_versions"] == ["0.155.0"]
    assert [r["selection"]["task_ids"] for r in plan.json()["requests"]] == [
        [str(tasks[1].task_id)]
    ]
    assert picked.status_code == 409
    assert "not a version this group admits" in picked.json()["detail"]


async def test_a_private_round_completion_launches_over_the_benchmark_and_fills_it(
    client, session, users, fake_catalogs
) -> None:
    """The plan names the benchmark and its missing member, pins the round's CLI, and
    its scored run completes the Standard round."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    [unfinished] = (await _standard_page(client, benchmark))["incomplete"]
    assert (unfinished["configuration_id"], unfinished["covered_tasks"]) == (
        ROUND_DIGEST,
        1,
    )
    gap = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/round-gap",
        params={"configuration_id": ROUND_DIGEST, "round_number": 1},
        headers=as_user(USER),
    )
    assert gap.status_code == 200, gap.text
    assert [task["task_id"] for task in gap.json()["missing_tasks"]] == [
        str(tasks[1].task_id)
    ]

    url, params = _standard_url(benchmark)
    plan = await client.get(url, params=params, headers=as_user(USER))

    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert (body["harness_versions"], body["harness_version"]) == (
        ["0.155.0"],
        "0.155.0",
    )
    [request] = body["requests"]
    assert request["custom_benchmark_id"] == str(benchmark.benchmark_id)
    assert request["dataset_id"] is None
    assert request["selection"]["task_ids"] == [str(tasks[1].task_id)]
    assert request["run"]["harness_versions"] == {"codex": "0.155.0"}
    launched = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert launched.status_code == 202, launched.text
    [child] = await _children(session, launched)
    assert execution_snapshot(child).targets == execution_snapshot(children[0]).targets
    again = await client.get(url, params=params, headers=as_user(USER))
    assert again.status_code == 409
    assert "still running" in again.json()["detail"]

    await _score(session, child, harness_version="0.155.0")

    page = await _standard_page(client, benchmark)
    assert page["incomplete"] == []
    [row] = page["items"]
    assert (row["configuration_id"], row["completed_rounds"]) == (ROUND_DIGEST, 1)


async def test_an_exact_round_refuses_another_cli_version(
    client, session, users, fake_catalogs
) -> None:
    """A Standard row is one exact setup, so its CLI version is not a choice."""
    benchmark, *_ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark, harness_version="0.156.1")

    response = await client.get(url, params=params, headers=as_user(USER))

    assert response.status_code == 409
    assert "keeps its CLI version" in response.json()["detail"]


async def test_a_round_that_is_not_the_rows_next_one_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """A stale panel asking for another round number is sent to refresh."""
    benchmark, *_ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark, round_number=2)

    response = await client.get(url, params=params, headers=as_user(USER))

    assert response.status_code == 409
    assert "refresh the leaderboard" in response.json()["detail"]


async def test_a_comparison_that_keeps_task_versions_separate_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """A new run forms its own partition there, so it could never fill the row."""
    benchmark, tasks, *_ = await _private_source(client, session, fake_catalogs)
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Separate versions",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in tasks],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["0.155.0"]},
                "task_versions": "separate",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    url, params = _standard_url(
        benchmark, configuration_id='["openai", "gpt-5.4-mini", "high"]'
    )

    response = await client.get(
        url, params={**params, "group_id": group_id}, headers=as_user(USER)
    )

    assert response.status_code == 409, response.text
    assert "keeps task versions separate" in response.json()["detail"]


# Review finding (module length) shown invalid: this repository has no module-length
# rule, and API feature suites live in one module per feature (test_jobs_api.py,
# test_credentials.py). CLAUDE.md Git rule 8 requires this note.
async def _stored_group(client, session, benchmark, **choices) -> str:
    """Save one comparison over the benchmark's tasks, `choices` replacing its fields,
    and store its board as the worker does; the group's id."""
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, harness_versions={"codex": ["0.155.0"]}, **choices
    )
    saved = await _save(client, benchmark, settings, group)
    assert saved.status_code == 200, saved.text
    await rebuild_all_marked(worker_sessions(session))
    return group["group_id"]


async def _unfinished_row(client, benchmark, group_id: str, *, ranked=False) -> dict:
    """The one unranked row of the group's stored page, or when `ranked` the second
    of its two ranked rows; the row has a round left to complete."""
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(USER),
    )
    assert page.status_code == 200, page.text
    assert page.json()["computed_at"] is not None
    rows = page.json()["items" if ranked else "incomplete"]
    assert len(rows) == (2 if ranked else 1)
    return rows[-1]


async def _launch_again(
    client, session, benchmark, request, key: str, effort: str
) -> list:
    """Launch the benchmark once more on codex 0.155.0 at `effort`; its jobs."""
    body = request(
        key,
        run={
            "harness_versions": {"codex": "0.155.0"},
            "agent_options": {"reasoning_effort": effort},
        },
    )
    del body["dataset_id"]
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    created = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert created.status_code == 202, created.text
    return await _children(session, created)


async def _begin_second_round(
    client, session, benchmark, children, request, effort="high", digest=ROUND_DIGEST
) -> None:
    """Finish the row's first round, then score one task of a second launch of it."""
    row = {"harness_version": "0.155.0", "effort": effort, "digest": digest}
    await _score(session, children[1], **row)
    [first, *_] = await _launch_again(
        client, session, benchmark, request, f"private-round-second-{effort}", effort
    )
    await _score(session, first, **row)


async def _add_medium_row(client, session, benchmark, request) -> None:
    """Take the same model at medium effort as far as the first row: round 1 done
    and one task of round 2 scored."""
    children = await _launch_again(
        client, session, benchmark, request, "private-round-medium", "medium"
    )
    await _score(
        session,
        children[0],
        harness_version="0.155.0",
        effort="medium",
        digest=MEDIUM_DIGEST,
    )
    await _begin_second_round(
        client, session, benchmark, children, request, "medium", MEDIUM_DIGEST
    )


@pytest.mark.parametrize("route", ["round-gap", "completion"])
async def test_a_stored_group_page_answers_round_completion_without_a_live_build(
    client, session, users, fake_catalogs, route
) -> None:
    """With a stored page its reader may use, the round's gap and plan run no
    statement of the live group build."""
    benchmark, *_ = await _private_source(client, session, fake_catalogs)
    group_id = await _stored_group(client, session, benchmark)
    row = await _unfinished_row(client, benchmark, group_id)

    with statement_log(session) as statements:
        response = await client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/{route}",
            params={
                "configuration_id": row["configuration_id"],
                "round_number": 1,
                "group_id": group_id,
            },
            headers=as_user(USER),
        )

    assert response.status_code == 200, response.text
    assert not [s for s in statements if LIVE_GROUP_BUILD in s]
    assert [s for s in statements if STORED_PAGE_TABLE in s]


def _lab_share(task_id: UUID, user_id: str) -> TaskShare:
    """The lab's share of its task version with `user_id`."""
    return TaskShare(task_id=task_id, user_id=user_id, granted_by="dev-lab")


async def test_a_reader_blind_to_a_task_a_stored_page_names_reads_their_gap_live(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The owner lost the saved version, so the page names the one a run holds; a share
    reader reads live until it is shared, then from store, and both give one answer."""
    benchmark, *_ = await _private_source(client, session, fake_catalogs, count=1)
    saved, held, newer = [
        Task(
            org="dev-lab",
            name="shared-task",
            version=version,
            digest=f"sha256:{version}{'a' * 63}",
            archive_digest=f"sha256:{version}{'b' * 63}",
            contributor_id="dev-lab",
            title="Shared task",
            visibility=TaskVisibility.SHARED,
        )
        for version in (1, 2, 3)
    ]
    session.add(saved)
    await session.flush()
    lost = _lab_share(saved.task_id, USER)
    member = CustomBenchmarkTask(
        benchmark_id=benchmark.benchmark_id,
        ordinal=1,
        task_id=saved.task_id,
        task_digest=saved.digest,
    )
    reader_share = _lab_share(saved.task_id, "dev-reviewer")
    session.add_all([lost, reader_share, member, _view_share(benchmark)])
    await session.commit()
    group_id = await _stored_group(client, session, benchmark)
    row = await _unfinished_row(client, benchmark, group_id)

    # The lab publishes v2 and v3 to the owner, then withdraws the saved v1 from them.
    session.add_all([held, newer])
    await session.flush()
    session.add_all([_lab_share(t.task_id, USER) for t in (held, newer)])
    await _launch(session, benchmark, [held], [held])
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == saved.task_id)
        .values(task_id=newer.task_id, task_digest=newer.digest)
    )
    await session.delete(lost)
    await session.commit()
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    page = await session.scalar(
        sa.select(AnalyzeGroupStats.page).where(
            AnalyzeGroupStats.group_id == UUID(group_id)
        )
    )
    assert str(held.task_id) in page["task_keys"]

    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/round-gap"
    params = {
        "configuration_id": row["configuration_id"],
        "round_number": 1,
        "group_id": group_id,
    }
    with statement_log(session) as unshared:
        live = await client.get(url, params=params, headers=as_user("dev-reviewer"))
    assert live.status_code == 200, live.text
    assert [s for s in unshared if LIVE_GROUP_BUILD in s]
    assert str(held.task_id) not in live.text

    session.add(_lab_share(held.task_id, "dev-reviewer"))
    await session.commit()
    # The grant queues the task's family, so the page reads as updating until rebuilt.
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    with statement_log(session) as shared:
        stored = await client.get(url, params=params, headers=as_user("dev-reviewer"))
    assert stored.status_code == 200, stored.text
    assert not [s for s in shared if LIVE_GROUP_BUILD in s]
    assert [s for s in shared if STORED_PAGE_TABLE in s]

    with monkeypatch.context() as patch:
        patch.setattr(
            round_completion, "stored_leaderboard_page", AsyncMock(return_value=None)
        )
        with statement_log(session) as forced:
            built = await client.get(
                url, params=params, headers=as_user("dev-reviewer")
            )
    assert built.status_code == 200, built.text
    assert [s for s in forced if LIVE_GROUP_BUILD in s]
    assert stored.json() == built.json()


async def _reversed_group(client, session, fake_catalogs):
    """A stored group saved in descending id order over four members; the benchmark, the
    saved task ids, the id of the one task that ran, and the group's id."""
    benchmark, tasks, *_ = await _private_source(
        client, session, fake_catalogs, count=1
    )
    ids = sorted(uuid4() for _ in range(3))
    for ordinal, task_id in enumerate(ids, start=1):
        task = Task(
            task_id=task_id,
            org="dev-lab",
            name=f"ordered-{ordinal}",
            version=1,
            digest=f"sha256:{ordinal}{'c' * 63}",
            archive_digest=f"sha256:{ordinal}{'d' * 63}",
            contributor_id=USER,
            title="Ordered task",
            visibility=TaskVisibility.SHARED,
        )
        session.add(task)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()
    saved = [str(i) for i in sorted([tasks[0].task_id, *ids], reverse=True)]
    group_id = await _stored_group(client, session, benchmark, task_ids=saved)
    return benchmark, saved, str(tasks[0].task_id), group_id


async def _missing_ids(client, benchmark, group_id: str) -> list[str]:
    """The task ids the round gap of the group's one unranked row lists, in order."""
    row = await _unfinished_row(client, benchmark, group_id)
    gap = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/round-gap",
        params={
            "configuration_id": row["configuration_id"],
            "round_number": 1,
            "group_id": group_id,
        },
        headers=as_user(USER),
    )
    assert gap.status_code == 200, gap.text
    return [task["task_id"] for task in gap.json()["missing_tasks"]]


async def test_a_stored_group_lists_its_task_keys_in_saved_order(
    client, session, users, fake_catalogs
) -> None:
    """A group saved in descending id order, against its members' ascending one, stores
    its task keys as saved, and the round gap lists the missing tasks in that order."""
    benchmark, saved, ran, group_id = await _reversed_group(
        client, session, fake_catalogs
    )

    page = await session.scalar(
        sa.select(AnalyzeGroupStats.page).where(
            AnalyzeGroupStats.group_id == UUID(group_id)
        )
    )

    assert page["task_keys"] == saved
    assert await _missing_ids(client, benchmark, group_id) == [
        task_id for task_id in saved if task_id != ran
    ]


async def test_the_start_up_pass_rebuilds_a_page_stored_before_saved_order(
    client, session, users, fake_catalogs
) -> None:
    """A page stored without the saved-order marker answers the gap in its old order
    until the pass marks it; the rebuild stores the saved order, and marks it once."""
    benchmark, saved, ran, group_id = await _reversed_group(
        client, session, fake_catalogs
    )
    sessions = worker_sessions(session)
    held = AnalyzeGroupStats.group_id == UUID(group_id)
    assert await analyze_stats.backfill_board_sections(sessions) == 0
    # The page as the earlier build stored it: no marker, its keys in id order.
    page = await session.scalar(sa.select(AnalyzeGroupStats.page).where(held))
    old = {key: value for key, value in page.items() if key != "saved_order"}
    old["task_keys"] = sorted(saved)
    await session.execute(sa.update(AnalyzeGroupStats).where(held).values(page=old))
    await session.commit()
    assert await _missing_ids(client, benchmark, group_id) == [
        task_id for task_id in sorted(saved) if task_id != ran
    ]

    assert await analyze_stats.backfill_board_sections(sessions) == 1
    await rebuild_all_marked(sessions)

    page = await session.scalar(sa.select(AnalyzeGroupStats.page).where(held))
    assert page["task_keys"] == saved
    assert await _missing_ids(client, benchmark, group_id) == [
        task_id for task_id in saved if task_id != ran
    ]
    assert await analyze_stats.backfill_board_sections(sessions) == 0


async def _gap_both_ways(
    client, session, fake_catalogs, monkeypatch, *, settle=None, ranked=False
):
    """The task ids, then the gap, statements and source page of a stored and a live
    read; `settle` changes the stored row first, `ranked` reads a second ranked row."""
    benchmark, tasks, children, request = await _private_source(
        client, session, fake_catalogs
    )
    if ranked:
        await _begin_second_round(client, session, benchmark, children, request)
        await _add_medium_row(client, session, benchmark, request)
    group_id = await _stored_group(client, session, benchmark)
    row = await _unfinished_row(client, benchmark, group_id, ranked=ranked)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    seen = []
    real = round_completion._row_gap

    async def watch(session, page, *args, **kwargs):
        """Note the page the gap is built from, then build the gap."""
        seen.append(page)
        return await real(session, page, *args, **kwargs)

    monkeypatch.setattr(round_completion, "_row_gap", watch)

    async def gap():
        """The row's round gap as the completion read finds it."""
        return await round_completion.private_round_gap(
            session,
            principal,
            benchmark,
            configuration_id=row["configuration_id"],
            round_number=2 if ranked else 1,
            group_id=UUID(group_id),
            partition_id=None,
            missing_limit=20,
            missing_offset=0,
        )

    boards = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.group_id == UUID(group_id),
    )
    if settle is not None:
        await settle(session, boards)
    with statement_log(session) as stored_statements:
        from_store = await gap()
    with monkeypatch.context() as patch:
        patch.setattr(
            round_completion, "stored_leaderboard_page", AsyncMock(return_value=None)
        )
        with statement_log(session) as live_statements:
            from_live = await gap()
    stored_page, live_page = seen
    return (
        [task.task_id for task in tasks],
        (from_store, stored_statements, stored_page),
        (from_live, live_statements, live_page),
    )


def _times(page) -> list:
    """Each attempt's completion time the page's rows carry."""
    return [e.completion_seconds for r in page.scored_rows for e in r.evidence]


async def test_the_stored_page_and_the_live_build_give_one_round_gap(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The stored page times each attempt and the live read does not, yet the gap
    built from either is the same, and only the live one builds the group."""
    tasks, stored, live = await _gap_both_ways(
        client, session, fake_catalogs, monkeypatch
    )
    (from_store, stored_statements, stored_page) = stored
    (from_live, live_statements, live_page) = live

    assert not [s for s in stored_statements if LIVE_GROUP_BUILD in s]
    assert [s for s in live_statements if LIVE_GROUP_BUILD in s]
    assert any(time is not None for time in _times(stored_page))
    assert all(time is None for time in _times(live_page))
    assert from_store.missing == [tasks[1]]
    assert from_store.covered
    assert from_store == from_live


async def test_a_ranked_row_with_a_second_round_begun_gives_one_round_gap(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The second of two rows ranked on round 1, each with one task of round 2 scored,
    has the same gap from the stored page's `items` as from the live build."""
    tasks, stored, live = await _gap_both_ways(
        client, session, fake_catalogs, monkeypatch, ranked=True
    )
    (from_store, stored_statements, stored_page) = stored

    assert len(stored_page.items) == 2 and not stored_page.incomplete
    assert not [s for s in stored_statements if LIVE_GROUP_BUILD in s]
    assert from_store.missing == [tasks[1]]
    assert from_store.covered
    assert from_store == live[0]


async def test_a_leaderboard_response_never_carries_its_task_keys(
    client, session, users, fake_catalogs
) -> None:
    """A page's task keys serve round completion only, as they name members a reader
    may not see: the stored group page and the live Standard read both omit them."""
    benchmark, *_ = await _private_source(client, session, fake_catalogs)
    group_id = await _stored_group(client, session, benchmark)
    stored = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(USER),
    )

    assert stored.status_code == 200, stored.text
    assert stored.json()["computed_at"] is not None
    assert "task_keys" not in stored.json()
    assert "task_keys" not in await _standard_page(client, benchmark)


async def _mark_board(session, boards) -> None:
    """Mark the group's board for a rebuild, as a score change does."""
    await mark_boards(session, list(await session.scalars(boards)), DATA)


async def _drop_task_keys(session, boards) -> None:
    """Strip `task_keys` from the stored page, as a page stored before them is."""
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.board_id.in_(boards))
        .values(page=AnalyzeGroupStats.page.op("-")("task_keys"))
    )


async def _fail_score_refresh(session, boards) -> None:
    """Leave a failed score refresh for a task family of the page, as the drain does."""
    covered = await session.scalar(
        sa.select(AnalyzeGroupStats.task_ids).where(
            AnalyzeGroupStats.board_id.in_(boards)
        )
    )
    task = await session.get(Task, covered[0])
    session.add(
        ScoreRefreshQueue(
            task_org=task.org, task_name=task.name, failed_at=sa.func.now()
        )
    )
    await session.flush()


@pytest.mark.parametrize("settle", [_mark_board, _drop_task_keys, _fail_score_refresh])
async def test_a_stored_page_not_settled_for_the_gap_is_read_live(
    client, session, users, fake_catalogs, monkeypatch, settle
) -> None:
    """A page marked for a rebuild, with stale scores or stored before `task_keys`
    sends the gap to the live build, which gives the same gap."""
    tasks, stored, live = await _gap_both_ways(
        client, session, fake_catalogs, monkeypatch, settle=settle
    )

    assert [s for s in stored[1] if LIVE_GROUP_BUILD in s]
    assert all(time is None for time in _times(stored[2]))
    assert stored[0].missing == [tasks[1]]
    assert stored[0] == live[0]


def _model_group(**changes) -> dict:
    """The round's model, admitting two codex releases over task version 1."""
    return {
        "group_id": str(uuid4()),
        "name": "Mini high",
        "model_provider": "openai",
        "model_name": "gpt-5.4-mini",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["0.155.0", "0.156.1"]},
        **changes,
    }


async def _save_model_group(client, base: str, group: dict, **params) -> None:
    """Save one model group over every offered task, as the editor does."""
    settings = await client.get(
        f"{base}/settings", params=params, headers=as_user(USER)
    )
    assert settings.status_code == 200, settings.text
    saved = await client.put(
        f"{base}/settings",
        params=params,
        json={
            "version": settings.json()["version"],
            "task_ids": [task["task_id"] for task in settings.json()["tasks"]],
            "groups": [group],
        },
        headers=as_user(USER),
    )
    assert saved.status_code == 200, saved.text


async def _model_row(client, base: str, **params) -> dict:
    """The one model group row its owner reads."""
    page = await client.get(base, params=params, headers=as_user(USER))
    assert page.status_code == 200, page.text
    [row] = page.json()["items"]
    return row


@pytest.mark.parametrize("route", ["standard", "model_group"])
async def test_a_plan_is_offered_only_to_a_caller_who_may_launch_it(
    route, client, session, users, fake_catalogs
) -> None:
    """Review 1444: `POST /run-groups` refuses a view-only share and an archived
    benchmark, so the plan refuses them first and says why."""
    benchmark, *_ = await _private_source(client, session, fake_catalogs)
    if route == "standard":
        url, params = _standard_url(benchmark)
    else:
        base = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
        group = _model_group()
        await _save_model_group(client, base, group)
        url = f"{base}/completion"
        params = {"model_group_id": group["group_id"], "round_number": 1}
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id="dev-reviewer",
            can_edit=False,
            granted_by=USER,
        )
    )
    await session.commit()

    viewer = await client.get(url, params=params, headers=as_user("dev-reviewer"))

    assert viewer.status_code == 409, viewer.text
    assert "edit access" in viewer.json()["detail"]
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
        .values(archived_at=sa.func.now())
    )
    await session.commit()
    archived = await client.get(url, params=params, headers=as_user(USER))
    assert archived.status_code == 409, archived.text
    assert "archived" in archived.json()["detail"]


async def test_a_benchmark_model_group_offers_its_admitted_versions_and_fills(
    client, session, users, fake_catalogs
) -> None:
    """The plan offers the group's versions newest first, pre-set to the source run's,
    pins the one picked, and that run completes the group's round."""
    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    base = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    group = _model_group()
    await _save_model_group(client, base, group)
    params = {"model_group_id": group["group_id"], "round_number": 1}

    plan = await client.get(f"{base}/completion", params=params, headers=as_user(USER))

    assert plan.status_code == 200, plan.text
    assert (plan.json()["harness_versions"], plan.json()["harness_version"]) == (
        ["0.156.1", "0.155.0"],
        "0.155.0",
    )
    picked = await client.get(
        f"{base}/completion",
        params={**params, "harness_version": "0.156.1"},
        headers=as_user(USER),
    )
    assert picked.status_code == 200, picked.text
    [request] = picked.json()["requests"]
    assert picked.json()["progress"]["configuration"]["harness_version"] == "0.156.1"
    assert request["run"]["harness_versions"] == {"codex": "0.156.1"}
    assert request["selection"]["task_ids"] == [str(tasks[1].task_id)]
    unadmitted = await client.get(
        f"{base}/completion",
        params={**params, "harness_version": "0.154.0"},
        headers=as_user(USER),
    )
    assert unadmitted.status_code == 409
    assert "not a version this group admits" in unadmitted.json()["detail"]

    launched = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert launched.status_code == 202, launched.text
    [child] = await _children(session, launched)
    await _score(session, child, harness_version="0.156.1", digest=NEWER_DIGEST)

    row = await _model_row(client, base)
    assert (row["completed_rounds"], row["covered_tasks"]) == (1, 2)


async def test_a_dataset_model_group_completion_launches_over_the_dataset(
    client, session, users, fake_catalogs
) -> None:
    """A dataset audience's group plans a dataset launch of its missing task."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=2
    )
    created = await client.post(
        "/run-groups",
        json=request(
            "dataset-model-group",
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
    await _save_model_group(client, base, group, kind="custom")

    gap = await client.get(
        f"{base}/round-gap",
        params={"model_group_id": group["group_id"], "round_number": 1},
        headers=as_user(USER),
    )
    plan = await client.get(
        f"{base}/completion",
        params={"model_group_id": group["group_id"], "round_number": 1},
        headers=as_user(USER),
    )

    assert gap.status_code == 200, gap.text
    assert gap.json()["missing_task_total"] == 1
    assert plan.status_code == 200, plan.text
    [planned] = plan.json()["requests"]
    assert planned["dataset_id"] == dataset_id
    assert planned["custom_benchmark_id"] is None
    assert planned["selection"]["task_ids"] == [str(children[1].task_id)]


async def test_a_pooled_source_passes_over_a_run_whose_overlay_the_caller_lacks(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a pooled row replays a plain run it also pools when the newest
    source ran an overlay the caller cannot load; an exact row still refuses."""
    from datetime import UTC, datetime

    from ge_api.db.tables import Trial
    from ge_api.services.round_completion import RoundCompletionRefused, _source_job
    from ge_core.ports.identity import Principal, Role

    _, _, children, _ = await _private_source(client, session, fake_catalogs)
    overlaid = f"sha256:{'6' * 64}"
    await _score(session, children[1], harness_version="0.155.0", digest=overlaid)
    children[1].harbor_job_config = {
        **children[1].harbor_job_config,
        "skill_overlay": {
            "overlay_id": str(uuid4()),
            "manifest_digest": f"sha256:{'b' * 64}",
            "folders": ["review"],
            "label": None,
        },
    }
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id == children[1].job_id)
        .values(finished_at=datetime(2026, 10, 1, tzinfo=UTC))
    )
    await session.commit()
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    job, _, digest = await _source_job(
        session, caller, frozenset({ROUND_DIGEST, overlaid})
    )
    assert (job.job_id, digest) == (children[0].job_id, ROUND_DIGEST)
    with pytest.raises(RoundCompletionRefused, match="uploaded skills"):
        await _source_job(session, caller, frozenset({overlaid}))


async def test_a_private_round_regrades_only_a_trial_its_own_groups_ran(
    client,
    session,
    users,
    fake_catalogs,
    stored_bundle,  # noqa: F811
) -> None:
    """Review 1444: a private leaderboard counts a trial only through this benchmark's
    run groups, so an ungraded trial from another run of the task is run again."""
    benchmark, tasks, children, request = await _private_source(
        client, session, fake_catalogs
    )
    outside = request(
        "private-round-outside",
        run={
            "harness_versions": {"codex": "0.155.0"},
            "agent_options": {"reasoning_effort": "high"},
        },
    )
    created = await client.post("/run-groups", json=outside, headers=as_user(USER))
    assert created.status_code == 202, created.text
    [elsewhere] = [
        job
        for job in await _children(session, created)
        if job.task_id == tasks[1].task_id
    ]
    await _ungraded_trial(
        session, elsewhere, task_digest=tasks[1].digest, archive=stored_bundle
    )
    url, params = _standard_url(benchmark)

    plan = await client.get(url, params=params, headers=as_user(USER))

    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert body["regrades"] == []
    assert body["requests"][0]["selection"]["task_ids"] == [str(tasks[1].task_id)]
    [own] = [job for job in children if job.task_id == tasks[1].task_id]
    inside = await _ungraded_trial(
        session, own, task_digest=tasks[1].digest, archive=stored_bundle
    )
    again = (await client.get(url, params=params, headers=as_user(USER))).json()
    assert again["requests"] == []
    assert again["regrades"] == [
        {"task_id": str(tasks[1].task_id), "trial_id": str(inside.trial_id)}
    ]


async def test_a_round_replays_a_run_of_a_judge_its_confirm_shows(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: the round digest leaves the judge out, so a newer run of it under
    another judge is passed over for one whose judge the confirm shows."""
    from datetime import UTC, datetime

    from ge_api.db.tables import Trial
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import _source_job
    from ge_core.ports.identity import Principal, Role

    benchmark, _, children, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    shown = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    await _score(session, children[1], harness_version="0.155.0")
    other = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[1].job_id)
    )
    other.evaluation_config = {
        **other.evaluation_config,
        "judge": {
            "backend": "claude-code",
            "model": "claude-sonnet-5-5",
            "effort": "high",
        },
    }
    other.finished_at = datetime(2026, 10, 1, tzinfo=UTC)
    await session.commit()
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    newest, _, _ = await _source_job(session, caller, frozenset({ROUND_DIGEST}))
    assert newest.job_id == children[1].job_id
    job, _, _ = await _source_job(
        session, caller, frozenset({ROUND_DIGEST}), judges=shown.judges
    )
    assert job.job_id == children[0].job_id


async def test_each_source_is_funded_by_the_kinds_its_own_cli_takes(
    client, session, users, fake_catalogs
) -> None:
    """A pooled row may mix CLIs: a sign-in funds a codex key run, which codex takes
    either kind for, but not another CLI's key run, which a platform run outranks."""
    from datetime import UTC, datetime

    from test_round_completion_api import OTHER, _other_credential

    from ge_api.db.tables import JobCredential, Trial
    from ge_api.services.round_completion import _source_job
    from ge_core.models.credential import CredentialKind, CredentialRole
    from ge_core.models.market import CredentialSource
    from ge_core.ports.identity import Principal, Role

    other_cli_digest = "sha256:" + "7" * 64
    _, _, children, _ = await _private_source(client, session, fake_catalogs, count=3)
    codex_key, other_cli_key, platform = children
    await _score(
        session, other_cli_key, harness_version="0.155.0", digest=other_cli_digest
    )
    await _score(
        session,
        platform,
        harness_version="0.155.0",
        digest=NEWER_DIGEST,
        credential_source=CredentialSource.OWNER_KEYS,
    )
    for job, harness, day in (
        (codex_key, "codex", 1),
        (platform, "codex", 2),
        (other_cli_key, "mini-swe-agent", 3),
    ):
        for trial in await session.scalars(
            sa.select(Trial).where(Trial.job_id == job.job_id)
        ):
            trial.evaluation_config = {**trial.evaluation_config, "harness": harness}
            trial.finished_at = datetime(2026, 10, day, tzinfo=UTC)
    await session.execute(
        sa.delete(JobCredential).where(
            JobCredential.job_id == platform.job_id,
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    session.add(_other_credential(kind=CredentialKind.OAUTH_SUBSCRIPTION, hint="codex"))
    await session.commit()
    session.expire_all()  # the children's loaded `credentials` predate the change
    caller = Principal(user_id=OTHER, role=Role.CONTRIBUTOR)

    funded, _, _ = await _source_job(
        session, caller, frozenset({ROUND_DIGEST, other_cli_digest, NEWER_DIGEST})
    )
    fallback, _, _ = await _source_job(
        session, caller, frozenset({other_cli_digest, NEWER_DIGEST})
    )

    assert funded.job_id == codex_key.job_id
    assert fallback.job_id == platform.job_id


async def test_a_shown_judge_never_outranks_a_source_the_caller_can_fund(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: the judge preference applies within a funding tier, so a shown-judge
    run on a key the caller lacks does not displace the run their own key funds."""
    from datetime import UTC, datetime

    from test_round_completion_api import OTHER, _other_credential

    from ge_api.db.tables import JobCredential, JobGatewayRoute, Trial
    from ge_api.schemas import DatasetLeaderboardProgressConfigurationRead
    from ge_api.services.round_completion import _source_job
    from ge_core.models.credential import CredentialProvider, CredentialRole
    from ge_core.ports.identity import Principal, Role

    benchmark, _, children, _ = await _private_source(client, session, fake_catalogs)
    url, params = _standard_url(benchmark)
    plan = (await client.get(url, params=params, headers=as_user(USER))).json()
    shown = DatasetLeaderboardProgressConfigurationRead.model_validate(
        plan["progress"]["configuration"]
    )
    await _score(session, children[1], harness_version="0.155.0")
    other = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[1].job_id)
    )
    other.evaluation_config = {
        **other.evaluation_config,
        "judge": {
            "backend": "claude-code",
            "model": "claude-sonnet-5-5",
            "effort": "high",
        },
    }
    other.finished_at = datetime(2026, 10, 1, tzinfo=UTC)
    # The shown-judge run rode OTHER's own-key gateway route, a provider the caller
    # holds no key for; codex takes either OpenAI kind, so a sign-in would not do.
    theirs = _other_credential(
        provider=CredentialProvider.CHEAPERINFERENCE, hint="sk-c"
    )
    mine = _other_credential(user_id=USER)
    session.add_all([theirs, mine])
    await session.flush()
    await session.execute(
        sa.delete(JobCredential).where(
            JobCredential.job_id.in_([child.job_id for child in children]),
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    routed = children[0].job_id
    session.add_all(
        [
            JobGatewayRoute(
                job_id=routed,
                gateway_id="https://gateway.test",
                key_alias=f"ge-job-{routed}",
                model="openai/gpt-5.4-mini",
                token_id=f"gateway-token-{routed}",
                secret_ref=f"secret://gateway/{routed}",
                funding_route="byo_api_key",
                credential_id=theirs.credential_id,
                provider=CredentialProvider.CHEAPERINFERENCE,
                upstream_model="openai/gpt-5.4-mini",
                deployment_alias=f"ge-byok-{routed}",
                input_cost_per_token=0.000000085,
                output_cost_per_token=0.00000034,
                catalog_endpoint="https://api.cheaperinference.com/v1/models",
                catalog_observed_at=datetime.now(UTC),
            ),
            JobCredential(
                job_id=children[1].job_id,
                role=CredentialRole.AGENT,
                credential_id=mine.credential_id,
            ),
        ]
    )
    await session.commit()
    session.expire_all()  # the children's loaded `credentials` predate the bindings
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    assert OTHER != USER

    job, _, _ = await _source_job(
        session, caller, frozenset({ROUND_DIGEST}), judges=shown.judges
    )

    assert job.job_id == children[1].job_id


async def test_a_round_replays_a_run_on_the_credential_route_its_confirm_shows(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: the digest leaves the credential route out, so a newer API-key run
    is passed over for the ChatGPT sign-in run when the round shows `byo_oauth`."""
    from datetime import UTC, datetime

    from run_groups_api_support import _oauth_credential
    from test_round_completion_api import _other_credential

    from ge_api.db.tables import JobCredential, Trial
    from ge_api.services.round_completion import _source_job
    from ge_core.models.credential import CredentialRole
    from ge_core.ports.identity import Principal, Role

    _, _, children, _ = await _private_source(client, session, fake_catalogs)
    await _score(session, children[1], harness_version="0.155.0")
    sign_in = _oauth_credential(label="caller's ChatGPT sign-in")
    key = _other_credential(user_id=USER)
    session.add_all([sign_in, key])
    await session.flush()
    await session.execute(
        sa.delete(JobCredential).where(
            JobCredential.job_id.in_([child.job_id for child in children]),
            JobCredential.role == CredentialRole.AGENT,
        )
    )
    for child, credential, route in (
        (children[0], sign_in, "byo_oauth"),
        (children[1], key, "byo_api_key"),
    ):
        session.add(
            JobCredential(
                job_id=child.job_id,
                role=CredentialRole.AGENT,
                credential_id=credential.credential_id,
            )
        )
        trial = await session.scalar(
            sa.select(Trial).where(Trial.job_id == child.job_id)
        )
        trial.evaluation_config = {
            **trial.evaluation_config,
            "credential_source": route,
        }
    newer = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[1].job_id)
    )
    newer.finished_at = datetime(2026, 10, 1, tzinfo=UTC)
    await session.commit()
    session.expire_all()  # the children's loaded `credentials` predate the bindings
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    newest, _, _ = await _source_job(session, caller, frozenset({ROUND_DIGEST}))
    assert newest.job_id == children[1].job_id
    job, _, _ = await _source_job(
        session, caller, frozenset({ROUND_DIGEST}), route="byo_oauth"
    )
    assert job.job_id == children[0].job_id


async def test_a_round_replays_a_shown_judge_whose_key_the_caller_can_fund(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a round can show one judge on two key routes, so a newer source
    whose judge rode a ChatGPT sign-in the caller lacks yields to their API key's."""
    from datetime import UTC, datetime

    from test_round_completion_api import _other_credential

    from ge_api.db.tables import JobCredential, Trial
    from ge_api.schemas import DatasetLeaderboardProgressJudgeConfigurationRead
    from ge_api.services.dataset_leaderboard import shown_judge
    from ge_api.services.round_completion import _source_job
    from ge_core.models.credential import CredentialKind, CredentialRole
    from ge_core.ports.identity import Principal, Role

    _, _, children, _ = await _private_source(client, session, fake_catalogs)
    await _score(session, children[1], harness_version="0.155.0")
    theirs = _other_credential(kind=CredentialKind.OAUTH_SUBSCRIPTION, hint="codex")
    mine = _other_credential(user_id=USER)
    session.add_all([theirs, mine])
    await session.flush()
    judges = []
    for child, credential, route in (
        (children[0], mine, "byo_api_key"),
        (children[1], theirs, "byo_oauth"),
    ):
        session.add(
            JobCredential(
                job_id=child.job_id,
                role=CredentialRole.JUDGE,
                credential_id=credential.credential_id,
            )
        )
        trial = await session.scalar(
            sa.select(Trial).where(Trial.job_id == child.job_id)
        )
        judge = {
            "backend": "codex",
            "model": "gpt-5.6-sol",
            "effort": "low",
            "credential_source": route,
            "credential_provider": "openai",
        }
        trial.evaluation_config = {**trial.evaluation_config, "judge": judge}
        judges.append(
            DatasetLeaderboardProgressJudgeConfigurationRead.model_validate(
                {**shown_judge(judge), "trial_count": 1}
            )
        )
    newer = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[1].job_id)
    )
    newer.finished_at = datetime(2026, 10, 1, tzinfo=UTC)
    await session.commit()
    session.expire_all()  # the children's loaded `credentials` predate the bindings
    caller = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    job, _, _ = await _source_job(
        session, caller, frozenset({ROUND_DIGEST}), judges=judges
    )

    assert job.job_id == children[0].job_id


async def test_a_pooled_round_holds_a_family_whose_older_member_is_still_running(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a group over v1-v2 counts the running v1 completion, so the family's
    new v2 member is not planned again while it runs."""
    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    base = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    group = _model_group(task_version_to=2)
    await _save_model_group(client, base, group)
    params = {"model_group_id": group["group_id"], "round_number": 1}
    plan = await client.get(f"{base}/completion", params=params, headers=as_user(USER))
    assert plan.status_code == 200, plan.text
    launched = await client.post(
        "/run-groups", json=plan.json()["requests"][0], headers=as_user(USER)
    )
    assert launched.status_code == 202, launched.text
    newer = _newer_version(tasks[1])
    session.add(newer)
    await session.flush()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
        .values(task_id=newer.task_id, task_digest=newer.digest)
    )
    await session.commit()

    again = await client.get(f"{base}/completion", params=params, headers=as_user(USER))

    assert again.status_code == 409, again.text
    assert "still running" in again.json()["detail"]


async def test_a_family_hold_counts_only_members_inside_the_groups_versions(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a running v1 completion cannot fill a v2-only group, so the
    family's v2 member is not held for it."""
    from ge_api.services.round_completion import _held_by_family

    _, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    newer = _newer_version(tasks[1])
    session.add(newer)
    await session.commit()
    group = uuid4()
    running = {tasks[1].task_id: group}

    held = await _held_by_family(session, [newer.task_id], running, task_range=(2, 2))
    assert held == running
    wide = await _held_by_family(session, [newer.task_id], running, task_range=(1, 2))
    assert wide == {**running, newer.task_id: group}


async def test_a_family_with_two_members_completes_with_the_one_its_range_admits(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a benchmark may hold v1 and v2 of one family; a v1-only group's
    round is filled by v1 even when its scored key names v2."""
    from ge_api.services.round_completion import TaskSource, _current_tasks
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    newer = _newer_version(tasks[1])
    session.add(newer)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=len(tasks),
            task_id=newer.task_id,
            task_digest=newer.digest,
        )
    )
    await session.commit()
    source = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    key = str(newer.task_id)

    owner = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    narrow, _ = await _current_tasks(
        session, source, [key], principal=owner, task_range=(1, 1)
    )
    assert narrow[key].task_id == tasks[1].task_id
    wide, _ = await _current_tasks(
        session, source, [key], principal=owner, task_range=(1, 2)
    )
    assert wide[key].task_id == newer.task_id


async def test_a_member_the_reader_cannot_see_never_fills_their_round(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a share reader cannot see an unapproved skill2env member, so the
    round's lookup never returns it, while its author's lookup does."""
    from ge_api.services.round_completion import TaskSource, _current_tasks
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    newer = _newer_version(tasks[1])
    session.add(newer)
    await session.flush()
    # A new version inherits its family's visibility at insert, so narrow it after.
    await _hide_from_readers(session, newer, children[0].job_id)
    session.add(_view_share(benchmark))
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=len(tasks),
            task_id=newer.task_id,
            task_digest=newer.digest,
        )
    )
    await session.commit()
    where = TaskSource(custom_benchmark_id=benchmark.benchmark_id)
    key = str(tasks[1].task_id)
    reader = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
    author = Principal(user_id=newer.contributor_id, role=Role.CONTRIBUTOR)

    hidden, _ = await _current_tasks(
        session, where, [key], task_range=(2, 2), principal=reader
    )
    # Only the visible v1 remains; `_row_gap` then refuses it as outside v2-v2.
    assert hidden[key].task_id == tasks[1].task_id
    seen, _ = await _current_tasks(
        session, where, [key], task_range=(2, 2), principal=author
    )
    assert seen[key].task_id == newer.task_id


async def test_a_round_gap_over_more_tasks_than_asyncpg_binds_still_plans(
    client, session, users, fake_catalogs
) -> None:
    """Review 1444: a benchmark may hold 100,000 members, past asyncpg's 32,767 bind
    parameters, so the member lookup binds one array instead of an id per task."""
    from ge_api.services.round_completion import TaskSource, _current_tasks
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    keys = [str(tasks[1].task_id), *(str(uuid4()) for _ in range(40_000))]

    current, names = await _current_tasks(
        session,
        TaskSource(custom_benchmark_id=benchmark.benchmark_id),
        keys,
        principal=Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )

    assert current[keys[0]].task_id == tasks[1].task_id
    assert set(names) == {keys[0]}


async def test_every_round_completion_route_publishes_its_refusal_and_outage(
    client,
) -> None:
    """Review 1444: the shared handler answers a refusal with 409 and a timeout or
    unreadable bundle with 503, so every completion and round-gap route says so."""
    paths = (await client.get("/openapi.json")).json()["paths"]
    expected = {
        "/datasets/{dataset_id}/leaderboard/completion",
        "/custom-benchmarks/{benchmark_id}/leaderboard/completion",
        "/custom-benchmarks/{benchmark_id}/leaderboard/round-gap",
        *(
            f"{owner}/leaderboard/model-groups/{route}"
            for owner in ("/datasets/{owner_id}", "/custom-benchmarks/{owner_id}")
            for route in ("completion", "round-gap")
        ),
    }

    assert expected <= set(paths)
    assert {
        path: sorted({"409", "503"} - set(paths[path]["get"]["responses"]))
        for path in expected
        if not {"409", "503"} <= set(paths[path]["get"]["responses"])
    } == {}


async def test_a_missing_task_outside_the_groups_versions_is_refused_by_name(
    client, session, users, fake_catalogs
) -> None:
    """Its current version could never count toward the group, so nothing launches."""
    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    base = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    group = _model_group()
    await _save_model_group(client, base, group)
    newer = _newer_version(tasks[1])
    session.add(newer)
    await session.flush()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
        .values(task_id=newer.task_id, task_digest=newer.digest)
    )
    await session.commit()

    response = await client.get(
        f"{base}/completion",
        params={"model_group_id": group["group_id"], "round_number": 1},
        headers=as_user(USER),
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert f"{tasks[1].name} v2" in detail
    assert "outside this group's task versions v1–v1" in detail
