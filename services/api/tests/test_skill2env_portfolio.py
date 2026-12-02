"""Skill2Env exact-version containment, portfolio membership, and retained history."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from skill2env_support import (
    OWNER,
    accepted_parent,
    add_generation,
    candidate,
    generated_task,
    receipt,
    request,
    revalidation_job,
)
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import JobSubmission, Task, TaskShare
from ge_api.db.tables.skill2env import Skill2EnvGeneration, Skill2EnvTaskOrigin
from ge_api.services.generated_task_receipts import runtime_validated_tasks
from ge_api.services.owned_run_deletion import preview_owned_deletion
from ge_api.services.run_visibility import job_visible_to
from ge_core.git_cmd import GIT_NO_AUTO_MAINTENANCE
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def runtime_validated(session, task_id, digest):
    """One version's verdict from the batched receipt query that admission uses."""
    receipts = await runtime_validated_tasks(session, [(task_id, digest)])
    return receipts.get((task_id, digest), False)


















def _files(root: Path) -> dict[str, bytes]:
    """Every file under *root* by relative path, to compare two trees byte for byte."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _create_snapshot_repo(snapshot: Path) -> str:
    """Create a committed Git repository at *snapshot* and return its HEAD commit."""
    snapshot.mkdir()
    (snapshot / "source.py").write_text("original = True\n")
    for args in [
        ("init", "--template="),
        ("add", "."),
        (
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "commit",
            "-m",
            "Selected",
        ),
    ]:
        subprocess.run(
            ["git", *GIT_NO_AUTO_MAINTENANCE, "-C", str(snapshot), *args],
            check=True,
            capture_output=True,
        )
    return subprocess.check_output(
        ["git", "-C", str(snapshot), "rev-parse", "HEAD"], text=True
    ).strip()


def test_snapshot_repo_commit_does_not_start_detached_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixture commits disable auto-maintenance before `.git` is walked or hashed."""
    trace = tmp_path / "git-trace2.jsonl"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    _create_snapshot_repo(tmp_path / "original-project")

    events = [json.loads(line) for line in trace.read_text().splitlines() if line]
    assert any(event.get("event") == "cmd_name" for event in events)
    maintenance = [
        event.get("argv", [])
        for event in events
        if event.get("event") == "child_start"
        and "maintenance" in event.get("argv", [])
    ]
    assert maintenance == []




