"""Create/resume contract for a new task's private authoring draft."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import DraftRevision
from ge_api.services.bundles import harbor_content_digest
from ge_api.testing import as_user


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in response.headers["vary"].lower()


def test_shared_scaffold_is_a_schema_valid_canary_bundle(tmp_path: Path) -> None:
    from ge_api.services.bundles import parse_bundle
    from ge_core.harbor.scaffold import build_task_scaffold, write_task_scaffold

    root = tmp_path / "scaffold"
    write_task_scaffold(build_task_scaffold(org="acme", name="canary"), root)

    metadata = parse_bundle(root)

    assert metadata.qualified_name == "acme/canary"
    assert metadata.schema_valid is True
    assert metadata.canary_present is True


@pytest.mark.docker
@pytest.mark.harbor
async def test_authored_bundle_runs_under_stock_harbor(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """The API-authored CAS revision is a native Harbor task, not a lookalike."""
    from ge_api.services.bundles import parse_bundle
    from ge_core.harbor.pin import pinned_harbor_version

    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts",
        headers=headers,
        json={"org": "ticket108", "name": "stock-harbor-acceptance"},
    )
    assert created.status_code == 200, created.text
    draft = created.json()

    weighted = await client.patch(
        f"/drafts/{draft['draft_id']}/criteria/file_exists%3Aoutput.txt",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "weight": 2.0,
        },
    )
    assert weighted.status_code == 200, weighted.text
    criterion = weighted.json()["criteria"][0]
    assert criterion["id"] == "file_exists:output.txt"
    assert criterion["weight"] == 2.0

    revision = await session.get(
        DraftRevision, UUID(weighted.json()["revision_id"]), populate_existing=True
    )
    assert revision is not None
    task_dir = tmp_path / "materialized" / str(revision.revision_id)
    await bundle_storage.materialise_dir(revision.manifest_digest, task_dir)
    assert (task_dir / "environment").is_dir()
    assert harbor_content_digest(task_dir) == revision.harbor_digest
    metadata = parse_bundle(task_dir)
    assert metadata.schema_valid is True
    assert metadata.canary_present is True

    harbor = Path(sys.executable).parent / "harbor"
    assert harbor.is_file(), f"stock Harbor executable missing: {harbor}"
    version = subprocess.run(
        [str(harbor), "--version"], capture_output=True, text=True, check=False
    )
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip().endswith(pinned_harbor_version())

    jobs_dir = tmp_path / "stock-harbor-jobs"
    clean_env = {"PATH": os.environ.get("PATH", os.defpath)}
    for agent, expected_reward in (("nop", 0.0), ("oracle", 1.0)):
        job_name = f"ticket108-authored-{agent}-{uuid4().hex}"
        config = {
            "job_name": job_name,
            "jobs_dir": str(jobs_dir),
            "n_attempts": 1,
            "agents": [{"name": agent}],
            "tasks": [{"path": str(task_dir)}],
        }
        config_path = tmp_path / f"{job_name}.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")

        completed = subprocess.run(
            [str(harbor), "run", "--config", str(config_path), "--yes"],
            cwd=tmp_path,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr

        job_dir = jobs_dir / job_name
        [trial_result_path] = job_dir.glob("*/result.json")
        trial_result = json.loads(trial_result_path.read_text(encoding="utf-8"))
        job_result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
        details = json.loads(
            (trial_result_path.parent / "verifier/reward-details.json").read_text(
                encoding="utf-8"
            )
        )
        errors = json.loads(
            (trial_result_path.parent / "verifier/reward-errors.json").read_text(
                encoding="utf-8"
            )
        )

        assert trial_result["task_id"] == {"path": str(task_dir)}
        assert trial_result["agent_info"]["name"] == agent
        assert trial_result["agent_info"]["model_info"] is None
        assert trial_result["config"]["environment"]["type"] == "docker"
        assert trial_result["verifier_environment_mode"] == "separate"
        assert trial_result["verifier_result"]["rewards"] == {"reward": expected_reward}
        assert trial_result["exception_info"] is None
        assert job_result["stats"]["n_errored_trials"] == 0
        assert job_result["stats"]["evals"][f"{agent}__adhoc"]["exception_stats"] == {}
        assert errors == {}
        assert details["reward"]["score"] == expected_reward
        [detail] = details["reward"]["criteria"]
        assert detail["name"] == "file_exists:output.txt"
        assert detail["value"] == expected_reward
        assert detail["weight"] == 2.0


def test_post_drafts_openapi_is_explicit_and_stable() -> None:
    from ge_api.main import create_app

    operation = create_app().openapi()["paths"]["/drafts"]["post"]

    assert operation["operationId"] == "createNewAuthoringDraft"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert set(operation["responses"]) >= {"200", "401", "403", "409", "422", "503"}
    assert operation["responses"]["403"]["content"]["application/json"]["schema"]
