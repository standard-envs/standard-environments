"""Prompt discovery budgets, transaction phases, and source consistency."""

from __future__ import annotations

import asyncio
import threading
from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import (
    ORCHESTRATOR,
    REFERENCE,
    SKILLS,
    TEMPLATE,
    _linked,
    _listing,
    _many_tasks,
    _picks,
    _put,
    _row_values,
)
from prompt_workspace_helpers import (
    repo as repo,
)
from test_repo_imports_api import _import
from repo_sources_api_support import OWNER, STRANGER

from ge_api.db.tables import (
    CustomBenchmarkTask,
    DraftRevision,
    PromptWorkspace,
    RepoBenchmark,
    RepoImportTask,
    Task,
    TaskDraft,
    ValidityGateResult,
)
from ge_api.services.prompt_workspaces import WorkspaceRefused
from ge_api.services.score_projection import projection_differences
from ge_api.services.task_tree import ManifestReadBudget
from ge_api.testing import drain_score_queue
from ge_core.bundle import bundle_entries
from ge_core.layer_manifest import LayerEntry
from ge_core.models.task import TaskVisibility
from ge_core.ports.storage import ObjectStorage


async def _task_configs(storage: ObjectStorage, digests) -> dict[str, int]:
    """The unique task configuration objects a real listing must read."""
    configs = {}
    for digest in digests:
        for entry in await bundle_entries(storage, digest):
            if entry.path == "task.toml":
                assert entry.digest is not None and entry.size is not None
                configs[entry.digest] = entry.size
    return configs


def test_prompts_from_picks_runs_picked_skill_files_as_skill_folders() -> None:
    """Normalize picked skill files to executable skill folders."""
    from ge_api.services.prompt_discovery import prompts_from_picks
    from ge_core.repo_manifest import Prompts

    assert prompts_from_picks([SKILLS], [ORCHESTRATOR, TEMPLATE]) == Prompts(
        skills=[SKILLS, "src/plugin/skills/review-orchestrator"],
        files=[TEMPLATE],
    )








async def test_configuration_batches_reuse_digests_within_working_set(
    bundle_storage, monkeypatch
) -> None:
    """Configuration prefetch stays eight-wide and deduplicates repeated inputs."""
    entries = []
    for index in range(10):
        content = f"config-{index}".encode()
        stored = await bundle_storage.put_bytes(content)
        entries.append(LayerEntry("task.toml", stored.digest, len(content), mode=0o644))
    budget = ManifestReadBudget()
    original = bundle_storage.get_prefix
    active = peak = 0
    reads = []
    first_batch = asyncio.Event()

    async def observe(key, max_bytes):
        """Hold the first eight transfers until the whole bounded batch starts."""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        reads.append((key, max_bytes))
        if active == 8:
            first_batch.set()
        try:
            await asyncio.wait_for(first_batch.wait(), timeout=2)
            return await original(key, max_bytes)
        finally:
            active -= 1

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    with budget.working_set():
        await budget.read_files(bundle_storage, [*entries, entries[0]], max_bytes=8)
        assert len(budget.files) == 10
    assert not budget.files
    assert peak == 8
    assert reads == [(entry.digest, 9) for entry in entries]




































@pytest.mark.parametrize(
    ("saved", "open_paths", "skills", "expected"),
    [
        (True, [], [ORCHESTRATOR], []),
        (True, ["stale.md", TEMPLATE], [ORCHESTRATOR], ["stale.md", TEMPLATE]),
        (False, ["stale.md"], [ORCHESTRATOR, REFERENCE], [ORCHESTRATOR]),
        (False, [], [REFERENCE], ["tasks/alpha/instruction.md"]),
    ],
)
def test_effective_prompt_paths_preserves_saved_views_and_initial_defaults(
    saved, open_paths, skills, expected
) -> None:
    """Prompts and QA share defaults while respecting saved empty or stale paths."""
    from ge_api.prompt_workspace_schemas import PromptViewRead
    from ge_api.services.prompt_workspaces import effective_prompt_paths

    view = PromptViewRead(saved=saved, open_paths=open_paths)
    assert (
        effective_prompt_paths(
            view,
            skills,
            ["tasks/alpha/instruction.md"],
            skill_roots=[ORCHESTRATOR.rsplit("/", 1)[0]],
        )
        == expected
    )
