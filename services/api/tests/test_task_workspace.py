"""Public contract for reading an immutable task as an authoring workspace."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import tomllib
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    DraftRevision,
    JobSubmission,
    TaskDraft,
    TaskShare,
    UserCredential,
)
from ge_api.deps import get_object_storage
from ge_api.routers import authoring as authoring_router
from ge_api.schemas import TaskRead, ValidityGateRead
from ge_api.services import task_workspace as task_workspace_service
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role


























def test_a_symlinked_step_folder_is_refused_not_followed(tmp_path: Path) -> None:
    """A step folder that is a link would lead the criteria scan out of the task tree,
    so it is refused like a link under tests/."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.task_workspace import _criteria_sources

    outside = tmp_path / "outside" / "tests" / "recall"
    outside.mkdir(parents=True)
    (outside / "judge.toml").write_text('[judge]\n[[criterion]]\nname = "x"\n')
    root = tmp_path / "task"
    (root / "steps").mkdir(parents=True)
    (root / "steps" / "escape").symlink_to(
        tmp_path / "outside", target_is_directory=True
    )

    with pytest.raises(AuthoringValidationError, match="symbolic link"):
        _criteria_sources(root)


class _TaskSession:
    """Workspace source reads and derived writes without a database."""

    def __init__(self, task) -> None:
        """A session that returns *task*."""
        self.task = task

    async def scalar(self, statement):
        """The task, for any statement."""
        del statement
        return self.task

    async def get(self, model, key):
        """No row, for any lookup."""
        del model, key
        return None

    async def execute(self, statement):
        """Accept the derived display upsert while testing storage admission alone."""
        del statement


class _GatedStorage:
    """The real store, with every task-manifest read held until *release*."""

    def __init__(self, inner, manifests: set[str], *, threshold: int = 1) -> None:
        """Wrap *inner*, gating reads of *manifests* past *threshold*."""
        self._inner = inner
        self._manifests = manifests
        self._threshold = threshold
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.manifest_reads = 0
        self.active = 0
        self.peak = 0

    def __getattr__(self, name: str):
        """Everything else from the real store."""
        return getattr(self._inner, name)

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Hold manifest reads until released, counting overlap."""
        if digest not in self._manifests or max_bytes == 1:
            return await self._inner.get_prefix(digest, max_bytes)
        self.manifest_reads += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active >= self._threshold:
            self.started.set()
        try:
            await self.release.wait()
            return await self._inner.get_prefix(digest, max_bytes)
        finally:
            self.active -= 1




















def test_a_rootless_multi_step_bundle_projects_its_first_declared_step(
    tmp_path: Path,
) -> None:
    from ge_api.services.bundles import harbor_content_digest

    root = write_bundle(tmp_path / "multi-step")
    (root / "instruction.md").unlink()
    toml = root / "task.toml"
    toml.write_text(toml.read_text() + '\n[[steps]]\nname = "a"\n')
    (root / "steps" / "a").mkdir(parents=True)
    (root / "steps" / "a" / "instruction.md").write_text("Step a.\n")

    instruction, _, _ = task_workspace_service._project_workspace(
        root, harbor_content_digest(root)
    )

    assert instruction == "Step a.\n"




