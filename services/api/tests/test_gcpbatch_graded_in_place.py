"""gcpbatch runs a task Harbor cannot regrade as one phase, graded in place.

The bundle is worldauditbench-threejs's task.toml with the `[[steps]]` tables of the
code-review team tasks (`packages/plugins/code-review/evals/team-tasks/ge-d02`) added.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.db.tables import JobSubmission
from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import sandbox_columns, stored_sandbox_kwargs
from ge_api.services.sandbox import (
    SandboxPreflightPending,
    resolve_run_group_sandboxes,
    resolve_sandbox,
)
from ge_core.config import Settings
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE

TASK_TOML = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/worldauditbench_threejs/task.toml"
)
STEPS = """
[[steps]]
name = "security"
[steps.agent]
timeout_sec = 3600.0

[[steps]]
name = "validator"
[steps.agent]
timeout_sec = 3600.0
"""
SELECTION = SandboxSelection(provider="gcpbatch", project_id="p", region="r")


def _serve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, task_toml: str) -> None:
    """Serve a bundle holding *task_toml* as every stored bundle, images all mapped."""
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "task.toml").write_text(task_toml)

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """The fixture bundle."""
        yield root

    async def mapped(_session, references):
        """Every image has a registry row."""
        return {
            ref: f"registry.example/{ref}@sha256:{'a' * 64}" for ref in references
        }, []

    async def live(mapping, _liveness):
        """Every mapped image is live."""
        return mapping, []

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    monkeypatch.setattr("ge_api.services.sandbox._demote_stale", live)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )


def _settings() -> Settings:
    """A configured estate."""
    settings = Settings()
    settings.gcpbatch.machine_type = "n2-standard-4"
    return settings


async def _single(task_toml: str, monkeypatch, tmp_path) -> dict[str, object]:
    """The kwargs one task's gcpbatch admission records."""
    _serve(monkeypatch, tmp_path, task_toml)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="wab")
    environment, kwargs = await resolve_sandbox(
        SELECTION,
        settings=_settings(),
        storage=object(),
        task=task,
        session=AsyncMock(),
    )
    assert environment == "gcpbatch"
    return kwargs


async def test_a_multi_step_task_is_admitted_to_grade_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Harbor cannot regrade `[[steps]]`, so the run grades in place, not refused."""
    kwargs = await _single(TASK_TOML.read_text() + STEPS, monkeypatch, tmp_path)
    assert kwargs[GRADED_IN_PLACE] is True


async def test_a_shared_verifier_task_is_admitted_to_grade_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A shared verifier grades inside the agent's container, so it grades in place."""
    # Harbor refuses a shared verifier beside its own `[verifier.environment]`.
    text = TASK_TOML.read_text()
    start = text.index("[verifier.environment]")
    toml = (text[:start] + text[text.index("[environment]", start) :]).replace(
        'environment_mode = "separate"', 'environment_mode = "shared"'
    )
    kwargs = await _single(toml, monkeypatch, tmp_path)
    assert kwargs[GRADED_IN_PLACE] is True


async def test_a_regradable_task_keeps_the_separate_grader_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A single-step task with a separate verifier still grades in its own job."""
    kwargs = await _single(TASK_TOML.read_text(), monkeypatch, tmp_path)
    assert GRADED_IN_PLACE not in kwargs


async def test_a_launch_marks_each_task_by_its_own_task_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A benchmark launch reads each task's indexed facts: a multi-step task grades in
    place, while a regradable sibling in the same launch keeps two phases."""
    _serve(monkeypatch, tmp_path, TASK_TOML.read_text())
    steps = SimpleNamespace(
        task_id=None,
        org="team",
        archive_digest="sha256:steps",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=True,
        runtime_image_references=[],
    )
    regradable = SimpleNamespace(
        task_id=None,
        org="wab",
        archive_digest="sha256:plain",
        runtime_verifier_environment_mode="separate",
        runtime_has_explicit_steps=False,
        runtime_image_references=[],
    )
    resolved = await resolve_run_group_sandboxes(
        SELECTION,
        settings=_settings(),
        tasks=[steps, regradable],
        session=AsyncMock(),
        storage=object(),  # type: ignore[arg-type]
    )
    kwargs = [
        item.environment_kwargs
        if isinstance(item, SandboxPreflightPending)
        else item[1]  # type: ignore[index]
        for item in resolved
    ]
    assert kwargs[0][GRADED_IN_PLACE] is True
    assert GRADED_IN_PLACE not in kwargs[1]


def test_the_job_row_hands_grading_in_place_back_to_the_runner() -> None:
    """The flag is a job column, so the worker's submit and every rerun carry it."""
    kwargs = {"project_id": "p", "region": "r", GRADED_IN_PLACE: True}
    job = JobSubmission(environment="gcpbatch", **sandbox_columns(kwargs))
    assert job.environment_kwargs[GRADED_IN_PLACE] is True
    assert stored_sandbox_kwargs("gcpbatch", kwargs)[GRADED_IN_PLACE] is True
    plain = JobSubmission(
        environment="gcpbatch", **sandbox_columns({"project_id": "p"})
    )
    assert GRADED_IN_PLACE not in plain.environment_kwargs


def test_a_run_group_replacement_keeps_grading_in_place() -> None:
    """A failed slot's frozen replacement copies the flag with the other columns."""
    from uuid import uuid4

    from ge_api.db.tables import RunGroupAttemptSlot
    from ge_api.services.run_group_retries import (
        HARBOR_RUN_KIND,
        _build_frozen_replacement,
    )

    source = JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        environment="gcpbatch",
        sandbox_graded_in_place=True,
        harbor_job_config={"agents": [{"name": "nop"}]},
    )
    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=0)

    replacement = _build_frozen_replacement(source, slot, 0, None)

    assert replacement.sandbox_graded_in_place is True
