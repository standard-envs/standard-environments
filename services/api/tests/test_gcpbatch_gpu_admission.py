"""gcpbatch admission records the GPUs a task declares, so placement can honour them.

The bundle is worldauditbench-threejs's own task.toml (`gpus = 1`, T4 then L4).
"""

from __future__ import annotations

import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.db.tables import JobSandboxGpu, JobSubmission
from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import (
    SandboxPreflightPending,
    resolve_run_group_sandboxes,
    resolve_sandbox,
)
from ge_core.config import Settings

TASK_TOML = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/worldauditbench_threejs/task.toml"
)
WORLD_GPUS = {"agent": {"count": 1, "types": ["T4", "L4"]}}


def _bundle(tmp_path: Path, task_toml: str | None = None) -> Path:
    """A stored bundle's admission files: the task.toml alone."""
    root = tmp_path / "bundle"
    root.mkdir()
    if task_toml is None:
        shutil.copy(TASK_TOML, root / "task.toml")
    else:
        (root / "task.toml").write_text(task_toml)
    return root


def _serve(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Serve `root` as every stored bundle, with every image mapped."""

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


def _settings() -> Settings:
    """A configured estate, so only GPU reasons can refuse."""
    settings = Settings()
    settings.gcpbatch.machine_type = "n2-standard-4"
    return settings


async def test_single_task_admission_records_the_declared_gpus(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _serve(monkeypatch, _bundle(tmp_path))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="wab")
    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=_settings(),
        storage=object(),
        task=task,
        session=AsyncMock(),
    )
    assert environment == "gcpbatch"
    assert kwargs["gpus"] == WORLD_GPUS


async def test_gpus_no_registered_shape_holds_are_refused_at_submit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    toml = TASK_TOML.read_text().replace('["T4", "L4"]', '["H100"]')
    _serve(monkeypatch, _bundle(tmp_path, toml))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="wab")
    with pytest.raises(JobSubmissionRefused, match="H100"):
        await resolve_sandbox(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=AsyncMock(),
        )


async def test_a_gpu_declaration_harbor_cannot_read_is_refused_not_run_on_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CodeRabbit PR 641: an invalid `gpus` must not read as "no GPUs"."""
    toml = TASK_TOML.read_text().replace("gpus = 1\n", 'gpus = "one"\n')
    _serve(monkeypatch, _bundle(tmp_path, toml))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="wab")
    with pytest.raises(JobSubmissionRefused, match="GPUs unreadable"):
        await resolve_sandbox(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=AsyncMock(),
        )


async def test_run_group_children_carry_their_tasks_gpus(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unminted group subjects retain their phase-specific GPU declarations."""
    _serve(monkeypatch, _bundle(tmp_path))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    task = SimpleNamespace(task_id=None, org="wab", archive_digest="sha256:a")
    [resolved] = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=_settings(),
        tasks=[task],
        session=AsyncMock(),
        storage=object(),  # type: ignore[arg-type]
    )
    assert isinstance(resolved, SandboxPreflightPending)
    assert resolved.environment_kwargs["gpus"] == WORLD_GPUS


def test_the_job_row_hands_the_gpus_back_to_the_runner() -> None:
    job = JobSubmission(
        environment="gcpbatch",
        sandbox_project_id="p",
        sandbox_region="r",
        sandbox_gpus=JobSandboxGpu.rows(WORLD_GPUS),
    )
    assert job.environment_kwargs["gpus"] == WORLD_GPUS
    cpu = JobSubmission(environment="gcpbatch", sandbox_project_id="p")
    assert "gpus" not in cpu.environment_kwargs
