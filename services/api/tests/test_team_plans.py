"""Team setup reads only approved fields from the caller's versioned task manifests."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api.routers import team_plans
from ge_api.services.task_tree import TaskTreeNotFound
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest


async def stored(storage, declaration):
    """Store a manifest whose task declares the given workflow."""
    task = await storage.put_bytes(b'[task]\nname="a/b"\n' + declaration)
    entry = LayerEntry(path="task.toml", digest=task.digest, size=task.size_bytes)
    return (await storage.put_bytes(encode_layer_manifest((entry,)))).digest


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
    principal = object()
    result = await team_plans.plan_tasks(plan, principal, session, bundle_storage)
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


async def test_invisible_task_stops_before_storage(monkeypatch):
    """Never open storage before the caller's complete selection is authorized."""
    read = AsyncMock(side_effect=TaskTreeNotFound("absent"))
    monkeypatch.setattr(team_plans, "read_visible_task_digests", read)
    plan = team_plans.TeamPlanRequest.model_validate({"tasks": {str(uuid4()): {}}})
    storage = AsyncMock()
    with pytest.raises(HTTPException) as error:
        await team_plans.plan_tasks(plan, object(), AsyncMock(), storage)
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
        await team_plans.plan_tasks(plan, object(), AsyncMock(), bundle_storage)
    assert error.value.status_code == 422


def test_cli_linked_group_counts_distinct_profiles():
    """Preserve the linked experiment contract outside the one-lineup HTTP schema."""
    from ge_cli_core.team import LineupChoices

    choices = LineupChoices.model_validate(
        {"axes": [{"seats": ["lead", "worker"], "choices": ["lead", "worker", "lead"]}]}
    )
    result = team_plans.plan_version(TEAM, choices, 3, 2)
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
    assert result.trials == "6"
    replay = json.loads(
        "".join(preview(TEAM, result.experiment.encode(), summary=False))
    )
    assert replay["trials"] == 6 and replay["concurrency"] == 2
    lead = replay["targets"][1]["members"][0]
    assert (lead["cli"], lead["model"], lead["reasoning"]) == ("a", "variant", "high")


def test_authored_download_includes_the_trial_settings():
    """Even the default one-round plan should produce a recognizable file."""
    import tomllib

    result = team_plans.plan_version(TEAM, team_plans.SeatChoices(), 1, 1)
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

    def checked(*args):
        """Check the thread at the point CPU work begins."""
        assert threading.get_ident() != loop_thread
        return original(*args)

    monkeypatch.setattr(team_plans, "plan_version", checked)
    plan = team_plans.TeamPlanRequest.model_validate({"tasks": {str(task): {}}})
    result = await team_plans.plan_tasks(plan, object(), AsyncMock(), bundle_storage)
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

    tasks = {uuid4(): {} for _ in range(500)}
    assert len(team_plans.TeamPlanRequest(tasks=tasks).tasks) == 500
    tasks[uuid4()] = {}
    with pytest.raises(ValidationError, match="500"):
        team_plans.TeamPlanRequest(tasks=tasks)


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
    result = await team_plans.plan_tasks(body, object(), AsyncMock(), bundle_storage)
    assert list(result.tasks) == ids[:1]
    assert result.next_offset == 1 and result.trials == "2"


async def test_preview_pages_by_total_task_bytes(monkeypatch, bundle_storage):
    """Even small seat counts can carry large model strings."""
    ids = [uuid4() for _ in range(2)]
    digest = await stored(bundle_storage, TEAM)
    monkeypatch.setattr(team_plans, "MAX_FILE_BYTES", len(TEAM) + 40)
    monkeypatch.setattr(
        team_plans,
        "read_visible_task_digests",
        AsyncMock(return_value=dict.fromkeys(ids, digest)),
    )
    body = team_plans.TeamPlanRequest.model_validate(
        {"tasks": {str(k): {} for k in ids}}
    )
    result = await team_plans.plan_tasks(body, object(), AsyncMock(), bundle_storage)
    assert list(result.tasks) == ids[:1]
    assert result.next_offset == 1 and result.trials == "1"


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
    tasks = {str(uuid4()): {"seats": seats} for _ in range(2)}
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
    response = await team_plans.plan_tasks(
        request, object(), AsyncMock(), bundle_storage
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
