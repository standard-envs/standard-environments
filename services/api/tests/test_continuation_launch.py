"""Continue-until-budget at launch: task default, codex kwargs, record (2026-10-02)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_api.db.tables import JobSubmission
from ge_api.services.bundles import ingest_bundle
from ge_api.services.continuation import (
    ContinuationPlan,
    plan_continuation,
    read_task_continuation,
)
from ge_api.services.evaluation_config import evaluation_config
from ge_api.services.jobs import task_job_config
from ge_api.services.runs import _continuation_read
from ge_api.testing import as_user, seed_cli_listing, write_bundle
from ge_core.adapters.factory import build_services
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings, Settings
from ge_core.gcp_batch.shape import DeclaredTask
from ge_core.harbor.continuation import TaskContinuation
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
#: FrontierSWE's generated shape: a 20 h agent budget, an injected timer, and its
#: own `continue_until_budget = true` (production's 34 proximal-evals tasks state it).
LONG_HORIZON = (
    "\n[agent]\ntimeout_sec = 72000.0\n"
    '\n[environment.env]\nTASK_BUDGET_SECS = "72000"\n'
    "\n[metadata.ge]\ncontinue_until_budget = true\n"
)
TIMER_KWARGS = {
    "continue_min_remaining_sec": 600,
    "continue_remaining_cmd": "sandbox-timer remaining",
}


def _bundle(root: Path, extra_toml: str) -> Path:
    """The shared corpus task with *extra_toml* appended to its task.toml."""
    bundle = write_bundle(root)
    toml = bundle / "task.toml"
    toml.write_text(toml.read_text() + extra_toml)
    return bundle


def test_the_plan_takes_the_task_default() -> None:
    """The task's own default decides; a launch has no say."""
    long_task = TaskContinuation(
        default=True, agent_timeout_sec=72000.0, has_timer=True
    )
    short_task = TaskContinuation(default=False, agent_timeout_sec=600.0)

    assert plan_continuation(long_task, ["codex"]).kwargs == {"codex": TIMER_KWARGS}
    assert plan_continuation(short_task, ["codex"]) == ContinuationPlan(False)
    assert plan_continuation(None, ["codex"]) == ContinuationPlan(False)


def test_no_launch_body_has_a_field_for_a_task_setting() -> None:
    """Continuation is read from task.toml (`[metadata.ge]`), so neither launch body
    may carry a field of that name: a launch could then override the task again."""
    from ge_api.schemas import JobSubmitRequest, RunGroupLaunchRequest
    from ge_core.harbor.continuation import TASK_CONTINUATION_KEY

    for body in (JobSubmitRequest, RunGroupLaunchRequest):
        assert TASK_CONTINUATION_KEY not in body.model_fields


def test_an_unsupported_agent_launches_single_turn_and_is_recorded() -> None:
    """Codex gets kwargs, claude-code none, and the record names both outcomes."""
    plan = plan_continuation(
        TaskContinuation(default=True, agent_timeout_sec=72000.0, has_timer=True),
        ["claude-code", "codex"],
    )
    subject = SimpleNamespace(archive_digest="sha256:" + "a" * 64)

    config = task_job_config(
        subject, agents=["claude-code", "codex"], continuation=plan
    )

    assert config["agents"] == [
        {"name": "claude-code"},
        {"name": "codex", "kwargs": TIMER_KWARGS},
    ]
    assert config["continuation"] == {
        "requested": True,
        "applied": ["codex"],
        "unsupported": ["claude-code"],
    }
    single_turn = task_job_config(
        subject, agents=["codex"], continuation=ContinuationPlan(False)
    )
    assert "continuation" not in single_turn
    assert single_turn["agents"] == [{"name": "codex"}]


def test_the_runs_sampling_reaches_only_an_agent_that_sends_its_own() -> None:
    """EnterpriseBench sends a built-in temperature, so it is handed the run's;
    goose sends none and is left to the gateway deployment's values."""
    subject = SimpleNamespace(archive_digest="sha256:" + "a" * 64)
    sampling = {"temperature": 0.6, "top_p": 0.95, "top_k": 20}

    config = task_job_config(
        subject,
        agents=["enterprisebench-react", "goose"],
        model_sampling=sampling,
    )

    assert config["agents"] == [
        {
            "name": "enterprisebench-react",
            "kwargs": {"sampling_temperature": 0.6, "sampling_top_p": 0.95},
        },
        {"name": "goose"},
    ]
    unset = task_job_config(subject, agents=["enterprisebench-react"])
    assert unset["agents"] == [{"name": "enterprisebench-react"}]


def test_the_run_read_projects_the_record_and_ignores_a_malformed_one() -> None:
    """RunRead.continuation mirrors the job record; a malformed one reads as absent."""
    record = {"requested": True, "applied": ["codex"], "unsupported": ["aider"]}

    read = _continuation_read({"continuation": record})

    assert read is not None
    assert (read.applied, read.unsupported) == (["codex"], ["aider"])
    assert _continuation_read({}) is None
    assert _continuation_read({"continuation": {"requested": "yes"}}) is None
    assert (
        _continuation_read({"continuation": {"requested": True, "applied": 3}}) is None
    )


def _codex_trial(kwargs: dict) -> dict:
    """A retained codex trial payload carrying *kwargs* as Harbor recorded them."""
    return {
        "agent_info": {
            "name": "codex",
            "version": "0.156.0",
            "model_info": {"provider": "openai", "name": "gpt-6-luna"},
        },
        "config": {"agent": {"model_name": "openai/gpt-6-luna", "kwargs": kwargs}},
    }


def test_a_continuation_run_is_labelled_and_shares_its_setups_identity() -> None:
    """Continuation runs get one GE label and share their setup's round identity: the
    task's own setting is not the setup (#1807); a forged shape fails."""
    single = evaluation_config(
        _codex_trial({"reasoning_effort": "medium"}),
        credential_source=CredentialSource.BYO_OAUTH,
    )
    continued = evaluation_config(
        _codex_trial({"reasoning_effort": "medium", **TIMER_KWARGS}),
        credential_source=CredentialSource.BYO_OAUTH,
    )
    forged = evaluation_config(
        _codex_trial({**TIMER_KWARGS, "continue_remaining_cmd": "id"}),
        credential_source=CredentialSource.BYO_OAUTH,
    )

    assert single is not None and continued is not None
    assert single[0]["agent_options"] == {"reasoning_effort": "medium"}
    assert continued[0]["agent_options"] == {
        "continue_until_budget": True,
        "reasoning_effort": "medium",
    }
    assert single[1] == continued[1]
    assert forged is None


async def test_a_round_replay_names_no_continuation(session) -> None:
    """Each task decides, so a replay names none on a continued or a plain round, and
    the source job's stored continuation kwargs are dropped."""
    from ge_api.services.round_completion import _replayed_launch

    job = SimpleNamespace(
        harbor_job_config={
            "agents": [
                {
                    "name": "codex",
                    "model_name": "openai/gpt-6-luna",
                    "kwargs": {"reasoning_effort": "medium", **TIMER_KWARGS},
                }
            ],
            "n_attempts": 1,
        },
        credentials=[],
        env=[],
        gateway_route=None,
        model_route=None,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
        sandbox_disk_gib=None,
    )

    def progress(options: dict) -> SimpleNamespace:
        """A round configuration naming *options* as its agent options."""
        return SimpleNamespace(
            configuration=SimpleNamespace(
                harness="codex",
                harness_version="0.156.0",
                model_name="gpt-6-luna",
                reasoning_effort="medium",
                agent_options=options,
            )
        )

    continued = await _replayed_launch(
        session,
        None,
        job,
        progress({"continue_until_budget": True}).configuration,  # type: ignore[arg-type]
    )
    single = await _replayed_launch(session, None, job, progress({}).configuration)  # type: ignore[arg-type]

    for replay in (continued, single):
        assert "continue_until_budget" not in replay.model_dump()
        assert replay.agent_options == {"reasoning_effort": "medium"}


@pytest.fixture
async def long_task(session, users, bundle_storage, tmp_path):
    """A stored long-horizon task whose task.toml injects the sandbox timer."""
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, _bundle(tmp_path / "long", LONG_HORIZON)
    )
    return result.task


async def test_a_stored_task_toml_gives_the_launch_its_facts(
    long_task, bundle_storage
) -> None:
    """The stored bundle answers; a missing digest or object has no default."""
    facts = await read_task_continuation(bundle_storage, long_task.archive_digest)

    assert facts == TaskContinuation(
        default=True,
        agent_timeout_sec=72000.0,
        has_timer=True,
        # Its separate verifier is built from the one-CPU task environment, rebuilding
        # the task image first, so it adds the default 600 s build clock (#1758).
        clocks=DeclaredTask(
            cpus=1,
            agent_sec=72000.0,
            verifier_build_sec=600.0,
            builds_verifier=True,
            task_cpus=1,
        ),
    )
    assert await read_task_continuation(bundle_storage, None) == TaskContinuation(
        default=False
    )
    missing = "sha256:" + "0" * 64
    assert await read_task_continuation(bundle_storage, missing) == TaskContinuation(
        default=False
    )


async def test_a_long_budget_without_the_tasks_flag_launches_one_turn(
    session, users, bundle_storage, tmp_path
) -> None:
    """An 8 h agent budget that states nothing no longer continues on codex, as 1,090
    production tasks did until 2026-11-12."""
    silent = await ingest_bundle(
        session,
        bundle_storage,
        CONTRIBUTOR,
        _bundle(tmp_path / "silent", "\n[agent]\ntimeout_sec = 28800.0\n"),
    )
    facts = await read_task_continuation(bundle_storage, silent.task.archive_digest)

    assert facts.default is False
    assert plan_continuation(facts, ["codex"]).kwargs == {}


async def test_a_long_horizon_codex_launch_continues_and_no_launch_field_changes_it(
    client, api_app, session, long_task, tmp_path
) -> None:
    """A 20 h codex launch continues unless turned off; raw kwargs stay hidden."""
    settings = Settings(data_dir=tmp_path / "data", meter=MeterSettings())
    api_app.state.services = replace(
        build_services(settings),
        storage=api_app.state.services.storage,
        meter=NoopCostMeter(settings.meter),
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex_continuation",
            "secret": "sk-proj-" + "C9vLq4T" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    # Codex reads the sign-in's list the main VM stored (cli-model-lists L4)
    await seed_cli_listing(
        session,
        created.json()["credential_id"],
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-5.4-mini", ["low", "medium", "high"])],
    )
    body = {
        "task_id": str(long_task.task_id),
        "agents": ["codex"],
        "credential_id": created.json()["credential_id"],
        "models": ["openai/gpt-5.4-mini"],
        "agent_options": {"reasoning_effort": "high"},
    }

    async def launch(**extra: object) -> dict:
        """Submit once, return the stored config, and cancel to free the scope."""
        response = await client.post(
            "/jobs", json={**body, **extra}, headers=as_user("dev-contributor")
        )
        assert response.status_code == 202, response.text
        job = await session.get(JobSubmission, response.json()["job_id"])
        assert job is not None
        config = dict(job.harbor_job_config)
        await session.delete(job)
        await session.commit()
        return config

    by_default = await launch()
    forced = await client.post(
        "/jobs",
        json={**body, "continue_until_budget": False},
        headers=as_user("dev-contributor"),
    )

    assert by_default["agents"][0]["kwargs"] == {
        **TIMER_KWARGS,
        "reasoning_effort": "high",
    }
    assert by_default["continuation"] == {
        "requested": True,
        "applied": ["codex"],
        "unsupported": [],
    }
    # A launch cannot turn it off (or on): the field is gone, so the body is refused.
    assert forced.status_code == 422, forced.text
    assert "continue_until_budget" in forced.text
    hidden = await client.post(
        "/jobs",
        json={
            **body,
            "agent_options": {
                "reasoning_effort": "high",
                "continue_min_remaining_sec": 1,
            },
        },
        headers=as_user("dev-contributor"),
    )
    assert hidden.status_code == 409, hidden.text
    assert "continue_min_remaining_sec" in hidden.text


async def test_a_task_declaring_a_non_boolean_choice_is_refused_at_launch(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A non-boolean `[metadata.ge] continue_until_budget` refuses the launch."""
    result = await ingest_bundle(
        session,
        bundle_storage,
        CONTRIBUTOR,
        _bundle(tmp_path / "bad", '\n[metadata.ge]\ncontinue_until_budget = "yes"\n'),
    )

    response = await client.post(
        "/jobs",
        json={"task_id": str(result.task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "continue_until_budget must be true or false" in response.text


def _child(agents: list[dict]) -> SimpleNamespace:
    """A run-group child job as `execution_snapshot` reads it."""
    return SimpleNamespace(
        harbor_job_config={"agents": agents, "n_attempts": 1},
        credentials=[],
        env=[],
        gateway_route=None,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
        sandbox_disk_gib=None,
    )


def test_children_differing_only_in_continuation_share_one_execution_plan() -> None:
    """A task-default group mixes timer, budget and single-turn children, and a child
    pairs codex (continuing) with claude-code; none of that splits the plan."""
    from ge_api.services.run_groups import execution_snapshot

    codex = {"name": "codex", "model_name": "openai/gpt-6-luna"}
    timer = _child([{**codex, "kwargs": dict(TIMER_KWARGS)}])
    budget = _child(
        [
            {
                **codex,
                "kwargs": {
                    "continue_min_remaining_sec": 600,
                    "continue_budget_sec": 28800,
                },
            }
        ]
    )
    single = _child([codex])
    mixed = _child(
        [
            {**codex, "kwargs": dict(TIMER_KWARGS)},
            {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5"},
        ]
    )

    plans = {execution_snapshot(child) for child in (timer, budget, single)}

    assert len(plans) == 1
    assert next(iter(plans)).agent_kwargs == ()
    assert execution_snapshot(mixed).agent_kwargs == ()


def test_a_ported_agents_run_sampling_does_not_split_the_execution_plan() -> None:
    """Submission writes `sampling_<field>` only on an agent that declares it, and
    the route records the values, so a mixed child still shares one plan."""
    from ge_api.services.run_groups import execution_snapshot

    alias = "openai/sh-1a2b3c4d-qwen"
    mixed = _child(
        [
            {
                "name": "enterprisebench-react",
                "model_name": alias,
                "kwargs": {"sampling_temperature": 0.6},
            },
            {"name": "goose", "model_name": alias},
        ]
    )

    assert execution_snapshot(mixed).agent_kwargs == ()


def _fingerprint(child: SimpleNamespace) -> str:
    """The comparison fingerprint of a one-task group whose children match `child`."""
    from ge_api.services.run_groups import (
        _group_comparison_fingerprint,
        execution_snapshot,
    )

    prepared = SimpleNamespace(source_digest="sha256:" + "a" * 64, tasks=())
    return _group_comparison_fingerprint(
        prepared,  # type: ignore[arg-type]
        execution_snapshot(child),  # type: ignore[arg-type]
        "sha256:" + "b" * 64,
        {},
        [],
        [],
    ).digest


def _route(model_sampling=None, judge_model_sampling=None) -> SimpleNamespace:
    """The frozen gateway route fields `execution_snapshot` reads."""
    return SimpleNamespace(
        model_sampling=model_sampling, judge_model_sampling=judge_model_sampling
    )


def test_a_groups_frozen_sampling_is_part_of_its_comparison_fingerprint() -> None:
    """Groups on one self-hosted model with different sampling are not one
    cohort; a group with none keeps the fingerprint it had before sampling."""
    agents = [{"name": "goose", "model_name": "openai/sh-1a2b3c4d-qwen"}]

    def group(route: SimpleNamespace | None) -> SimpleNamespace:
        child = _child(agents)
        child.gateway_route = route
        return child

    unset = _fingerprint(group(_route()))
    warm = _fingerprint(group(_route({"temperature": 0.6})))
    hot = _fingerprint(group(_route({"temperature": 1.0})))
    judged = _fingerprint(group(_route({"temperature": 0.6}, {"temperature": 0.2})))

    assert len({unset, warm, hot, judged}) == 4
    assert warm == _fingerprint(group(_route({"temperature": 0.6})))
    # No sampling set hashes exactly as a route did before the columns existed.
    legacy = _fingerprint(group(SimpleNamespace()))
    assert unset == legacy


def test_a_named_self_hosted_groups_build_is_part_of_its_comparison_fingerprint() -> (
    None
):
    """Groups on one self-hosted model with another quantization or context window
    are not one cohort; a route admitted under its alias keeps its fingerprint."""
    name = "self-hosted/qwen/qwen3.8-27b"

    def group(model: str, **build: object) -> SimpleNamespace:
        child = _child([{"name": "goose", "model_name": f"openai/{model}"}])
        child.gateway_route = SimpleNamespace(
            model=model, model_sampling=None, judge_model_sampling=None, **build
        )
        return child

    q4 = _fingerprint(
        group(name, model_quantization="UD-Q4_K_XL", model_context_length=128000)
    )
    q8 = _fingerprint(
        group(name, model_quantization="Q8_0", model_context_length=128000)
    )
    short = _fingerprint(
        group(name, model_quantization="UD-Q4_K_XL", model_context_length=32768)
    )

    assert len({q4, q8, short}) == 3
    assert q4 == _fingerprint(
        group(name, model_quantization="UD-Q4_K_XL", model_context_length=128000)
    )
    alias = "sh-1a2b3c4d-qwen"
    assert _fingerprint(group(alias, model_quantization="UD-Q4_K_XL")) == _fingerprint(
        group(alias, model_quantization="Q8_0")
    )
