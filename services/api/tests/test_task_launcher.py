"""A launch follows the launcher its task version names (ADR-0098)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.schemas import JobSubmitRequest, RunGroupSubmitRequest
from ge_api.services import task_launcher
from ge_api.services.run_groups import RunGroupRefused
from ge_cli_core.repo_manifest import launcher_line
from ge_cli_core.repo_manifest import task_launcher as launcher_of

TEAM = '[[metadata.team.members]]\nname = "lead"\n'
PICK = {"seats": {"lead": {"harness": "codex", "provider_model_id": "gpt-5"}}}


@pytest.mark.parametrize(
    ("metadata", "holds", "expected"),
    [
        ({"team": {"members": [{"name": "lead"}]}}, True, "package"),
        ({"team": {"members": [{"name": "lead"}]}}, False, "team"),
        ({}, True, "agent"),
        ({"team": {"members": [{}]}, "ge": {"launcher": "team"}}, True, "team"),
        ({"ge": {"launcher": "package"}}, True, "package"),
        ({"team": {"members": [{}]}, "ge": {"launcher": "other"}}, True, "package"),
    ],
)
def test_the_named_launcher_wins_over_what_the_files_say(
    metadata: dict[str, Any], holds: bool, expected: str
) -> None:
    """A version that names none, or an unknown one, runs as its files call for."""
    raw = {"metadata": metadata}
    assert launcher_of(raw, holds_start_sh=holds) == expected
    if holds:
        assert (launcher_line(raw)["fix"] is None) == (expected == "package")


def _stored(monkeypatch: pytest.MonkeyPatch, *tomls: tuple[str, bool]) -> None:
    """Answer each version's task.toml in turn, and whether it holds a start.sh."""
    reads = [
        {"task.toml": text.encode()}
        | ({task_launcher.START_SH_PATH: b"#!/bin/sh"} if own else {})
        for text, own in tomls
    ]
    monkeypatch.setattr(
        task_launcher, "read_bundle_files", AsyncMock(side_effect=reads)
    )


async def test_a_team_job_of_a_package_becomes_its_start_sh_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The picks go with it, on the one lane that runs a start.sh."""
    _stored(monkeypatch, (TEAM, True))
    asked = JobSubmitRequest.model_validate({"task_id": uuid4(), "team_lineup": PICK})
    job = await task_launcher.job_as_its_task_runs(AsyncMock(), asked, "sha256:a")
    assert job.start_sh is not None and job.start_sh.args == []
    assert job.agents == ["team-harness"] and job.team_lineup == asked.team_lineup
    assert job.sandbox is not None and job.sandbox.provider == "gcpbatch"


@pytest.mark.parametrize(
    ("toml", "own"),
    [(TEAM, False), (TEAM + '[metadata.ge]\nlauncher = "team"\n', True)],
)
async def test_a_team_we_start_is_launched_as_asked(
    monkeypatch: pytest.MonkeyPatch, toml: str, own: bool
) -> None:
    """A team with no start.sh, or one that names us, keeps its request."""
    _stored(monkeypatch, (toml, own))
    asked = JobSubmitRequest.model_validate({"task_id": uuid4(), "team_lineup": PICK})
    assert (
        await task_launcher.job_as_its_task_runs(AsyncMock(), asked, "sha256:a")
        is asked
    )


async def _group(
    monkeypatch: pytest.MonkeyPatch, run: dict[str, Any], *own: bool
) -> tuple[list[Any], RunGroupSubmitRequest]:
    """Launch one benchmark group over a team task per *own*."""
    _stored(monkeypatch, *((TEAM, runs) for runs in own))
    tasks = [
        SimpleNamespace(
            task_id=uuid4(),
            name=f"t{i}",
            archive_digest=f"sha256:{i}",
            tags=["team-harness"],
        )
        for i in range(len(own))
    ]
    chosen = SimpleNamespace(tasks=[SimpleNamespace(task=task) for task in tasks])
    monkeypatch.setattr(task_launcher, "select_tasks", AsyncMock(return_value=chosen))
    body = RunGroupSubmitRequest.model_validate(
        {
            "custom_benchmark_id": uuid4(),
            "selection": {"mode": "all"},
            "idempotency_key": "k",
            "run": {"n_attempts": 2, "sandbox": {"provider": "gcpbatch"}} | run,
        }
    )
    return tasks, await task_launcher.group_as_its_tasks_run(
        AsyncMock(), AsyncMock(), AsyncMock(), body
    )


async def test_a_benchmark_launch_runs_every_package_by_its_start_sh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each selected version gets its own invocation, and the rounds stay."""
    tasks, body = await _group(monkeypatch, {"team_lineup": PICK}, True, True)
    assert body.run.start_sh is not None
    assert body.run.start_sh.keys() == {task.task_id for task in tasks}
    assert body.run.n_attempts == 2 and body.run.team_lineup is not None


async def test_a_mixed_selection_names_the_tasks_to_launch_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One group cannot start some teams itself and leave others to their packages."""
    with pytest.raises(RunGroupRefused, match=r"start\.sh apart: t0$"):
        await _group(monkeypatch, {"team_lineup": PICK}, True, False)


async def test_an_ordinary_agent_launch_reads_no_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a launch that asks for the task's own team is looked up."""
    _, body = await _group(monkeypatch, {"agents": ["codex"]}, True)
    assert body.run.start_sh is None
    task_launcher.read_bundle_files.assert_not_called()


async def test_only_versions_tagged_as_packages_are_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole benchmark of ordinary tasks costs no storage read."""
    _stored(monkeypatch)
    ordinary = SimpleNamespace(archive_digest="sha256:a", name="t", tags=["python"])
    chosen = SimpleNamespace(tasks=[SimpleNamespace(task=ordinary)] * 3)
    monkeypatch.setattr(task_launcher, "select_tasks", AsyncMock(return_value=chosen))
    run = SimpleNamespace(team_lineup=None, agents=["team-harness"], start_sh=None)
    body: Any = SimpleNamespace(run=run)
    sent = await task_launcher.group_as_its_tasks_run(
        AsyncMock(), AsyncMock(), AsyncMock(), body
    )
    assert sent is body
    task_launcher.read_bundle_files.assert_not_called()
