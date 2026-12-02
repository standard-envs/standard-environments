"""Skill overlays at launch (2026-10-08): the job config injects the folders, the
run is its own configuration, and reads and replays carry the overlay."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    _benchmark,
    _children,
    _comparison,
    _request,
    _retry_policy,
    create_run_group_attempt_replacement,
)

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupAttemptSlot, SkillOverlay
from ge_api.services.bundles import ingest_bundle
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, evaluation_config
from ge_api.services.jobs import task_job_config
from ge_api.services.runs import skill_overlay_read
from ge_api.services.skill_overlays import overlay_record
from ge_api.services.skill_overlays import overlay_skills as overlay_skills_for
from ge_api.services.visibility import private_job
from ge_api.testing import as_user, write_bundle
from ge_core.bundle import bundle_path, skill_reference
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OVERLAY = "sha256:" + "d" * 64
OTHER = "sha256:" + "e" * 64
#: Where the gcpbatch runner materialises bundles on its VM (`work / "bundles"`).
VM_BUNDLES = Path("/var/lib/ge-batch/work/bundles")


def _codex_trial(skills: list[str] | None) -> dict:
    """A retained codex trial whose agent config carries *skills* as Harbor recorded
    them: the host paths the lane resolved, never the `cas:` references."""
    agent: dict = {"model_name": "openai/gpt-6-luna"}
    if skills is not None:
        agent["skills"] = skills
    return {
        "agent_info": {
            "name": "codex",
            "version": "0.156.0",
            "model_info": {"provider": "openai", "name": "gpt-6-luna"},
        },
        "config": {"agent": agent},
    }


def _paths(digest: str, *folders: str) -> list[str]:
    """The host paths of *folders* of overlay *digest*."""
    return [str(bundle_path(VM_BUNDLES, digest) / folder) for folder in folders]


def _identity(skills: list[str] | None) -> tuple[dict, str] | None:
    """The trial's configuration document and digest."""
    return evaluation_config(
        _codex_trial(skills), credential_source=CredentialSource.BYO_OAUTH
    )


def test_an_overlay_run_is_its_own_configuration() -> None:
    """The overlay's digest joins the identity, so an edited-prompt run never pools
    with the image's prompts, and the same overlay always lands together."""
    baseline = _identity(None)
    edited = _identity(_paths(OVERLAY, "review-security", "review-tests"))
    again = _identity(_paths(OVERLAY, "review-tests", "review-security"))
    other = _identity(_paths(OTHER, "review-security"))

    assert baseline is not None and edited is not None
    assert "skill_overlay" not in baseline[0]["agent_options"]
    assert edited[0]["agent_options"] == {"skill_overlay": OVERLAY}
    assert edited[1] != baseline[1]
    assert again is not None and again[1] == edited[1]
    assert other is not None and other[1] not in (baseline[1], edited[1])
    assert _identity([]) == baseline


def test_skills_from_anywhere_but_one_overlay_resolve_no_configuration() -> None:
    """A Harbor source string, a bare host folder, or two overlays mixed are not a
    launch the platform made, so the trial stays out of rounds."""
    assert _identity(["org/skills@v1"]) is None
    assert _identity(["/skills/review-security"]) is None
    assert _identity(_paths(OVERLAY, "a") + _paths(OTHER, "b")) is None


RECORD = {
    "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
    "manifest_digest": OVERLAY,
    "folders": ["review-orchestrator", "review-security"],
    "label": "tighter security prompt",
}


def test_the_job_config_injects_every_folder_into_every_agent() -> None:
    """Each agent entry names each folder by content, and the record of which overlay
    ran sits beside them, where Harbor ignores it and reads and retries find it."""
    subject = SimpleNamespace(archive_digest="sha256:" + "a" * 64)

    config = task_job_config(
        subject, agents=["codex", "claude-code"], skill_overlay=RECORD
    )
    plain = task_job_config(subject, agents=["codex"])

    skills = [
        skill_reference(OVERLAY, "review-orchestrator"),
        skill_reference(OVERLAY, "review-security"),
    ]
    assert config["agents"] == [
        {"name": "codex", "skills": skills},
        {"name": "claude-code", "skills": skills},
    ]
    assert config["skill_overlay"] == RECORD
    assert plain["agents"] == [{"name": "codex"}]
    assert "skill_overlay" not in plain


OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


async def _overlay(
    session, owner: str = OWNER, *, owner_only: bool = False
) -> SkillOverlay:
    """A stored overlay shaped as `store_skill_overlay` records one, or as a skill
    refinement records its private one when *owner_only*."""
    row = SkillOverlay(
        owner_only=owner_only,
        owner_id=owner,
        manifest_digest=OVERLAY,
        folders=["review-orchestrator", "review-security"],
        file_count=4,
        unpacked_bytes=83,
        label="tighter security prompt",
    )
    session.add(row)
    await session.commit()
    return row


async def _launch_request(session):
    """`_request` over a two-task benchmark, with *run* fields merged in."""
    dataset_id, tasks = await _benchmark(session, count=2)

    def request(key: str, run: dict | None = None) -> dict:
        """One group's body; *run* overrides the launch fields."""
        body = _request(dataset_id, tasks, key=key)
        body["run"] = {**body["run"], "n_attempts": 1, **(run or {})}  # type: ignore[dict-item]
        return body

    return request
















def test_a_run_read_names_the_overlay_and_ignores_a_malformed_record() -> None:
    """RunRead.skill_overlay mirrors the frozen record; a bad one reads as absent."""
    read = skill_overlay_read({"skill_overlay": RECORD})

    assert read is not None
    assert (read.label, read.folders) == (
        "tighter security prompt",
        ["review-orchestrator", "review-security"],
    )
    assert skill_overlay_read({}) is None
    assert skill_overlay_read({"skill_overlay": {"overlay_id": "x"}}) is None








