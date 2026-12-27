"""Team setup reads only approved fields from the caller's versioned task manifests."""

import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from harbor.agents.installed.claude_code import ClaudeCode
from test_endpoint_lifecycle_decisions import endpoint_row, model_row
from test_team_run_groups import (
    ALICE,
    GREEN_SWAP,
    JUDGE_ENV,
    LISTED_RELEASE,
    LOGIN,
    PI_PAIR,
    listing,
    saved,
)

from ge_api.deps import get_current_user, get_harness_registry
from ge_api.routers import team_plans
from ge_api.schemas import RunGroupLaunchRequest
from ge_api.services import (
    credentials,
    endpoints,
    harness_releases,
    task_tree,
    team_submission,
)
from ge_api.services import jobs as jobs_service
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.jobs import DraftRunSubject
from ge_api.services.task_tree import TaskTreeNotFound
from ge_api.services.team_submission import team_job_config
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.gpus import task_gpu_requests
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.gcp_batch.testing import DIGEST, Harness
from ge_core.harbor import launch_options
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import TeamRolePayload
from ge_core.runner_code import RunnerCode

BATCH = GcpBatchSettings(machine_type="e2-standard-4")


def _services(**fields) -> Mock:
    """Expose just the service dependencies expected for this preview."""
    return Mock(spec_set=list(fields), **fields)


async def stored(storage, declaration, compose=None, *, script=None):
    """Store a manifest whose task declares the given workflow and Compose file."""
    files = {"task.toml": b'[task]\nname="a/b"\n' + declaration}
    if script:
        files[script] = b"#!/bin/sh\necho private-launcher\n"
    if compose is not None:
        files["environment/docker-compose.yaml"] = compose
    entries = []
    for path, data in sorted(files.items()):
        blob = await storage.put_bytes(data)
        entries.append(LayerEntry(path=path, digest=blob.digest, size=blob.size_bytes))
    return (await storage.put_bytes(encode_layer_manifest(tuple(entries)))).digest


async def plan_tasks_without_prices(body, principal, session, storage):
    """Exercise the original planner contract with pricing isolated."""
    # A savepoint is entered with `async with`, which a bare `AsyncMock` cannot answer.
    session.begin_nested = MagicMock()
    settings = SimpleNamespace(gcpbatch=BATCH, harness_versions_enabled=True)
    services = _services(settings=settings)
    with patch.object(team_plans, "price_plans", AsyncMock()):
        return await team_plans.plan_tasks(
            body,
            principal,
            session,
            storage,
            services,
            Mock(spec_set=[]),
            Mock(spec_set=[]),
        )


TEAM = b"""
[[metadata.team.members]]
name="lead"
cli="a"
model="one"
start="now"
prompt="private-prompt"
command="private-command {model} {reasoning}"
reasoning="low"
[[metadata.team.members]]
name="worker"
cli="b"
model="two"
start="on_message"
[[metadata.team.members]]
name="clock"
cli="script"
command="private-script"
"""


async def test_plan_reports_the_stored_package_launcher_per_version(
    monkeypatch, bundle_storage
):
    """Only a packaged wrapper counts, even for identical teams in one selection."""
    package, plain, decoy, custom, ordinary = [uuid4() for _ in range(5)]
    wrapper = "team/launcher/start.sh"
    scripted = (
        b'[[metadata.team.members]]\nname="director"\ncli="script"\ncommand="run"\n'
    )
    digests = {
        package: await stored(bundle_storage, TEAM, script=wrapper),
        plain: await stored(bundle_storage, TEAM),
        decoy: await stored(bundle_storage, TEAM, script="start.sh"),
        custom: await stored(bundle_storage, scripted, script=wrapper),
        ordinary: await stored(bundle_storage, b"", script=wrapper),
    }
    monkeypatch.setattr(
        team_plans, "read_visible_task_digests", AsyncMock(return_value=digests)
    )
    body = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {str(key): {} for key in digests}}
    )
    result = await plan_tasks_without_prices(body, ALICE, AsyncMock(), bundle_storage)
    plans = result.model_dump(mode="json")["tasks"]
    assert plans[str(package)].get("has_start_sh") is True
    assert plans[str(plain)].get("has_start_sh") is False
    assert plans[str(decoy)].get("has_start_sh") is False
    assert plans[str(custom)].get("has_start_sh") is True
    assert result.tasks[ordinary] is None
    assert "private-launcher" not in result.model_dump_json()


async def test_plan_exact_versions_and_seat_overrides(monkeypatch, bundle_storage):
    """Keep the full roster, count unique trials and omit all commands and prompts."""
    task, second, ordinary = uuid4(), uuid4(), uuid4()
    digests = {
        task: await stored(bundle_storage, TEAM),
        second: await stored(bundle_storage, TEAM),
        ordinary: await stored(bundle_storage, b""),
    }
    access = AsyncMock(return_value=digests)
    monkeypatch.setattr(team_plans, "read_visible_task_digests", access)
    plan = team_plans.TeamPlanRequest.model_validate(
        {
            "tasks": {
                str(task): {"seats": {"worker": {"harness": "alternate"}}},
                str(second): {},
                str(ordinary): {},
            },
            "rounds": 3,
            "concurrency": 2,
        }
    )
    session = AsyncMock()
    principal = ALICE
    result = await plan_tasks_without_prices(plan, principal, session, bundle_storage)
    access.assert_awaited_once_with(session, principal, [task, second, ordinary])
    session.close.assert_awaited_once()
    assert result.trials == "6"
    assert result.tasks[task].lineups == result.tasks[second].lineups == "1"
    assert "alternate" in result.tasks[task].experiment
    assert "alternate" not in result.tasks[second].experiment
    assert [m.name for m in result.tasks[task].members] == ["lead", "worker", "clock"]
    assert [
        (m.model_in_command, m.reasoning_in_command) for m in result.tasks[task].members
    ] == [(True, True), (True, False), (False, False)]
    assert "private-" not in result.model_dump_json()
    assert result.tasks[ordinary] is None


@pytest.mark.parametrize("size", [1, 2, 11, 40])
async def test_preview_lists_every_agent_of_a_team_of_any_size(
    monkeypatch, bundle_storage, size
):
    """An agent that names no effort is listed like any other, in the author's order."""
    names = [f"bee-{n}" for n in range(size)]
    members = "".join(
        f'[[metadata.team.members]]\nname="{name}"\ncli="a"\nmodel="one"\n'
        for name in names
    )
    task = uuid4()
    digests = {task: await stored(bundle_storage, members.encode())}
    monkeypatch.setattr(
        team_plans, "read_visible_task_digests", AsyncMock(return_value=digests)
    )
    plan = team_plans.TeamPlanRequest.model_validate({"tasks": {str(task): {}}})
    result = await plan_tasks_without_prices(
        plan, object(), AsyncMock(), bundle_storage
    )
    assert [m.name for m in result.tasks[task].members] == names
    assert {m.reasoning for m in result.tasks[task].members} == {None}


@pytest.mark.parametrize(
    ("member", "harnesses", "own_command"),
    [
        ({"cli": "claude", "command": "claude {model}"}, ["claude-code"], True),
        ({"cli": "codex"}, ["codex"], False),
        ({"cli": "script", "command": "private"}, [], True),
        ({"cli": "cursor-agent", "model": "grok-4.7-high"}, ["grok-build"], False),
        ({"cli": "cursor-agent", "model": "composer-2"}, ["cursor-cli"], False),
        ({"cli": "kimi"}, ["kimi-code"], False),
    ],
)
def test_a_member_says_which_harness_picks_keep_its_command(
    member, harnesses, own_command
):
    """The page has only the program's name, and never sees the command."""
    seat = team_plans.TeamSeat.from_member({"name": "lead", **member})
    assert (seat.harnesses, seat.own_command) == (harnesses, own_command)


async def test_invisible_task_stops_before_storage(monkeypatch):
    """Never open storage before the caller's complete selection is authorized."""
    read = AsyncMock(side_effect=TaskTreeNotFound("absent"))
    monkeypatch.setattr(team_plans, "read_visible_task_digests", read)
    plan = team_plans.TeamPlanRequest.model_validate({"tasks": {str(uuid4()): {}}})
    storage = AsyncMock()
    with pytest.raises(HTTPException) as error:
        await plan_tasks_without_prices(plan, ALICE, AsyncMock(), storage)
    assert error.value.status_code == 404
    assert not storage.mock_calls


async def test_scripted_seat_is_fixed(monkeypatch, bundle_storage):
    """A proposal cannot replace a scripted seat."""
    task = uuid4()
    read = AsyncMock(return_value={task: await stored(bundle_storage, TEAM)})
    monkeypatch.setattr(team_plans, "read_visible_task_digests", read)
    plan = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {str(task): {"seats": {"clock": {"harness": "new"}}}}}
    )
    with pytest.raises(HTTPException) as error:
        await plan_tasks_without_prices(plan, ALICE, AsyncMock(), bundle_storage)
    assert error.value.status_code == 422


def test_cli_linked_group_counts_distinct_profiles():
    """Preserve the linked experiment contract outside the one-lineup HTTP schema."""
    from ge_cli_core.team import LineupChoices

    choices = LineupChoices.model_validate(
        {"axes": [{"seats": ["lead", "worker"], "choices": ["lead", "worker", "lead"]}]}
    )
    result = team_plans.plan_version(TEAM, choices, 3, 2)
    assert result is not None
    assert result.lineups == "2" and result.trials == "6"


def test_download_replays_the_same_profiles_and_counts():
    """Count a duplicate model once and replay the exact experiment through the CLI."""
    import json

    from ge_cli_core.team import LineupChoices, preview

    choices = LineupChoices.model_validate(
        {
            "profiles": {
                "alt": {"source": "lead", "model": "variant", "reasoning": "high"}
            },
            "axes": [{"seats": ["lead"], "choices": ["lead", "alt", "lead"]}],
        }
    )
    result = team_plans.plan_version(TEAM, choices, 3, 2)
    assert result is not None
    assert result.trials == "6"
    replay = json.loads(
        "".join(preview(TEAM, result.experiment.encode(), summary=False))
    )
    assert replay["trials"] == 6 and replay["concurrency"] == 2
    lead = replay["targets"][1]["members"][0]
    assert (lead["cli"], lead["model"], lead["reasoning"]) == ("a", "variant", "high")


@pytest.mark.parametrize(
    ("choices", "expected"),
    [
        (
            {"seats": {"lead": {"harness": "c", "provider_model_id": "picked"}}},
            [[("c", "picked"), ("b", "two"), ("script", None)]],
        ),
        (
            {
                "profiles": {"alt": {"source": "lead", "model": "variant"}},
                "axes": [{"seats": ["lead"], "choices": ["lead", "alt"]}],
            },
            [
                [("a", "one"), ("b", "two"), ("script", None)],
                [("a", "variant"), ("b", "two"), ("script", None)],
            ],
        ),
    ],
)
async def test_submit_plans_what_the_preview_showed(bundle_storage, choices, expected):
    """This team's preview experiment, submitted, plans the lineups and trials shown."""
    import tomllib

    from ge_cli_core.team import LineupChoices

    shown = team_plans.plan_version(TEAM, LineupChoices.model_validate(choices), 3, 2)
    experiment = tomllib.loads(shown.experiment)
    run = RunGroupLaunchRequest.model_validate(
        {
            "n_attempts": experiment.pop("rounds"),
            "max_concurrency": experiment.pop("concurrency"),
            "team_lineup": experiment,
            "sandbox": {"provider": "docker"},
        }
    )
    task = SimpleNamespace(task_id=uuid4(), org="a", name="b")
    ran = SimpleNamespace(archive_digest=await stored(bundle_storage, TEAM))
    prepared = SimpleNamespace(tasks=[SimpleNamespace(task=task, ran=ran)])
    plan = await team_submission.plan_group(bundle_storage, prepared, run, {})
    assert [[(s.cli, s.model) for s in t.seats] for t in plan.targets] == expected
    assert (shown.lineups, shown.trials) == (
        str(len(plan.targets)),
        str(len(plan.targets) * run.n_attempts),
    )
    assert run.n_attempts == 3 and run.max_concurrency == 2


def test_authored_download_includes_the_trial_settings():
    """Even the default one-round plan should produce a recognizable file."""
    import tomllib

    result = team_plans.plan_version(TEAM, team_plans.SeatChoices(), 1, 1)
    assert result is not None
    assert tomllib.loads(result.experiment) == {"rounds": 1, "concurrency": 1}


async def test_plan_version_runs_outside_the_event_loop(monkeypatch, bundle_storage):
    """Parsing and counting one workflow must leave the event loop available."""
    import threading

    task = uuid4()
    digests = {task: await stored(bundle_storage, TEAM)}
    monkeypatch.setattr(
        team_plans, "read_visible_task_digests", AsyncMock(return_value=digests)
    )
    loop_thread = threading.get_ident()
    original = team_plans.plan_version

    def checked(*args, **kwargs):
        """Check the thread at the point CPU work begins."""
        assert threading.get_ident() != loop_thread
        return original(*args, **kwargs)

    monkeypatch.setattr(team_plans, "plan_version", checked)
    plan = team_plans.TeamPlanRequest.model_validate({"tasks": {str(task): {}}})
    result = await plan_tasks_without_prices(plan, ALICE, AsyncMock(), bundle_storage)
    assert result.trials == "1"


def test_named_seat_overrides_round_trip_without_expanding_the_team():
    """Keep a credential-only choice beside a separate catalog pick."""
    import json

    from ge_cli_core.team import LineupChoices, preview

    lead_id, worker_id = str(uuid4()), str(uuid4())
    seats = {
        "lead": {"credential_id": lead_id},
        "worker": {
            "harness": "alternate",
            "provider_model_id": "provider/other",
            "credential_id": worker_id,
            "gateway": "litellm",
            "options": {"reasoning_effort": "high", "max_turns": 7},
        },
    }
    plan = team_plans.plan_version(
        TEAM, LineupChoices.model_validate({"seats": seats}), 3, 1
    )
    assert plan is not None
    assert plan.lineups == "1" and plan.trials == "3"
    result = json.loads("".join(preview(TEAM, plan.experiment.encode())))
    (target,) = result["targets"]
    assert target["seats"] == seats
    lead, worker, fixed = target["members"]
    assert (lead["cli"], lead["model"], lead["reasoning"]) == ("a", "one", "low")
    assert (worker["cli"], worker["model"], worker["reasoning"], worker["start"]) == (
        "alternate",
        "provider/other",
        "high",
        "on_message",
    )
    assert fixed["cli"] == "script"
    assert "private-" not in json.dumps(result)
    assert (
        target["digest"]
        != json.loads("".join(preview(TEAM, b"")))["targets"][0]["digest"]
    )


@pytest.mark.parametrize("name", ["missing", "clock"])
def test_seat_binding_requires_an_existing_agent(name):
    """A launch choice cannot add a seat or replace a fixed script."""
    choices = team_plans.SeatChoices.model_validate(
        {"seats": {name: {"harness": "new"}}}
    )
    with pytest.raises(ValueError, match="seat"):
        team_plans.plan_version(TEAM, choices, 1, 1)


def test_team_preview_uses_benchmark_member_pages():
    """A direct preview request cannot ask for more than one benchmark page."""
    from pydantic import ValidationError

    tasks: dict[UUID, dict] = {uuid4(): {} for _ in range(500)}
    assert len(team_plans.TeamPlanRequest.model_validate({"tasks": tasks}).tasks) == 500
    tasks[uuid4()] = {}
    with pytest.raises(ValidationError, match="500"):
        team_plans.TeamPlanRequest.model_validate({"tasks": tasks})


@pytest.mark.parametrize(
    "key,value",
    [
        ("profiles", {"v": {"source": "lead"}}),
        ("axes", []),
        ("uniform", ["lead"]),
        ("mixed", [{}]),
    ],
)
def test_web_preview_accepts_only_named_seat_changes(key, value):
    """Profile expansion stays local, outside the shared API process."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="extra_forbidden"):
        team_plans.TeamPlanRequest.model_validate(
            {"tasks": {str(uuid4()): {key: value}}}
        )


def test_single_lineup_never_expands_task_command_templates(monkeypatch):
    """A single lineup needs no runtime equivalence comparison."""
    from ge_cli_core import team

    def unexpected(*args):
        """Comparing template substitutions is for CLI experiments only."""
        raise AssertionError("expanded a template")

    monkeypatch.setattr(team, "_profile_key", unexpected)
    result = team_plans.plan_version(TEAM, team.LineupChoices(), 2, 1)
    assert result is not None
    assert (result.lineups, result.trials) == ("1", "2")


async def test_preview_large_rosters_continue_in_request_order(
    monkeypatch, bundle_storage
):
    """Page after one large roster even when the DB returns digests out of order."""
    ids = [uuid4() for _ in range(3)]
    raw = b"".join(
        f'[[metadata.team.members]]\nname="s{i}"\ncli="a"\n'.encode()
        for i in range(300)
    )
    digest = await stored(bundle_storage, raw)
    access = AsyncMock(return_value=dict.fromkeys(reversed(ids), digest))
    monkeypatch.setattr(team_plans, "read_visible_task_digests", access)
    body = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {str(k): {} for k in ids}, "rounds": 2}
    )
    result = await plan_tasks_without_prices(body, ALICE, AsyncMock(), bundle_storage)
    assert list(result.tasks) == ids[:1]
    assert result.next_offset == 1 and result.trials == "2"


@pytest.mark.parametrize(
    ("compose", "limit"),
    [(None, len(TEAM) + 40), (b"#" * 1000, 2 * len(TEAM) + 1500)],
    ids=["task.toml", "compose"],
)
async def test_preview_pages_by_total_task_bytes(
    monkeypatch, bundle_storage, compose, limit
):
    """Even small seat counts can carry large model strings or Compose files."""
    ids = [uuid4() for _ in range(2)]
    digest = await stored(bundle_storage, TEAM, compose)
    monkeypatch.setattr(team_plans, "MAX_FILE_BYTES", limit)
    monkeypatch.setattr(
        team_plans,
        "read_visible_task_digests",
        AsyncMock(return_value=dict.fromkeys(ids, digest)),
    )
    body = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {str(k): {} for k in ids}}
    )
    result = await plan_tasks_without_prices(body, ALICE, AsyncMock(), bundle_storage)
    assert list(result.tasks) == ids[:1]
    assert result.next_offset == 1 and result.trials == "1"


async def test_a_compose_file_is_read_only_for_a_task_on_the_page(
    monkeypatch, bundle_storage
):
    """A page holds the Compose files it counts, not every task's in the batch."""
    composes = [b"#" * 1000, b"-" * 1000]
    digests = {uuid4(): await stored(bundle_storage, TEAM, c) for c in composes}
    read, original = [], task_tree.read_entry

    async def record(storage, entry, *, cap):
        """Note the Compose files that are fetched."""
        raw = await original(storage, entry, cap=cap)
        read.extend([raw] if raw in composes else [])
        return raw

    monkeypatch.setattr(task_tree, "read_entry", record)
    monkeypatch.setattr(team_plans, "MAX_FILE_BYTES", 2 * len(TEAM) + 1500)
    access = AsyncMock(return_value=digests)
    monkeypatch.setattr(team_plans, "read_visible_task_digests", access)
    body = team_plans.TeamPlanRequest(
        tasks={task: team_plans.SeatChoices() for task in digests}
    )
    page = await plan_tasks_without_prices(body, object(), AsyncMock(), bundle_storage)
    assert page.next_offset == 1
    assert read == composes[:1]


@pytest.mark.parametrize("declared", [None, "1"])
def test_preview_counts_streamed_bytes_before_json(monkeypatch, declared):
    """A request without an accurate length must stop before parsing invalid JSON."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(team_plans, "MAX_FILE_BYTES", 8)
    app = FastAPI()
    app.include_router(team_plans.router)
    headers = {"Content-Type": "application/json"}
    if declared:
        headers["Content-Length"] = declared
    result = TestClient(app).post(
        "/tasks/team-plans", content=iter([b"invalid ", b"JSON"]), headers=headers
    )
    assert result.status_code == 413


def test_preview_counts_overrides_across_tasks_before_validating_values():
    """Each half fits alone. Inspect the count before expanding any bad picks."""
    seats = {str(i): {"harness": "x"} for i in range(8192)}
    tasks: dict[str, object] = {str(uuid4()): {"seats": seats} for _ in range(2)}
    tasks[str(uuid4())] = {"seats": {"bad": None}}
    with pytest.raises(HTTPException) as error:
        team_plans.TeamPlanRequest.model_validate({"tasks": tasks})
    assert error.value.status_code == 413


async def test_team_judge_export(monkeypatch, bundle_storage):
    """One judge round-trips through every version without changing the roster."""
    import json

    from ge_cli_core.team import preview

    ids = [uuid4(), uuid4()]
    digest = await stored(bundle_storage, TEAM)
    monkeypatch.setattr(
        team_plans,
        "read_visible_task_digests",
        AsyncMock(return_value=dict.fromkeys(ids, digest)),
    )
    judge = {
        "credential_id": str(uuid4()),
        "env": {
            "REWARDKIT_JUDGE": "openrouter/anthropic/claude-sonnet-4",
            "REWARDKIT_JUDGE_EFFORT": "medium",
        },
    }
    request = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {str(i): {} for i in ids}, "judge": judge}
    )
    response = await plan_tasks_without_prices(
        request, ALICE, AsyncMock(), bundle_storage
    )
    assert response.trials == "2"
    for task in ids:
        report = json.loads(
            "".join(preview(TEAM, response.tasks[task].experiment.encode()))
        )
        assert report["judge"] == judge
        assert "seats" not in report["targets"][0]


def test_judge_rejects_arbitrary_environment():
    """An experiment accepts reviewed selectors only."""
    from pydantic import ValidationError

    from ge_cli_core.team import Experiment

    with pytest.raises(ValidationError, match="judge.env"):
        Experiment.model_validate(
            {
                "judge": {
                    "env": {
                        "REWARDKIT_JUDGE": "codex",
                        "OPENAI_API_KEY": "not-a-selector",
                    }
                }
            }
        )


def test_team_preview_counts_full_machine_and_peak_concurrency():
    """An 11-seat team takes the task's own machine, twice at concurrency two."""
    raw = b"[environment]\ncpus=8\nmemory_mb=16384\n" + b"".join(
        f'[[metadata.team.members]]\nname="seat{i}"\ncli="agent"\nmodel="example"\n'.encode()
        for i in range(11)
    )
    result = team_plans.plan_version(raw, team_plans.SeatChoices(), 3, 2, batch=BATCH)
    assert result is not None and result.compute is not None
    assert result.compute.model_dump() == {
        "machine_type": "e2-standard-8",
        "vcpus": 8,
        "memory_mib": 32768,
        "peak_vms": 2,
        "peak_vcpus": 16,
        "peak_memory_mib": 65536,
    }


SIZED = b"[environment]\ncpus=1\nmemory_mb=2048\n"
SIDECAR = b"services:\n  main: {}\n  db: {image: x, cpus: 8, mem_limit: 16g}\n"
BIG_GRADER = SIZED + b"[verifier.environment]\ncpus=8\nmemory_mb=16384\n"
STEPPED = BIG_GRADER + b'[[steps]]\nname="one"\n'


@pytest.mark.parametrize(
    ("limits", "compose", "machine"),
    [
        (SIZED, None, "e2-standard-2"),
        (b"", None, "e2-standard-4"),
        (SIZED, SIDECAR, "e2-standard-16"),
        (BIG_GRADER, None, "e2-standard-2"),
        (STEPPED, None, "e2-standard-8"),
        (b"[environment]\ngpus=1\n", None, "n1-standard-4+nvidia-tesla-t4:1"),
        (
            b"[environment]\ncpus=2\nmemory_mb=4096\n",
            b"services:\n  main: {}\n  world: {image: x}\n",
            "e2-standard-4",
        ),
    ],
    ids=[
        "small",
        "unsized",
        "sidecar",
        "own grader",
        "graded in place",
        "gpu",
        "unlimited world",
    ],
)
async def test_the_preview_shows_the_machine_an_ordinary_launch_takes(
    tmp_path, monkeypatch, bundle_storage, limits, compose, machine
):
    """A team's preview, its launch and an ordinary run of the task get one machine."""

    toml = b'[task]\nname="a/b"\n' + limits + b"[[metadata.team.members]]\n"
    toml += b'name="lead"\ncli="agent"\n'
    files = {"task.toml": toml}
    if compose is not None:
        files["environment/docker-compose.yaml"] = compose
    entries = []
    for path, data in sorted(files.items()):
        blob = await bundle_storage.put_bytes(data)
        entries.append(LayerEntry(path=path, digest=blob.digest, size=blob.size_bytes))
    manifest = await bundle_storage.put_bytes(encode_layer_manifest(tuple(entries)))
    task = uuid4()
    access = AsyncMock(return_value={task: manifest.digest})
    monkeypatch.setattr(team_plans, "read_visible_task_digests", access)
    body = team_plans.TeamPlanRequest(tasks={task: team_plans.SeatChoices()})
    plan = await plan_tasks_without_prices(body, object(), AsyncMock(), bundle_storage)

    async def read(_storage, _digest, patterns):
        """The same task files, as the runner reads them from the bundle store."""
        return {path: data for path, data in files.items() if path in patterns}

    monkeypatch.setattr("ge_core.adapters.gcp_batch_runner.read_bundle_files", read)
    gpus = task_gpu_requests(toml.decode())
    kwargs = {"gpus": {k: v.model_dump(mode="json") for k, v in gpus.items()}}
    if limits == STEPPED:
        kwargs[GRADED_IN_PLACE] = True
    monkeypatch.setattr(RunnerCode, "carries", AsyncMock(return_value=True))
    subject = DraftRunSubject(None, uuid4(), uuid4(), DIGEST, DIGEST, "a")
    launched = []
    for name, agents in (
        ("ordinary", [{"name": "oracle"}]),
        ("team", team_job_config(subject)["agents"]),
    ):
        harness = Harness(tmp_path / name)
        spec = harness.spec(**kwargs)
        fields = {
            "harbor_job_config": {
                **spec.harbor_job_config,
                "n_attempts": 1,
                "agents": agents,
            }
        }
        if name == "team":
            fields["credential"] = None
            fields["team_roles"] = TeamRolePayload(
                schema_version=1, job_id=spec.job_id, roster={"members": []}, seats={}
            )
        await harness.launch(spec.model_copy(update=fields))
        launched.append(harness.batch.requests[0].machine_type)
    shown = plan.tasks[task].compute
    assert shown is not None
    assert [shown.machine_type, *launched] == [machine] * 3


async def test_a_compose_file_too_large_to_read_leaves_the_tasks_own_size(
    monkeypatch, bundle_storage
):
    """The preview neither reads such a file nor refuses the task over it."""
    compose = SIDECAR.ljust(MAX_FILE_BYTES + 1, b"#")
    task, digest = uuid4(), await stored(bundle_storage, SIZED + TEAM, compose)
    access = AsyncMock(return_value={task: digest})
    monkeypatch.setattr(team_plans, "read_visible_task_digests", access)
    body = team_plans.TeamPlanRequest(tasks={task: team_plans.SeatChoices()})
    plan = await plan_tasks_without_prices(body, object(), AsyncMock(), bundle_storage)
    assert plan.tasks[task].compute.machine_type == "e2-standard-2"


async def test_preview_prices_only_identified_gateway_models(
    monkeypatch, bundle_storage
):
    """A gateway model and judge have rates while unknown seats stay unpriced."""
    from datetime import UTC, datetime
    from decimal import Decimal
    from types import SimpleNamespace

    from ge_core.models.credential import CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    task = uuid4()
    raw = b"".join(
        f'[[metadata.team.members]]\nname="seat{i}"\ncli="agent"\nmodel="unknown"\nprompt="private-prompt"\n'.encode()
        for i in range(11)
    )
    monkeypatch.setattr(
        team_plans,
        "read_visible_task_digests",
        AsyncMock(return_value={task: await stored(bundle_storage, raw)}),
    )
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    rate = ModelPrice(Decimal("0.000002"), Decimal("0.000008"), observed)
    model = CatalogModel(
        "openai/gpt-4.1", "openrouter/openai/gpt-4.1", "GPT", price=rate
    )
    catalog = ModelCatalog(
        CredentialProvider.OPENROUTER,
        None,
        "stored",
        CatalogFreshness.FRESH,
        (model,),
        observed,
        None,
        None,
        provider_total=1,
    )
    monkeypatch.setattr(
        team_plans, "admission_snapshot", AsyncMock(return_value=catalog), raising=False
    )
    monkeypatch.setattr(
        team_plans, "list_credentials", AsyncMock(return_value=[]), raising=False
    )
    settings = SimpleNamespace(
        gcpbatch=BATCH,
        is_local_environment=False,
    )
    services = _services(
        settings=settings, litellm_proxy=SimpleNamespace(base_url="gateway")
    )
    body = team_plans.TeamPlanRequest.model_validate(
        {
            "tasks": {
                str(task): {
                    "seats": {
                        "seat0": {
                            "harness": "agent",
                            "provider_model_id": "openai/gpt-4.1",
                            "gateway": "litellm",
                        }
                    }
                }
            },
            "rounds": 3,
            "concurrency": 2,
            "judge": {"env": {"REWARDKIT_JUDGE": "openrouter/openai/gpt-4.1"}},
        }
    )
    session = AsyncMock()
    session.begin_nested = MagicMock()
    result = await team_plans.plan_tasks(
        body,
        Principal(user_id="owner", role=Role.ADMIN),
        session,
        bundle_storage,
        services,
        Mock(spec_set=[]),
        Mock(spec_set=[]),
    )
    plan = result.tasks[task]
    assert plan is not None and plan.pricing is not None
    pricing = plan.pricing
    assert pricing.judge is not None
    assert (pricing.priced_seats, pricing.unpriced_seats) == (1, 10)
    assert pricing.seats[0].input_usd_per_million == "2.000000"
    assert pricing.seats[0].output_usd_per_million == "8.000000"
    assert pricing.judge.input_usd_per_million == "2.000000"
    assert "private-prompt" not in result.model_dump_json()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


async def test_preview_unpriceable_keyed_model_does_not_break_page(monkeypatch):
    """Malformed gateway model IDs stay unpriced instead of breaking the preview."""
    from ge_core.models.credential import CredentialKind, CredentialProvider

    task, key = uuid4(), uuid4()
    member = b'[[metadata.team.members]]\nname="lead"\ncli="agent"\n'
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                "lead": {
                    "harness": "agent",
                    "provider_model_id": "not-ascii-☃",
                    "gateway": "litellm",
                    "credential_id": str(key),
                }
            }
        }
    )
    plan = team_plans.plan_version(member, choices, 1, 1, batch=BATCH)
    body = team_plans.TeamPlanRequest(tasks={task: choices})
    credential = SimpleNamespace(
        credential_id=key,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        expires_at=None,
        revoked_at=None,
    )
    monkeypatch.setattr(
        team_plans, "list_credentials", AsyncMock(return_value=[credential])
    )
    services = _services(
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
        gateway_route_lifecycle=object(),
    )
    await team_plans.price_plans(
        {task: plan},
        body,
        Principal(user_id="owner", role=Role.ADMIN),
        AsyncMock(),
        services,
        Mock(spec_set=[]),
    )
    assert plan is not None and plan.pricing is not None
    assert plan.pricing.priced_seats == 0
    assert plan.pricing.unpriced_seats == 1


async def test_preview_does_not_price_oauth_or_owner_route_for_non_owner(monkeypatch):
    """A subscription and an unavailable owner route do not acquire token rates."""
    from ge_core.models.credential import CredentialKind, CredentialProvider

    task, key = uuid4(), uuid4()
    raw = (
        b'[[metadata.team.members]]\nname="subscription"\ncli="codex"\n'
        b'[[metadata.team.members]]\nname="platform"\ncli="agent"\n'
    )
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                "subscription": {
                    "harness": "codex",
                    "provider_model_id": "openai/gpt-4.1",
                    "gateway": "litellm",
                    "credential_id": str(key),
                },
                "platform": {
                    "harness": "agent",
                    "provider_model_id": "openai/gpt-4.1",
                    "gateway": "litellm",
                },
            }
        }
    )
    plan = team_plans.plan_version(raw, choices, 1, 1, batch=BATCH)
    credentials = [
        SimpleNamespace(
            credential_id=key,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            expires_at=None,
            revoked_at=None,
        )
    ]
    monkeypatch.setattr(
        team_plans, "list_credentials", AsyncMock(return_value=credentials)
    )
    snapshot = AsyncMock()
    monkeypatch.setattr(team_plans, "admission_snapshot", snapshot)
    services = _services(
        settings=SimpleNamespace(is_local_environment=False),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
    )
    body = team_plans.TeamPlanRequest(tasks={task: choices})
    await team_plans.price_plans(
        {task: plan},
        body,
        Principal(user_id="reader", role=Role.CONTRIBUTOR),
        AsyncMock(),
        services,
        Mock(spec_set=[]),
    )
    assert plan is not None and plan.pricing is not None
    assert (plan.pricing.priced_seats, plan.pricing.unpriced_seats) == (0, 2)
    assert all(seat.input_usd_per_million is None for seat in plan.pricing.seats)
    snapshot.assert_not_awaited()


def test_invalid_sizing_metadata_does_not_refuse_team_preview():
    """A sizing parse failure leaves the existing lineup and counts available."""
    raw = (
        b'[metadata.ge]\nhost_kernel_min="invalid"\n'
        b'[[metadata.team.members]]\nname="lead"\ncli="agent"\n'
    )
    result = team_plans.plan_version(raw, team_plans.SeatChoices(), 2, 1, batch=BATCH)
    assert result is not None
    assert result.trials == "2"
    assert result.compute is None


async def test_saved_api_key_uses_its_owned_gateway_price(monkeypatch):
    """Only the caller's runnable key may select a stored own-key rate."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_api.services import jobs
    from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    task, key, foreign = uuid4(), uuid4(), uuid4()
    roster = (
        NativeAgentDefinition(
            name="agent",
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
        ),
    )
    monkeypatch.setattr(jobs, "native_agent_definitions", lambda: roster)
    raw = (
        b'[[metadata.team.members]]\nname="owned"\ncli="agent"\n'
        b'[[metadata.team.members]]\nname="foreign"\ncli="agent"\n'
    )
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                name: {
                    "harness": "agent",
                    "provider_model_id": "openai/gpt-4.1",
                    "gateway": "litellm",
                    "credential_id": str(credential),
                }
                for name, credential in (("owned", key), ("foreign", foreign))
            }
        }
    )
    plan = team_plans.plan_version(raw, choices, 1, 1, batch=BATCH)
    credential = SimpleNamespace(
        credential_id=key,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        expires_at=None,
        revoked_at=None,
    )
    monkeypatch.setattr(
        team_plans, "list_credentials", AsyncMock(return_value=[credential])
    )
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    rate = ModelPrice(Decimal("0.000002"), Decimal("0.000008"), observed)
    model = CatalogModel(
        "openai/gpt-4.1", "openrouter/openai/gpt-4.1", "GPT", price=rate
    )
    snapshot = ModelCatalog(
        CredentialProvider.OPENROUTER,
        None,
        "stored",
        CatalogFreshness.FRESH,
        (model,),
        observed,
        None,
        None,
        provider_total=1,
    )
    monkeypatch.setattr(
        team_plans, "admission_snapshot", AsyncMock(return_value=snapshot)
    )
    services = _services(
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
        gateway_route_lifecycle=object(),
    )
    await team_plans.price_plans(
        {task: plan},
        team_plans.TeamPlanRequest(tasks={task: choices}),
        Principal(user_id="owner", role=Role.ADMIN),
        AsyncMock(),
        services,
        Mock(spec_set=[]),
    )
    assert plan is not None and plan.pricing is not None
    assert (plan.pricing.priced_seats, plan.pricing.unpriced_seats) == (1, 1)
    assert plan.pricing.seats[0].input_usd_per_million == "2.000000"
    assert plan.pricing.seats[1].input_usd_per_million is None


@pytest.mark.parametrize("checked_days_ago", [0, 31])
@pytest.mark.parametrize("broken", [None, "query", "entry"])
async def test_saved_key_seats_price_as_their_launch_does(
    monkeypatch, broken, checked_days_ago
):
    """A seat takes the row's or its own provider's price, never another seller's,
    and a saved list that cannot be read leaves the preview standing."""
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from sqlalchemy.exc import SQLAlchemyError

    from ge_api.services import jobs
    from ge_api.services.user_cli_models import UNVERSIONED, _entry
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.cli_listing import model_to_json
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        CatalogUnavailableReason,
        ModelCatalog,
        ModelPrice,
    )

    now = datetime.now(UTC)
    # Re-dated from today: inside the row's window, then past it, which changes nothing.
    checked = (now - timedelta(days=checked_days_ago)).date()
    deepseek = MODEL_PROVIDERS["deepseek"]
    deepseek = replace(
        deepseek,
        static_prices=tuple(
            replace(price, verified_on=checked) for price in deepseek.static_prices
        ),
    )
    rows = deepseek.static_prices_by_slug

    def listed(model_id, price, age, reason=None):
        """One saved-list model with a per-token (input, output) price."""
        return CatalogModel(
            model_id,
            f"x/{model_id}",
            model_id,
            price=ModelPrice(*price, now - age),
            availability_reason=reason,
        )

    def entry(models, age):
        """One key's list as `record_listing` stores it."""
        return _entry(
            models=[model_to_json(model) for model in models],
            reason=None,
            reported_version=None,
            listed_at=now - age,
        )

    task, ds_key, fresh_key, old_key = uuid4(), uuid4(), uuid4(), uuid4()
    hour, days = timedelta(hours=1), timedelta(days=3)
    rate = (Decimal("0.000002"), Decimal("0.000008"))
    saved = [
        SimpleNamespace(
            harness="deepseek",
            requested=[],
            versions={
                UNVERSIONED: {
                    str(ds_key): entry(
                        [
                            listed(slug, deepseek.price_for_model(slug), days)
                            for slug in rows
                        ],
                        days,
                    )
                }
            },
        ),
        SimpleNamespace(
            harness="cheaperinference",
            requested=[],
            versions={
                UNVERSIONED: {
                    str(fresh_key): entry(
                        [
                            listed("fresh", rate, hour),
                            listed(
                                "gone",
                                rate,
                                hour,
                                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
                            ),
                        ],
                        hour,
                    ),
                    str(old_key): entry([listed("fresh", rate, days)], days),
                }
            },
        ),
    ]
    if broken == "entry":
        saved[1].versions[UNVERSIONED][str(fresh_key)]["models"] = [{"id": "fresh"}]
    seats = (
        ("flash", "deepseek/deepseek-flash", ds_key),
        ("pro", "deepseek/deepseek-v4-pro", ds_key),
        ("fresh", "cheaperinference/fresh", fresh_key),
        ("gone", "cheaperinference/gone", fresh_key),
        ("old", "cheaperinference/fresh", old_key),
    )
    raw = "".join(
        f'[[metadata.team.members]]\nname="{name}"\ncli="agent"\n'
        for name, _, _ in seats
    ).encode()
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                name: {
                    "harness": "agent",
                    "provider_model_id": model,
                    "gateway": "litellm",
                    "credential_id": str(key),
                }
                for name, model, key in seats
            }
        }
    )
    judge = team_plans.TeamJudge(
        env={"REWARDKIT_JUDGE": "openai/byok/deepseek/deepseek-flash"},
        credential_id=ds_key,
    )
    plan = team_plans.plan_version(raw, choices, 1, 1, judge, batch=BATCH)
    credentials = [
        SimpleNamespace(
            credential_id=key,
            user_id="owner",
            provider=provider,
            kind=CredentialKind.API_KEY,
            expires_at=None,
            revoked_at=None,
        )
        for key, provider in (
            (ds_key, CredentialProvider.DEEPSEEK),
            (fresh_key, CredentialProvider.CHEAPERINFERENCE),
            (old_key, CredentialProvider.CHEAPERINFERENCE),
        )
    ]
    monkeypatch.setattr(jobs, "native_agent_definitions", lambda: ())
    monkeypatch.setattr(
        team_plans, "list_credentials", AsyncMock(return_value=credentials)
    )
    # OpenRouter lists the DeepSeek name at its own, lower rate.
    other_seller = ModelPrice(Decimal("0.000000756"), Decimal("0.000001586"), now)
    public = ModelCatalog(
        CredentialProvider.OPENROUTER,
        None,
        "stored",
        CatalogFreshness.FRESH,
        (CatalogModel("deepseek/deepseek-v4-pro", "x", "x", price=other_seller),),
        now,
        None,
        None,
        provider_total=1,
    )
    monkeypatch.setattr(
        team_plans, "admission_snapshot", AsyncMock(return_value=public)
    )
    services = _services(
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
        gateway_route_lifecycle=object(),
    )
    session = AsyncMock()
    session.scalars.return_value = saved
    if broken == "query":
        session.scalars.side_effect = SQLAlchemyError("no list")
    await team_plans.price_plans(
        {task: plan},
        team_plans.TeamPlanRequest(tasks={task: choices}, judge=judge),
        Principal(user_id="owner", role=Role.ADMIN),
        session,
        services,
        ModelCatalogService(
            {"openrouter": Mock(spec_set=[])},
            {**MODEL_PROVIDERS, "deepseek": deepseek},
        ),
    )
    assert plan is not None and plan.pricing is not None
    priced = {
        seat.name: seat.input_usd_per_million
        and (
            Decimal(seat.input_usd_per_million),
            Decimal(seat.output_usd_per_million),
        )
        for seat in plan.pricing.seats
    }
    listed_rate = (Decimal(2), Decimal(8))
    assert priced == {
        **{
            name: (row.input_usd_per_million, row.output_usd_per_million)
            for name, row in (
                ("flash", rows["deepseek-flash"]),
                ("pro", rows["deepseek-v4-pro"]),
            )
        },
        "fresh": listed_rate if broken is None else None,
        "gone": None,
        "old": None,
    }
    assert plan.pricing.judge is not None
    assert (
        Decimal(plan.pricing.judge.input_usd_per_million)
        == rows["deepseek-flash"].input_usd_per_million
    )
    if checked_days_ago:
        assert {seat.observed_at.date() for seat in plan.pricing.seats[:2]} == {checked}
    # One read serves every key, and none is read per seat.
    session.scalars.assert_awaited_once()
    session.get.assert_not_awaited()
    assert session.rollback.await_count == (broken == "query")


@pytest.mark.parametrize("participant", ["seat", "judge"])
async def test_gateway_price_uses_stored_alias_for_seat_and_judge(
    monkeypatch, participant
):
    """Wrapped judges and seats resolve the same stored gateway model rate."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_core.ports.model_gateway import CatalogModel, ModelPrice

    task = uuid4()
    raw = b'[[metadata.team.members]]\nname="lead"\ncli="agent"\n'
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                "lead": {
                    "harness": "agent",
                    "provider_model_id": "cheaperinference/glm-5.3-flash",
                    "gateway": "litellm",
                }
            }
        }
    )
    judge = team_plans.TeamJudge(
        env={"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"}
    )
    body = team_plans.TeamPlanRequest(tasks={task: choices}, judge=judge)
    plan = team_plans.plan_version(raw, choices, 1, 1, judge, batch=BATCH)
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    row = CatalogModel(
        provider_model_id="cheaperinference/glm-5.3-flash",
        harbor_model_name="openai/cheaperinference/glm-5.3-flash",
        provider="cheaperinference",
        display_name="GLM",
        price=ModelPrice(Decimal("0.000001"), Decimal("0.000004"), observed),
    )
    monkeypatch.setattr(
        team_plans, "stored_gateway_models", AsyncMock(return_value=(row,))
    )
    services = _services(
        settings=SimpleNamespace(is_local_environment=False),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
    )
    await team_plans.price_plans(
        {task: plan},
        body,
        Principal(user_id="owner", role=Role.ADMIN),
        AsyncMock(),
        services,
        Mock(spec_set=[]),
    )
    assert plan is not None and plan.pricing is not None
    rate = plan.pricing.seats[0] if participant == "seat" else plan.pricing.judge
    assert rate is not None
    assert rate.input_usd_per_million == "1.000000"
    assert rate.output_usd_per_million == "4.000000"


async def test_self_hosted_judge_does_not_borrow_public_model_rate(monkeypatch):
    """A self-hosted alias must not be priced as a same-named public model."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_core.models.credential import CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    task = uuid4()
    raw = b'[[metadata.team.members]]\nname="lead"\ncli="agent"\n'
    choices = team_plans.SeatChoices()
    judge = team_plans.TeamJudge(env={"REWARDKIT_JUDGE": "openai/sh-deadbeef-model"})
    body = team_plans.TeamPlanRequest(tasks={task: choices}, judge=judge)
    plan = team_plans.plan_version(raw, choices, 1, 1, judge, batch=BATCH)
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    row = CatalogModel(
        provider_model_id="openai/sh-deadbeef-model",
        harbor_model_name="openrouter/openai/sh-deadbeef-model",
        display_name="model",
        price=ModelPrice(Decimal("0.000001"), Decimal("0.000004"), observed),
    )
    snapshot = ModelCatalog(
        CredentialProvider.OPENROUTER,
        None,
        "stored",
        CatalogFreshness.FRESH,
        (row,),
        observed,
        None,
        None,
        provider_total=1,
    )
    monkeypatch.setattr(
        team_plans, "admission_snapshot", AsyncMock(return_value=snapshot)
    )
    services = _services(
        settings=SimpleNamespace(is_local_environment=False),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
    )
    await team_plans.price_plans(
        {task: plan},
        body,
        Principal(user_id="owner", role=Role.ADMIN),
        AsyncMock(),
        services,
        Mock(spec_set=[]),
    )
    assert plan is not None and plan.pricing is not None
    assert plan.pricing.judge is not None
    assert plan.pricing.judge.input_usd_per_million is None


@pytest.mark.parametrize(
    ("selector", "key_provider", "public_id", "priced"),
    [
        ("openai/byok/openrouter/openai/gpt-4.1", "openrouter", "openai/gpt-4.1", True),
        ("openai/byok/openai/gpt-4.1", "openai", "openai/gpt-4.1", True),
        (
            "openai/byok/anthropic/claude-opus-5-5",
            "anthropic",
            "anthropic/claude-opus-5.5",
            True,
        ),
        (
            "openai/byok/deepseek/deepseek-chat",
            "deepseek",
            "deepseek/deepseek-chat",
            True,
        ),
        ("openrouter/openai/gpt-4.1", "openrouter", "openai/gpt-4.1", True),
        ("openai/byok/openai/gpt-4.1", "anthropic", "openai/gpt-4.1", False),
        ("openai/byok/openai/gpt-4.1", "openai", "other/gpt-4.1", False),
        ("openai/byok/openai/gpt-4.1", None, "openai/gpt-4.1", False),
        (
            "openai/byok/cheaperinference/glm-5.3-flash",
            "cheaperinference",
            "cheaperinference/glm-5.3-flash",
            False,
        ),
        (
            "openai/byok/gradiated/Qwen/Qwen3.8-27B",
            "gradiated",
            "qwen/qwen3.8-27b",
            False,
        ),
    ],
)
async def test_own_key_judge_keeps_its_selected_public_rate(
    monkeypatch, selector, key_provider, public_id, priced
):
    """A matching key and provider namespace are both required to quote a judge."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    task, key = uuid4(), uuid4()
    raw = b'[[metadata.team.members]]\nname="lead"\ncli="agent"\n'
    choices = team_plans.SeatChoices()
    judge = team_plans.TeamJudge(
        env={"REWARDKIT_JUDGE": selector},
        credential_id=key if key_provider else None,
    )
    body = team_plans.TeamPlanRequest(tasks={task: choices}, judge=judge)
    plan = team_plans.plan_version(raw, choices, 1, 1, judge, batch=BATCH)
    credential = SimpleNamespace(
        credential_id=key,
        provider=CredentialProvider(key_provider or "openai"),
        kind=CredentialKind.API_KEY,
        expires_at=None,
        revoked_at=None,
    )
    monkeypatch.setattr(
        team_plans, "list_credentials", AsyncMock(return_value=[credential])
    )
    observed = datetime.now(UTC)
    row = CatalogModel(
        provider_model_id=public_id,
        harbor_model_name=f"openrouter/{public_id}",
        display_name=public_id,
        price=ModelPrice(Decimal("0.000002"), Decimal("0.000008"), observed),
    )
    snapshot = ModelCatalog(
        CredentialProvider.OPENROUTER,
        None,
        "stored",
        CatalogFreshness.FRESH,
        (row,),
        observed,
        None,
        None,
        provider_total=1,
    )
    monkeypatch.setattr(
        team_plans, "admission_snapshot", AsyncMock(return_value=snapshot)
    )
    services = _services(
        settings=SimpleNamespace(cheaperinference_byok_enabled=True),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
        gateway_route_lifecycle=object(),
    )
    await team_plans.price_plans(
        {task: plan},
        body,
        Principal(user_id="owner", role=Role.ADMIN),
        AsyncMock(),
        services,
        ModelCatalogService({"openrouter": Mock(spec_set=[])}),
    )
    assert plan is not None and plan.pricing is not None
    assert plan.pricing.judge is not None
    if not priced:
        assert plan.pricing.judge.input_usd_per_million is None
        assert plan.pricing.judge.output_usd_per_million is None
        assert plan.pricing.judge.observed_at is None
        return
    assert plan.pricing.judge.input_usd_per_million == "2.000000"
    assert plan.pricing.judge.output_usd_per_million == "8.000000"


@pytest.mark.parametrize(
    "model",
    [
        "self-hosted/gpt-4.1",
        "openai/sh-deadbeef-model",
        "openrouter/openai/sh-deadbeef-model",
    ],
)
@pytest.mark.parametrize("keyed", [False, True])
def test_reserved_team_price_routes(model, keyed, monkeypatch):
    """A provider prefix must not turn a private endpoint into a public quote."""
    from ge_api.services import jobs
    from ge_core.models.credential import CredentialProvider

    monkeypatch.setattr(jobs, "native_agent_definitions", lambda: ())
    seat = team_plans.SeatTarget(
        harness="codex",
        provider_model_id=model,
        credential_id=uuid4() if keyed else None,
        gateway="litellm",
    )
    provider = CredentialProvider.OPENROUTER if keyed else None
    assert team_plans._price_route(seat, provider) is None


@pytest.mark.parametrize(
    "selector",
    [
        "openai/byok/openai/sh-deadbeef-model",
        "openai/byok/openrouter/openai/sh-deadbeef-model",
        "openai/byok/gradiated/self-hosted/model",
    ],
)
def test_reserved_team_price_routes_for_judges(selector):
    """A keyed judge must not borrow a public rate for a wrapped endpoint."""
    judge = team_plans.TeamJudge(
        env={"REWARDKIT_JUDGE": selector}, credential_id=uuid4()
    )
    assert team_plans._price_route(judge) is None


@pytest.mark.parametrize("provider_id", MODEL_PROVIDERS)
def test_price_routes_follow_the_provider_registry(monkeypatch, provider_id):
    """Keyed seats and judges keep the same provider ID, including slashed IDs."""
    from ge_api.services import jobs

    monkeypatch.setattr(jobs, "native_agent_definitions", lambda: ())
    provider = MODEL_PROVIDERS[provider_id]
    model = {
        "openrouter": "openai/gpt-4.1",
        "cheaperinference": "glm-5.3-flash",
        "deepseek": "deepseek-flash",
        "gradiated": "Qwen/Qwen3.8-27B",
        "openai": "gpt-4.1",
        "anthropic": "claude-opus-5-5",
    }.get(provider_id)
    key = uuid4()
    if model is None:
        if provider_id in {"agy", "codex", "claude-code", "self-hosted"}:
            selector = (
                "openai/sh-deadbeef-model"
                if provider_id == "self-hosted"
                else provider_id
            )
            judge = team_plans.TeamJudge(env={"REWARDKIT_JUDGE": selector})
            assert team_plans._price_route(judge) is None
        else:
            seat = team_plans.SeatTarget(
                harness="agent",
                provider_model_id=f"{provider.harbor_model_prefix}/model",
                credential_id=key,
                gateway="litellm",
            )
            assert team_plans._price_route(seat, provider.credential_provider) is None
        return

    seat = team_plans.SeatTarget(
        harness="agent",
        provider_model_id=f"{provider_id}/{model}",
        credential_id=key,
        gateway="litellm",
    )
    judge = team_plans.TeamJudge(
        env={"REWARDKIT_JUDGE": f"openai/byok/{provider_id}/{model}"},
        credential_id=key,
    )
    assert team_plans._price_route(seat, provider.credential_provider) == (
        provider,
        model,
    )
    assert team_plans._price_route(judge) == (provider, model)


async def test_pricing_releases_session_before_routing_seats(monkeypatch):
    """Catalog reads finish and the session closes before seat routing begins."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    task, key = uuid4(), uuid4()
    raw = (
        b'[[metadata.team.members]]\nname="keyed"\ncli="agent"\n'
        b'[[metadata.team.members]]\nname="platform"\ncli="agent"\n'
    )
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                "keyed": {
                    "harness": "agent",
                    "provider_model_id": "openai/gpt-4.1",
                    "gateway": "litellm",
                    "credential_id": str(key),
                },
                "platform": {
                    "harness": "agent",
                    "provider_model_id": "cheaperinference/glm-5.3-flash",
                    "gateway": "litellm",
                },
            }
        }
    )
    judge = team_plans.TeamJudge(
        env={"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"}
    )
    body = team_plans.TeamPlanRequest(tasks={task: choices}, judge=judge)
    plan = team_plans.plan_version(raw, choices, 1, 1, judge, batch=BATCH)
    credential = SimpleNamespace(
        credential_id=key,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        expires_at=None,
        revoked_at=None,
    )
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    price = ModelPrice(Decimal("0.000001"), Decimal("0.000004"), observed)
    public = CatalogModel(
        "openai/gpt-4.1", "openrouter/openai/gpt-4.1", "GPT", price=price
    )
    snapshot = ModelCatalog(
        CredentialProvider.OPENROUTER,
        None,
        "stored",
        CatalogFreshness.FRESH,
        (public,),
        observed,
        None,
        None,
        provider_total=1,
    )
    gateway = CatalogModel(
        "cheaperinference/glm-5.3-flash",
        "openai/cheaperinference/glm-5.3-flash",
        "GLM",
        provider="cheaperinference",
        price=price,
    )
    session = AsyncMock()
    events = []

    async def credentials(*args, **kwargs):
        """Record the credential snapshot while the fake session is open."""
        assert session.close.await_count == 0
        events.append("credentials")
        return [credential]

    async def public_snapshot(*args, **kwargs):
        """Record the public snapshot while the fake session is open."""
        assert session.close.await_count == 1
        events.append("public")
        return snapshot

    async def gateway_snapshot(*args, **kwargs):
        """Record the gateway snapshot while the fake session is open."""
        assert session.close.await_count == 1
        events.append("gateway")
        return (gateway,)

    def route(*args, **kwargs):
        """Refuse a seat routing call while the session is checked out."""
        assert session.close.await_count == 2
        assert {"credentials", "public", "gateway"} <= set(events)
        events.append("route")
        return MODEL_PROVIDERS["openrouter"]

    monkeypatch.setattr(team_plans, "list_credentials", credentials)
    monkeypatch.setattr(team_plans, "admission_snapshot", public_snapshot)
    monkeypatch.setattr(team_plans, "stored_gateway_models", gateway_snapshot)
    monkeypatch.setattr(team_plans, "_byok_launch_row", route)
    services = _services(
        settings=SimpleNamespace(
            is_local_environment=False, cheaperinference_byok_enabled=True
        ),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
        gateway_route_lifecycle=object(),
    )
    await team_plans.price_plans(
        {task: plan},
        body,
        Principal(user_id="owner", role=Role.ADMIN),
        session,
        services,
        Mock(spec_set=[]),
    )
    assert plan is not None and plan.pricing is not None
    assert plan.pricing.priced_seats == 2
    assert plan.pricing.judge is not None
    assert plan.pricing.judge.input_usd_per_million == "1.000000"
    assert [seat.input_usd_per_million for seat in plan.pricing.seats] == [
        "1.000000",
        "1.000000",
    ]
    assert events[-1] == "route"


async def test_pricing_reads_the_current_snapshot_on_each_request(monkeypatch):
    """A later preview reflects a changed stored rate without process caching."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_core.models.credential import CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    task = uuid4()
    raw = b'[[metadata.team.members]]\nname="lead"\ncli="agent"\n'
    choices = team_plans.SeatChoices.model_validate(
        {
            "seats": {
                "lead": {
                    "harness": "agent",
                    "provider_model_id": "openai/gpt-4.1",
                    "gateway": "litellm",
                }
            }
        }
    )
    body = team_plans.TeamPlanRequest(tasks={task: choices})
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    snapshots = []
    for input_rate in ("0.000001", "0.000003"):
        model = CatalogModel(
            "openai/gpt-4.1",
            "openrouter/openai/gpt-4.1",
            "GPT",
            price=ModelPrice(Decimal(input_rate), Decimal("0.000004"), observed),
        )
        snapshots.append(
            ModelCatalog(
                CredentialProvider.OPENROUTER,
                None,
                "stored",
                CatalogFreshness.FRESH,
                (model,),
                observed,
                None,
                None,
                provider_total=1,
            )
        )
    monkeypatch.setattr(
        team_plans, "admission_snapshot", AsyncMock(side_effect=snapshots)
    )
    services = _services(
        settings=SimpleNamespace(is_local_environment=False),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
    )
    rates = []
    for _ in range(2):
        plan = team_plans.plan_version(raw, choices, 1, 1, batch=BATCH)
        await team_plans.price_plans(
            {task: plan},
            body,
            Principal(user_id="owner", role=Role.ADMIN),
            AsyncMock(),
            services,
            Mock(spec_set=[]),
        )
        assert plan is not None and plan.pricing is not None
        rates.append(plan.pricing.seats[0].input_usd_per_million)
    assert rates == ["1.000000", "3.000000"]


@pytest.mark.parametrize("provider", ["openai", "openrouter", "platform"])
async def test_seat_prices_do_not_rescan_the_snapshot(monkeypatch, provider):
    """Different selections on one page share the catalog lookup work."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_api.services import jobs
    from ge_cli_core.models import provider_upstreams
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
    )

    class Rows(tuple):
        """Count traversals of the stored catalog without changing row order."""

        scans = 0

        def __iter__(self):
            """Observe actual reads, including unsuccessful searches."""
            self.scans += 1
            return super().__iter__()

    observed = datetime.now(UTC)
    prefix = "cheaperinference" if provider == "platform" else "openai"
    task, key = uuid4(), uuid4()
    picks = {}
    models = []
    for i in range(12):
        model = f"{prefix}/test-{i}"
        picks[f"s{i}"] = dict(
            harness="agent",
            provider_model_id=model,
            credential_id=None if provider == "platform" else key,
            gateway="litellm",
        )
        if i < 10:
            price = ModelPrice(
                Decimal(i + 1) / 1_000_000, Decimal("0.000004"), observed
            )
            models.append(
                CatalogModel(model, f"openrouter/{model}", model, price=price)
            )

    if provider != "openai":
        from dataclasses import replace

        from ge_core.ports.model_gateway import CatalogUnavailableReason

        models.insert(
            0,
            replace(
                models[0],
                availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
                price=models[1].price,
            ),
        )
        models.append(replace(models[1], price=models[2].price))
    choices = team_plans.SeatChoices.model_validate({"seats": picks})
    raw = "".join(
        f'[[metadata.team.members]]\nname="{name}"\ncli="agent"\n' for name in picks
    )
    plan = team_plans.plan_version(raw.encode(), choices, 1, 1, batch=BATCH)
    tasks = {task: choices}
    plans = {task: plan}
    if provider == "openrouter":
        other = uuid4()
        tasks[other] = team_plans.SeatChoices.model_validate(
            {
                "seats": {
                    "s0": picks["s0"],
                    "s1": dict(picks["s0"], credential_id=uuid4()),
                }
            }
        )
        plans[other] = team_plans.plan_version(
            raw.encode(), tasks[other], 1, 1, batch=BATCH
        )
    rows = Rows(models)
    monkeypatch.setattr(jobs, "native_agent_definitions", lambda: ())
    if provider == "platform":
        monkeypatch.setattr(
            team_plans, "stored_gateway_models", AsyncMock(return_value=rows)
        )
    else:
        credential = SimpleNamespace(
            credential_id=key,
            provider=CredentialProvider(provider),
            kind=CredentialKind.API_KEY,
            expires_at=None,
            revoked_at=None,
        )
        monkeypatch.setattr(
            team_plans, "list_credentials", AsyncMock(return_value=[credential])
        )
        snapshot = ModelCatalog(
            CredentialProvider.OPENROUTER,
            None,
            "stored",
            CatalogFreshness.FRESH,
            rows,
            observed,
            None,
            None,
            provider_total=len(rows),
        )
        monkeypatch.setattr(
            team_plans, "admission_snapshot", AsyncMock(return_value=snapshot)
        )
    services = _services(
        settings=SimpleNamespace(
            is_local_environment=False, cheaperinference_byok_enabled=True
        ),
        litellm_proxy=SimpleNamespace(base_url="gateway"),
        gateway_route_lifecycle=object(),
    )
    with (
        patch.object(
            provider_upstreams,
            "_comparable_model_id",
            wraps=provider_upstreams._comparable_model_id,
        ) as normalize,
        patch.object(
            team_plans.asyncio, "to_thread", wraps=team_plans.asyncio.to_thread
        ) as worker,
        patch.object(
            team_plans, "_byok_launch_row", wraps=team_plans._byok_launch_row
        ) as route,
    ):
        await team_plans.price_plans(
            plans,
            team_plans.TeamPlanRequest(tasks=tasks),
            Principal(user_id="viewer", role=Role.ADMIN),
            AsyncMock(),
            services,
            ModelCatalogService({"openrouter": Mock(spec_set=[])}),
        )
    assert plan is not None and plan.pricing is not None
    assert (plan.pricing.priced_seats, plan.pricing.unpriced_seats) == (10, 2)
    assert plan.pricing.seats[0].input_usd_per_million == "1.000000"
    assert plan.pricing.seats[9].input_usd_per_million == "10.00000"
    assert rows.scans <= 2
    assert normalize.call_count <= len(rows) + len(picks)
    if provider == "platform":
        worker.assert_not_awaited()
        return
    worker.assert_awaited_once()
    assert route.call_count == len(picks)
    if provider != "openrouter":
        return
    second = plans[other]
    assert second is not None and second.pricing is not None
    assert second.pricing.seats[0].input_usd_per_million == "1.000000"
    assert second.pricing.seats[1].input_usd_per_million is None


#: Two seats of one runtime, a seat of another CLI, and a script.
KEYED_TEAM = b"""
[[metadata.team.members]]
name="lead"
cli="claude-code"
model="opus"
[[metadata.team.members]]
name="worker"
cli="claude-code"
model="opus"
[[metadata.team.members]]
name="reviewer"
cli="codex"
model="sol"
[[metadata.team.members]]
name="clock"
cli="script"
command="private-script"
"""
HOME = saved(UUID(int=61), "anthropic", label="home", is_default=True)
WORK = saved(UUID(int=62), "anthropic", label="work")
OPENAI = saved(UUID(int=63), "openai", label="codex sign-in")
LISTS = {HOME: ("opus",), WORK: ("opus",), OPENAI: ("sol",)}
#: A second sign-in beside `WORK`, with neither marked the default.
PLAIN = saved(UUID(int=64), "anthropic", label="home")
#: The launch's own words for each seat it would refuse.
NO_KEY = (
    "a model seat needs a saved credential, and none was picked or could be chosen "
    "for it"
)
TWO_KEYS = (
    "more than one stored credential could run this job ('home', 'work'); name one "
    "explicitly with credential_id"
)
UNLISTED = "expected one exact team model in the credential catalog"
#: A harness pick as the picker sends it when the harness's row names no key.
CODEX_PICK = {"harness": "codex", "provider_model_id": "openai/sol"}


def _named(key, effort=None):
    """A seat's key, and the effort it runs at, as the preview answers them."""
    return {
        "id": str(key.credential_id),
        "label": key.label,
        "provider": key.provider.value,
        "effort": effort,
        "refusal": None,
    }


def _refused(reason):
    """A seat the launch would refuse, as the preview answers it."""
    return dict.fromkeys(("id", "label", "provider", "effort")) | {"refusal": reason}


async def _keyed_preview(
    monkeypatch,
    bundle_storage,
    lists,
    *,
    seats=None,
    judge=None,
    tasks=1,
    team=KEYED_TEAM,
    releases=None,
):
    """Each task's plan of *team* with *lists*' keys saved, one list per key, plus
    the keys whose list was read and the session."""
    rows = {key.credential_id: key for key in lists}
    models = {key.credential_id: names for key, names in lists.items()}
    reads = []

    async def read(_session, source, key, **asked):
        """The list this key stored, or the error it raises; codex lists by release."""
        reads.append(key.credential_id)
        if releases is not None:
            releases.append(asked.get("version"))
        names = models[key.credential_id]
        if isinstance(names, Exception):
            raise names
        # Only the codex row's list names a release; an API key's account list has none.
        release = LISTED_RELEASE if getattr(source, "id", None) == "codex" else None
        models_listed = names if isinstance(names, dict) else dict.fromkeys(names, ())
        return listing(key, models_listed, release)

    async def usable(_session, *, credential_id, **_):
        """The caller's saved key of that id."""
        if credential_id not in rows:
            raise credentials.CredentialNotFound("no such credential")
        return rows[credential_id]

    needs = {
        "claude-code": (CredentialProvider.ANTHROPIC, frozenset({LOGIN})),
        "codex": (CredentialProvider.OPENAI, frozenset({LOGIN})),
    }
    monkeypatch.setattr(team_submission, "user_listed_catalog", read)
    monkeypatch.setattr(team_submission, "credential_models_catalog", read)
    newest = AsyncMock(return_value=SimpleNamespace(version=NEWEST_RELEASE))
    monkeypatch.setattr(harness_releases, "newest_release", newest)
    stored_keys = AsyncMock(return_value=list(lists))
    monkeypatch.setattr(jobs_service, "list_credentials", stored_keys)
    monkeypatch.setattr(credentials, "list_credentials", stored_keys)
    monkeypatch.setattr(credentials, "assert_usable_for_run", usable)
    # What Harbor's roster answers; loading it takes seconds.
    for reader in (credentials, team_submission):
        monkeypatch.setattr(
            reader,
            "credential_requirements_for_agents",
            lambda agents: [needs.get(agent) for agent in agents],
        )
    ids = [uuid4() for _ in range(tasks)]
    digest = await stored(bundle_storage, team)
    monkeypatch.setattr(
        team_plans,
        "read_visible_task_digests",
        AsyncMock(return_value=dict.fromkeys(ids, digest)),
    )
    body = team_plans.TeamPlanRequest.model_validate(
        {
            "tasks": {str(task): {"seats": seats or {}} for task in ids},
            **({"judge": {"env": JUDGE_ENV, "credential_id": judge}} if judge else {}),
        }
    )
    session = AsyncMock()
    session.get = AsyncMock(side_effect=lambda _model, key: rows[key])
    result = await plan_tasks_without_prices(body, ALICE, session, bundle_storage)
    return [result.tasks[task] for task in ids], reads, session


#: The release a launch would freeze for a picked harness.
NEWEST_RELEASE = "0.179.0"
#: Two models on one CLI, so two seats are checked against one key.
MIXED_TEAM = b"""
[[metadata.team.members]]
name="lead"
cli="claude-code"
model="opus"
[[metadata.team.members]]
name="worker"
cli="claude-code"
model="sonnet"
"""


#: The same two seats on a harness that takes any saved key that can run it.
ANY_KEY_TEAM = (
    MIXED_TEAM.replace(b'"claude-code"', b'"pi"')
    .replace(b'"opus"', b'"openai/sol"')
    .replace(b'"sonnet"', b'"openai/luna"')
)
API_KEY = saved(UUID(int=65), "openai", CredentialKind.API_KEY, label="api")


def _keys(plan):
    """A plan's seat keys as the response carries them."""
    return plan.model_dump(mode="json")["seat_keys"]


@pytest.mark.parametrize(
    "levels", [["low", "high"], ["low"], [], None, "gone", "over", "error"]
)
async def test_preview_checks_explicit_self_hosted_effort(
    monkeypatch, bundle_storage, levels
):
    """Changed levels name the seat. A failed read keeps the plan."""
    alias = "sh-00000001-local-demo"
    read = AsyncMock(return_value={})
    if levels == "error":
        read.side_effect = RuntimeError("offline")
    elif levels != "gone":
        row = model_row(
            "local/demo",
            gateway_alias=alias,
            reasoning_efforts=[] if levels == "over" else levels,
            copied_over_budget=levels == "over",
        )
        read.return_value = {alias: endpoints._alias_facts(alias, row, endpoint_row())}
    monkeypatch.setattr(team_submission, "owned_alias_facts", read)
    pick = dict(
        CODEX_PICK,
        provider_model_id=alias,
        gateway="litellm",
        options={"reasoning_effort": "high"},
    )
    plans, _, session = await _keyed_preview(
        monkeypatch, bundle_storage, LISTS, seats={"reviewer": pick}, tasks=2
    )
    for plan in plans:
        keys = _keys(plan)
        assert keys["lead"] == _named(HOME)
        if levels == "gone":
            assert "not served" in keys["reviewer"]["refusal"]
        elif levels == "over":
            assert keys["reviewer"] == _refused(endpoints.OVER_COPIED_BUDGET_REFUSAL)
        elif levels in (["low"], [], None):
            assert "not offered" in keys["reviewer"]["refusal"]
        else:
            assert "reviewer" not in keys
    read.assert_awaited_once_with(session, user_id=ALICE.user_id, aliases=[alias])


async def test_preview_names_the_key_the_launch_gives_an_untouched_seat(
    monkeypatch, bundle_storage
):
    """The default key of each seat's CLI, read once however many seats share it."""
    plans, reads, session = await _keyed_preview(
        monkeypatch, bundle_storage, LISTS, tasks=2
    )
    claude = _named(HOME)
    for plan in plans:
        assert _keys(plan) == {
            "lead": claude,
            "worker": claude,
            "reviewer": _named(OPENAI),
        }
    assert reads == [HOME.credential_id, OPENAI.credential_id]
    # One choice per runtime: two tasks share them, and the script seat makes none.
    assert session.begin_nested.call_count == 2
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "lists, reason",
    [
        ({}, NO_KEY),
        ({PLAIN: ("opus",), WORK: ("opus",)}, TWO_KEYS),
        ({HOME: ("sonnet",)}, UNLISTED),
    ],
    ids=["no saved key", "two and no default", "a list without the model"],
)
async def test_preview_gives_the_launchs_reason_for_a_seat_it_would_refuse(
    monkeypatch, bundle_storage, lists, reason
):
    """The seat shows what the launch would say, without the seat's name."""
    [plan], _, _ = await _keyed_preview(monkeypatch, bundle_storage, lists)
    assert _keys(plan)["lead"] == _refused(reason)
    assert (plan.trials, len(plan.members)) == ("1", 4)


async def test_preview_names_the_key_of_a_harness_pick_that_carries_none(
    monkeypatch, bundle_storage
):
    """The launch chooses for it too; a gateway or keyed pick has nothing to add."""
    seats = {
        "lead": CODEX_PICK,
        "worker": {**CODEX_PICK, "gateway": "litellm"},
        "reviewer": {**CODEX_PICK, "credential_id": str(OPENAI.credential_id)},
    }
    [plan], _, _ = await _keyed_preview(monkeypatch, bundle_storage, LISTS, seats=seats)
    assert _keys(plan) == {"lead": _named(OPENAI)}


@pytest.mark.parametrize("picked", [False, True], ids=["untouched", "key picked"])
@pytest.mark.parametrize(
    "written, shown, runs_at",
    [
        ('model="opus"\nreasoning="high"', "high", "high"),
        ('model="opus"\nreasoning="xhigh"', "xhigh", "xhigh"),
        ('model="opus"', None, None),
        (
            'model="opus-high"\nreasoning="xhigh"\n'
            'command="claude --model {model} {prompt}"',
            None,
            "high",
        ),
        ('model="opus"\nreasoning="ultra"', "ultra", None),
        (
            'model="opus"\nreasoning="ultra"\ncommand="x {model} {reasoning}"',
            "ultra",
            "ultra",
        ),
        ('model="opus-ultra"\ncommand="x {model}"', None, "ultra"),
    ],
    ids=[
        "listed",
        "not listed",
        "none named",
        "named where the command has no place, and in the model",
        "one the harness cannot take",
        "one the harness cannot take and the command passes",
        "one the harness cannot take, only in the name the command passes",
    ],
)
async def test_preview_says_what_effort_the_tasks_own_command_runs_at(
    monkeypatch, bundle_storage, written, shown, runs_at, picked
):
    """The launch's own reading of it, on the key it chooses or the one picked."""
    # Harbor's own class for this CLI; its factory loads every agent, which is slow.
    monkeypatch.setattr(launch_options, "_agent_class", lambda _harness: ClaudeCode)
    team = f'[[metadata.team.members]]\nname="lead"\ncli="claude-code"\n{written}\n'
    seats = {"lead": {"credential_id": str(HOME.credential_id)}} if picked else {}
    [plan], _, _ = await _keyed_preview(
        monkeypatch,
        bundle_storage,
        {HOME: {"opus": ("low", "high", "ultra")}},
        team=team.encode(),
        seats=seats,
    )
    assert _keys(plan) == {"lead": _named(HOME, runs_at)}
    assert [member.reasoning for member in plan.members] == [shown]


async def test_preview_reads_two_seats_that_differ_only_in_having_a_command(
    monkeypatch, bundle_storage
):
    """The command passes the level that Harbor's class drops for the seat without."""
    monkeypatch.setattr(launch_options, "_agent_class", lambda _harness: ClaudeCode)
    seat = 'cli="claude-code"\nmodel="opus"\nreasoning="ultra"\n'
    team = (
        f'[[metadata.team.members]]\nname="lead"\n{seat}'
        f'[[metadata.team.members]]\nname="worker"\n{seat}command="x {{reasoning}}"\n'
    )
    [plan], _, _ = await _keyed_preview(
        monkeypatch, bundle_storage, {HOME: ("opus",)}, team=team.encode()
    )
    assert _keys(plan) == {"lead": _named(HOME), "worker": _named(HOME, "ultra")}


@pytest.mark.parametrize("other", ['command="x {prompt}"', ""], ids=["one", "none"])
@pytest.mark.parametrize("passing", ["lead", "worker"])
async def test_preview_reads_two_seats_that_differ_only_in_what_their_command_takes(
    monkeypatch, bundle_storage, passing, other
):
    """Only the command that passes the model's name runs at the level in it."""
    monkeypatch.setattr(launch_options, "_agent_class", lambda _harness: ClaudeCode)
    commands = {"lead": other, "worker": other, passing: 'command="x {model}"'}
    team = "".join(
        f'[[metadata.team.members]]\nname="{name}"\ncli="claude-code"\n'
        f'model="opus-ultra"\n{command}\n'
        for name, command in commands.items()
    )
    [plan], _, _ = await _keyed_preview(
        monkeypatch, bundle_storage, {HOME: {"opus": ("ultra",)}}, team=team.encode()
    )
    runs_at = {name: "ultra" if name == passing else None for name in commands}
    assert _keys(plan) == {name: _named(HOME, runs_at[name]) for name in commands}


async def test_preview_gives_the_launchs_reason_for_a_pick_no_saved_key_can_run(
    monkeypatch, bundle_storage
):
    """A harness pick with no key and none to choose; a gateway pick needs none."""
    seats = {"lead": CODEX_PICK, "worker": {**CODEX_PICK, "gateway": "litellm"}}
    [plan], _, _ = await _keyed_preview(
        monkeypatch, bundle_storage, {HOME: ("opus",)}, seats=seats
    )
    assert _keys(plan).get("lead") == _refused(NO_KEY)
    assert "worker" not in _keys(plan)


async def test_preview_refuses_a_pick_its_chosen_key_cannot_run(
    monkeypatch, bundle_storage
):
    """A key is chosen for the pick, yet its list lacks the picked model."""
    [plan], _, _ = await _keyed_preview(
        monkeypatch, bundle_storage, {OPENAI: ("luna",)}, seats={"lead": CODEX_PICK}
    )
    assert _keys(plan)["lead"] == _refused(UNLISTED)


async def test_preview_reads_a_picks_list_at_the_release_the_launch_freezes(
    monkeypatch, bundle_storage
):
    """An untouched seat takes its list's own release, so only the pick is frozen."""
    releases: list[str | None] = []
    await _keyed_preview(
        monkeypatch,
        bundle_storage,
        {OPENAI: ("sol",)},
        seats={"lead": CODEX_PICK},
        releases=releases,
    )
    # `lead` picked codex; `reviewer` is the task's own codex seat.
    assert releases == [NEWEST_RELEASE, None]


@pytest.mark.parametrize(
    "team, key, models",
    [
        (MIXED_TEAM, HOME, ("opus", "sonnet")),
        (ANY_KEY_TEAM, API_KEY, ("sol", "luna")),
    ],
    ids=["a harness with its own provider", "a harness that takes any key"],
)
async def test_preview_reads_a_keys_list_once_however_many_seats_differ(
    monkeypatch, bundle_storage, team, key, models
):
    """Each distinct seat is still checked; the list they share is read once."""
    plans, reads, _ = await _keyed_preview(
        monkeypatch, bundle_storage, {key: models}, team=team, tasks=2
    )
    for plan in plans:
        assert _keys(plan) == {"lead": _named(key), "worker": _named(key)}
    assert reads == [key.credential_id]


async def test_preview_answers_with_a_judge_key_that_is_not_the_callers(
    monkeypatch, bundle_storage
):
    """The launch refuses such a judge before any seat, so no seat key is named."""
    # `pi` chooses from the lists without reading the judge key: the case to hide.
    [plan], reads, _ = await _keyed_preview(
        monkeypatch,
        bundle_storage,
        {**LISTS, API_KEY: ("sol",)},
        judge=UUID(int=99),
        seats={"lead": {**CODEX_PICK, "harness": "pi"}},
    )
    assert (_keys(plan), reads, plan.trials) == ({}, [], "1")


async def test_preview_keeps_its_page_when_the_judge_check_cannot_be_read(
    monkeypatch, bundle_storage
):
    """A read that fails before any seat costs the names, never the page."""
    failed = AsyncMock(side_effect=RuntimeError("no database"))
    monkeypatch.setattr(jobs_service, "select_credentials_for_job", failed)
    [plan], reads, session = await _keyed_preview(monkeypatch, bundle_storage, LISTS)
    assert (_keys(plan), reads, plan.trials) == ({}, [], "1")
    session.rollback.assert_awaited()


async def test_preview_keeps_its_page_when_one_seats_key_cannot_be_read(
    monkeypatch, bundle_storage
):
    """A seat after the unreadable one is still named, and the lineups stand."""
    lists = {HOME: RuntimeError("stored list is unreadable"), OPENAI: ("sol",)}
    [plan], _, session = await _keyed_preview(monkeypatch, bundle_storage, lists)
    assert _keys(plan) == {"reviewer": _named(OPENAI)}
    assert (plan.lineups, plan.trials, len(plan.members)) == ("1", "1", 4)
    # A session rollback would expire the saved keys that later seats read.
    session.rollback.assert_not_awaited()
    assert session.begin_nested.call_count == 2


def test_a_preview_request_loads_no_harness_registry():
    """Nothing the preview calls routes a seat, so a request reads no registry row."""
    [route] = [r for r in team_plans.router.routes if r.path == "/tasks/team-plans"]
    resolved = [dependency.call for dependency in route.dependant.dependencies]
    assert get_current_user in resolved
    assert get_harness_registry not in resolved


async def test_a_launch_names_unusable_team_fields_and_never_their_values(monkeypatch):
    """The refusal gives each field's place, sorted, and nothing the member wrote."""
    declaration = b"""[[metadata.team.members]]
name = "lead"
cli = "claude"
start = "PRIVATE-START"
mystery = "PRIVATE-VALUE"
"""
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": declaration}),
    )
    run = SimpleNamespace(team_lineup=object())

    with pytest.raises(team_submission.RunGroupRefused) as refused:
        await team_submission._read_lineups(Mock(), "acme/team", DIGEST, run, {})

    assert str(refused.value) == (
        "task acme/team: a hosted team cannot use members.0.mystery, members.0.start"
    )


async def test_named_override_preview_exports_and_prices_the_effective_model(
    monkeypatch, bundle_storage
):
    """The chosen key, effort, price label and exported plan follow the same model."""
    proxy = saved(uuid4(), "openai", CredentialKind.API_PROXY)
    choices = {"blue": {"override": {"model": "openai/new"}}, "green": GREEN_SWAP}
    [plan], _, _ = await _keyed_preview(
        monkeypatch,
        bundle_storage,
        {proxy: {"new": ("high",)}},
        seats=choices,
        team=PI_PAIR,
    )
    assert _keys(plan) == {"blue": _named(proxy, "low")}
    assert (plan.members[0].model, plan.members[0].reasoning) == ("openai/new", "low")
    assert "stay private" not in plan.model_dump_json()
    assert "fixture-flag" not in plan.model_dump_json()
    assert tomllib.loads(plan.experiment)["seats"] == choices
    task = uuid4()
    body = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {task: {"seats": choices}}}
    )
    await team_plans.price_plans(
        {task: plan}, body, ALICE, AsyncMock(), _services(litellm_proxy=None), Mock()
    )
    assert plan.pricing.seats[0].model == "openai/new"
    assert plan.pricing.seats[0].input_usd_per_million is None


async def test_named_override_preview_reports_a_literal_command_by_seat(
    monkeypatch, bundle_storage
):
    """An unbound choice leaves the draft visible and reports the incompatible seat."""
    proxy = saved(uuid4(), "openai", CredentialKind.API_PROXY)
    team = PI_PAIR.replace(b"{model}", b"old", 1)
    [plan], _, _ = await _keyed_preview(
        monkeypatch,
        bundle_storage,
        {proxy: {"new": (), "old": ()}},
        team=team,
        seats={"blue": {"override": {"model": "openai/new"}}},
    )
    assert _keys(plan)["blue"] == _refused("the command has no model input")
    assert _keys(plan)["green"] == _named(proxy, "low")


async def test_named_override_preview_keeps_explicit_headless_effort(
    monkeypatch, bundle_storage
):
    """Codex takes the selected level even when its command text has no placeholder."""
    login = saved(uuid4(), "openai")
    team = PI_PAIR.replace(b'"pi"', b'"codex"').replace(b" --effort {reasoning}", b"")
    [plan], _, _ = await _keyed_preview(
        monkeypatch,
        bundle_storage,
        {login: {"old": ("low", "high")}},
        team=team,
        seats={"blue": {"override": {"reasoning": "high"}}},
    )
    assert _keys(plan)["blue"] == _named(login, "high")
    assert [seat.reasoning for seat in plan.members] == ["high", None, None]
