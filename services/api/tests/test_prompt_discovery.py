"""Prompt discovery budgets, transaction phases, and source consistency."""

from __future__ import annotations

import asyncio

import pytest
from prompt_workspace_helpers import (
    ORCHESTRATOR,
    REFERENCE,
    SKILLS,
    TEMPLATE,
)

from ge_api.services.task_tree import ManifestReadBudget
from ge_core.bundle import bundle_entries
from ge_core.layer_manifest import LayerEntry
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
    from ge_cli_core.repo_manifest import Prompts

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


def _tree_entry(
    path: str, kind: str = "blob", mode: str = "100644", sha: str = "a" * 40
):
    """A tree entry at *path*."""
    from ge_core.github_app import TreeEntry

    return TreeEntry(path, mode, kind, sha, 1)


def test_plugin_manifests_are_every_folder_at_or_above_each_root() -> None:
    """A skill's plugin may sit at the root above it, so each ancestor folder's
    `plugin.toml` is read once, parents first."""
    from ge_api.services.prompt_discovery import plugin_manifest_paths

    assert plugin_manifest_paths(["src/plugin/skills"]) == [
        "plugin.toml",
        "src/plugin.toml",
        "src/plugin/plugin.toml",
        "src/plugin/skills/plugin.toml",
    ]
    assert plugin_manifest_paths(["src/plugin/skills", "src/plugin/skills"]) == [
        "plugin.toml",
        "src/plugin.toml",
        "src/plugin/plugin.toml",
        "src/plugin/skills/plugin.toml",
    ]


def test_a_manifest_the_read_did_not_fetch_refuses_the_picks() -> None:
    """A `plugin.toml` present at or above a root but not in the fetched map means
    the read was for other picks, so it is refused; a covered or absent path is not."""
    from ge_api.services.prompt_discovery import (
        WorkspaceRefused,
        refuse_unread_manifests,
    )

    tree = [
        _tree_entry("src/plugin.toml"),
        _tree_entry("src/plugin/skills", kind="tree", mode="040000"),
    ]

    with pytest.raises(WorkspaceRefused, match="picks changed"):
        refuse_unread_manifests(tree, ["src/plugin/skills"], {})
    refuse_unread_manifests(tree, ["src/plugin/skills"], {"src/plugin.toml": "text"})
    refuse_unread_manifests(
        [_tree_entry("src/plugin/skills", kind="tree", mode="040000")],
        ["src/plugin/skills"],
        {},
    )


async def test_a_kept_tree_is_stored_once_only_for_a_found_report() -> None:
    """The import's tree is kept only for a found report at its own commit and path
    with a parsed manifest; every other read writes nothing."""
    from dataclasses import asdict
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from repo_sources_api_support import VALID_MANIFEST
    from sqlalchemy.dialects import postgresql

    from ge_api.services.prompt_discovery import (
        RepoRead,
        RepoReadInput,
        keep_import_tree,
    )
    from ge_api.services.repo_sources import ManifestReport
    from ge_cli_core.repo_manifest import parse_manifest

    manifest = parse_manifest(VALID_MANIFEST)
    tree = [_tree_entry("skills/a/SKILL.md")]
    prepared = RepoReadInput(
        uuid4(),
        "user",
        SimpleNamespace(
            source_id=uuid4(),
            owner_id="owner",
            installation_id=1,
            github_repo_id=2,
            full_name="owner/repo",
            default_branch="main",
            github_user_id=3,
            manifest_path="se.toml",
        ),
        uuid4(),
        "a" * 40,
        "se.toml",
    )
    found = ManifestReport(
        "found",
        commit="a" * 40,
        manifest=manifest,
        path="se.toml",
        tree=tree,
    )

    def read(*reports, prepared=prepared):
        """A repository read over *reports* for *prepared*."""
        return RepoRead(prepared, "token", "owner/repo", "main", reports)

    session = AsyncMock()
    await keep_import_tree(session, read(found), None)
    assert session.execute.await_count == 0
    await keep_import_tree(
        session, RepoRead(prepared, "token", "owner/repo", "main", ()), "se.toml"
    )
    assert session.execute.await_count == 0
    await keep_import_tree(
        session, read(ManifestReport("missing", path="se.toml")), "se.toml"
    )
    assert session.execute.await_count == 0
    await keep_import_tree(
        session,
        read(ManifestReport("found", commit="b" * 40, path="se.toml")),
        "se.toml",
    )
    assert session.execute.await_count == 0

    await keep_import_tree(session, read(found), "se.toml")
    assert session.execute.await_count == 1
    stored = (
        session.execute.await_args.args[0].compile(dialect=postgresql.dialect()).params
    )
    assert stored["import_id"] == prepared.import_id
    assert stored["tree"] == [asdict(entry) for entry in tree]
    assert stored["manifest"]["schema"] == 1
    assert stored["manifest"]["generate"]["output"] == "build/tasks"

    with_tree = RepoReadInput(
        prepared.benchmark_id,
        prepared.principal_id,
        prepared.source,
        prepared.import_id,
        prepared.commit,
        prepared.manifest_path,
        tree=tuple(tree),
        manifest=manifest,
    )
    await keep_import_tree(session, read(found, prepared=with_tree), "se.toml")
    assert session.execute.await_count == 1


def _source():
    """A connected repository source row."""
    from uuid import uuid4

    from ge_api.db.tables import RepoSource

    return RepoSource(
        source_id=uuid4(),
        owner_id="owner",
        installation_id=1,
        github_repo_id=2,
        full_name="owner/repo",
        default_branch="main",
        github_user_id=3,
        manifest_path="se.toml",
    )


def test_a_read_from_a_changed_source_or_import_is_refused() -> None:
    """Remote data is accepted only against the exact benchmark, import, commit and
    source values it was fetched with; any one of them moving refuses it."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services.prompt_discovery import (
        RepoRead,
        RepoReadInput,
        WorkspaceBase,
        WorkspaceRefused,
        revalidate_repo_read,
    )

    source = _source()
    benchmark_id, import_id = uuid4(), uuid4()
    base = WorkspaceBase(
        SimpleNamespace(benchmark_id=benchmark_id),
        SimpleNamespace(),
        source,
        SimpleNamespace(
            import_id=import_id, commit_sha="a" * 40, manifest_path="se.toml"
        ),
    )
    prepared = RepoReadInput(
        benchmark_id, "owner", source, import_id, "a" * 40, "se.toml"
    )
    read = RepoRead(prepared, "token", "owner/repo", "main", ())

    revalidate_repo_read(base, read)
    for changed in (
        RepoReadInput(uuid4(), "owner", source, import_id, "a" * 40, "se.toml"),
        RepoReadInput(benchmark_id, "owner", source, uuid4(), "a" * 40, "se.toml"),
        RepoReadInput(benchmark_id, "owner", source, import_id, "b" * 40, "se.toml"),
        RepoReadInput(benchmark_id, "owner", source, import_id, "a" * 40, "other.toml"),
    ):
        with pytest.raises(WorkspaceRefused, match="changed"):
            revalidate_repo_read(base, RepoRead(changed, "t", "o/r", "main", ()))

    moved = _source()
    moved.source_id = source.source_id
    moved.full_name = "owner/renamed"
    with pytest.raises(WorkspaceRefused, match="changed"):
        revalidate_repo_read(
            WorkspaceBase(
                SimpleNamespace(benchmark_id=benchmark_id),
                SimpleNamespace(),
                moved,
                SimpleNamespace(
                    import_id=import_id, commit_sha="a" * 40, manifest_path="se.toml"
                ),
            ),
            read,
        )


async def test_the_prompt_source_identity_promotes_picked_skill_files() -> None:
    """No rows means no identity; no picks means the identity names no roots; picks
    are normalized as `prompts_from_picks` reads them."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.prompt_discovery import read_prompt_source_identity

    async def identity(row):
        """The identity one joined row projects."""
        session = AsyncMock()
        session.execute.return_value = SimpleNamespace(one_or_none=lambda: row)
        return await read_prompt_source_identity(session, uuid4())

    assert await identity(None) is None

    source_id, import_id = uuid4(), uuid4()
    none = await identity((source_id, import_id, None, None))
    assert (none.source_id, none.import_id) == (source_id, import_id)
    assert (none.picked_skills, none.picked_files) == (None, None)

    picked = await identity(
        (source_id, import_id, ["skills"], ["skills/a/SKILL.md", "briefs/*.md"])
    )
    assert picked.picked_skills == ("skills", "skills/a")
    assert picked.picked_files == ("briefs/*.md",)


async def test_a_found_report_without_its_manifest_keeps_no_tree() -> None:
    """A kept tree is stored with the manifest parsed beside it, so a found report
    carrying a tree but no manifest writes nothing rather than a null manifest."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.prompt_discovery import (
        RepoRead,
        RepoReadInput,
        keep_import_tree,
    )
    from ge_api.services.repo_sources import ManifestReport

    prepared = RepoReadInput(uuid4(), "user", _source(), uuid4(), "a" * 40, "se.toml")
    report = ManifestReport(
        "found",
        commit="a" * 40,
        path="se.toml",
        tree=[_tree_entry("skills/a/SKILL.md")],
    )
    session = AsyncMock()

    await keep_import_tree(
        session, RepoRead(prepared, "token", "owner/repo", "main", (report,)), "se.toml"
    )

    assert session.execute.await_count == 0
