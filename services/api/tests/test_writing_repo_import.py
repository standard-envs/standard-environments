"""Offline protocol regression for importing the writing-evals Settings source.
GitHub HTTP is a stand-in, not live authorization or browser-flow proof.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from test_repo_imports_api import COMMIT, REPO, _import, _imports, _source
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import (
    RepoImport,
    RepoImportTask,
    Task,
    TaskOwnerTrust,
    ValidityGateResult,
)
from ge_api.testing import as_user

MANIFEST_PATH = "packages/plugins/writing-evals/ge.toml"
TASKS_ROOT = "packages/plugins/writing-evals/tasks"
PLUGIN = Path(__file__).parents[3] / "packages/plugins/writing-evals"
TASKS_DIR = PLUGIN / "tasks"
EXPECTED_TASKS = {
    f"{genre}/{framework}"
    for genre in ("writing-article", "writing-landing")
    for framework in (
        "editorial-skills",
        "editorial-workflow",
        "marketingskills",
        "the-elements-of-style",
        "wordcraft",
        "writing-skills",
    )
}


async def test_writing_settings_imports_all_human_preference_tasks(
    client, session, users, repo
) -> None:
    """Discover the nested manifest and import its twelve immutable task versions."""
    folders = {}
    for task_toml in sorted(TASKS_DIR.rglob("task.toml")):
        task_dir = task_toml.parent
        folders[f"{TASKS_ROOT}/{task_dir.relative_to(TASKS_DIR).as_posix()}"] = task_dir
    expected_paths = {f"{TASKS_ROOT}/{name}" for name in EXPECTED_TASKS}
    assert set(folders) == expected_paths
    assert all(not (folder / "gate.json").exists() for folder in folders.values())

    repo.folders = folders
    repo.install(
        {
            f"GET {REPO}/contents/{MANIFEST_PATH}": (
                200,
                (PLUGIN / "ge.toml").read_bytes(),
            )
        }
    )
    source_id = await _source(client)

    discovered = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )
    assert discovered.status_code == 200, discovered.text
    manifest = discovered.json()
    assert (manifest["status"], manifest["path"]) == ("found", MANIFEST_PATH)
    assert manifest["manifest"]["generate"]["output"] == TASKS_ROOT

    started = await _import(client, source_id, manifest_path=MANIFEST_PATH)
    assert started.status_code == 202, started.text
    assert started.json()["commit_sha"] == COMMIT
    [done] = await _imports(client, source_id)
    assert (done["state"], done["manifest_path"], done["commit_sha"]) == (
        "done",
        MANIFEST_PATH,
        COMMIT,
    )
    assert len(done["tasks"]) == 12
    assert all(
        (row["state"], row["trusted"], row["reason"]) == ("done", False, None)
        for row in done["tasks"]
    )

    paths = {row["path"]: UUID(row["task_id"]) for row in done["tasks"]}
    assert set(paths) == expected_paths
    task_rows = {
        row.task_id: row
        for row in await session.scalars(
            sa.select(Task).where(Task.task_id.in_(paths.values()))
        )
    }
    assert len(task_rows) == 12
    assert {row.qualified_name for row in task_rows.values()} == EXPECTED_TASKS
    assert {row.evaluation_mode for row in task_rows.values()} == {"human_preference"}

    for task in task_rows.values():
        projected = await client.get(f"/tasks/{task.task_id}", headers=as_user(OWNER))
        assert projected.status_code == 200, projected.text
        assert projected.json()["evaluation_mode"] == "human_preference"

    imported = await session.get(RepoImport, UUID(done["import_id"]))
    assert imported is not None and imported.commit_sha == COMMIT
    imported_paths = await session.scalars(
        sa.select(RepoImportTask.path).where(
            RepoImportTask.import_id == imported.import_id
        )
    )
    assert set(imported_paths) == expected_paths
    assert not list(
        await session.scalars(
            sa.select(TaskOwnerTrust).where(TaskOwnerTrust.task_id.in_(paths.values()))
        )
    )
    gates = list(
        await session.scalars(
            sa.select(ValidityGateResult).where(
                ValidityGateResult.task_id.in_(paths.values())
            )
        )
    )
    assert len(gates) == 12
    assert all(
        not gate.quality_check_passed
        and gate.nop_reward is None
        and gate.oracle_reward is None
        and gate.evidence_history_id is None
        for gate in gates
    )
