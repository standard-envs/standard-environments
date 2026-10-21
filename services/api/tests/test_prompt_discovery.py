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
)
from prompt_workspace_helpers import (
    repo as repo,
)
from test_repo_sources_api import OWNER, STRANGER

from ge_api.db.tables import (
    DraftRevision,
    PromptWorkspace,
    RepoBenchmark,
    RepoImportTask,
    Task,
    TaskDraft,
)
from ge_api.services.prompt_workspaces import WorkspaceRefused
from ge_api.services.task_tree import ManifestReadBudget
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


@pytest.mark.parametrize("escaped", [False, True])
async def test_instruction_paths_preserve_complete_escaped_selection(
    client, session, users, repo, escaped
) -> None:
    """Complete instruction selections retain escaped Unicode repository paths."""
    if escaped:
        repo.folders = {
            path.replace("alpha", 'álpha"quoted'): folder
            for path, folder in repo.folders.items()
        }
        repo.install()
    benchmark, _ = await _linked(client, repo)
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    expected = list(
        await session.scalars(
            sa.select(RepoImportTask.path).order_by(RepoImportTask.path)
        )
    )
    assert set(expected) == set(repo.folders)
    assert [task["folder"] for task in response.json()["tasks"]] == expected
    assert [task["instruction_paths"] for task in response.json()["tasks"]] == [
        [f"{folder}/instruction.md"] for folder in expected
    ]


async def test_listing_batches_authorization_and_bounds_manifest_reads(
    client, session, engine, users, repo, tmp_path, bundle_storage, monkeypatch
) -> None:
    """A large listing authorizes once and reads eight immutable manifests at a time."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=17)
    tasks = list(await session.scalars(sa.select(Task).order_by(Task.name)))
    tasks[-1].archive_digest = tasks[-2].archive_digest
    await session.commit()
    digests = {task.archive_digest for task in tasks}
    configs = await _task_configs(bundle_storage, digests)
    original = bundle_storage.get_prefix
    active = peak = queries = 0
    reads = []
    first_batch = asyncio.Event()

    async def read_manifest(key, max_bytes):
        """Hold the first reads until the bounded batch starts together."""
        nonlocal active, peak
        assert key in digests | configs.keys()
        reads.append(key)
        active += 1
        peak = max(peak, active)
        if active == 8:
            first_batch.set()
        try:
            await asyncio.wait_for(first_batch.wait(), timeout=2)
            return await original(key, max_bytes)
        finally:
            active -= 1

    def count_queries(connection, cursor, statement, parameters, context, many):
        """Count direct task lookups and reject SQL during concurrent object reads."""
        nonlocal queries
        assert active == 0
        query = context.compiled.statement if context.compiled else None
        if isinstance(query, sa.sql.Select) and any(
            getattr(item, "name", None) == "tasks" for item in query.get_final_froms()
        ):
            queries += 1

    monkeypatch.setattr(bundle_storage, "get_prefix", read_manifest)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", count_queries)
    try:
        response = await _listing(client, benchmark_id)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", count_queries)
    assert response.status_code == 200, response.text
    assert queries == 1
    assert set(reads) == digests | configs.keys()
    assert len(reads) == 17 + 17
    assert peak == 8
    assert active == 0
    listed = response.json()["tasks"]
    assert [task["folder"] for task in listed] == sorted(repo.folders)
    assert len(listed) == 17
    assert all(
        task["instruction_paths"] == [f"{task['folder']}/instruction.md"]
        for task in listed
    )


@pytest.mark.parametrize("kind", ["configuration", "draft"])
async def test_listing_batches_configuration_and_draft_reads(
    client, session, engine, users, repo, tmp_path, bundle_storage, monkeypatch, kind
) -> None:
    """Config and draft reads use eight-read batches without concurrent SQL."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=17)
    if kind == "draft":
        for folder in sorted(repo.folders)[:9]:
            saved = await _put(
                client, benchmark_id, f"{folder}/instruction.md", b"Edited prompt.\n"
            )
            assert saved.status_code == 200, saved.text
        targets = set(
            await session.scalars(
                sa.select(DraftRevision.manifest_digest).join(
                    TaskDraft,
                    TaskDraft.current_revision_id == DraftRevision.revision_id,
                )
            )
        )
    else:
        digests = list(await session.scalars(sa.select(Task.archive_digest)))
        targets = set(await _task_configs(bundle_storage, digests))
    assert len(targets) > 8
    original = bundle_storage.get_prefix
    active = peak = 0
    reads = []
    first_batch = asyncio.Event()

    async def observe(key, max_bytes):
        """Require the first eight independent objects to start before any completes."""
        nonlocal active, peak
        if key not in targets:
            return await original(key, max_bytes)
        reads.append(key)
        active += 1
        peak = max(peak, active)
        if active == 8:
            first_batch.set()
        try:
            await asyncio.wait_for(first_batch.wait(), timeout=2)
            return await original(key, max_bytes)
        finally:
            active -= 1

    def reject_concurrent_sql(connection, cursor, statement, parameters, context, many):
        """The shared session must finish its queries before concurrent object reads."""
        assert active == 0

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", reject_concurrent_sql)
    try:
        response = await _listing(client, benchmark_id)
    finally:
        sa.event.remove(
            engine.sync_engine, "before_cursor_execute", reject_concurrent_sql
        )
    assert response.status_code == 200, response.text
    assert peak == 8
    assert active == 0
    assert len(reads) == len(set(reads)) == len(targets)
    listed = response.json()["tasks"]
    assert [task["folder"] for task in listed] == sorted(repo.folders)
    assert sum(task["edited"] for task in listed) == (9 if kind == "draft" else 0)
    assert all(task["other_changes"] == [] for task in listed)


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


async def test_listing_authorizes_all_tasks_before_reading_manifests(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """An unreadable member refuses the listing before any manifest I/O starts."""
    benchmark_id, _ = await _linked(client, repo)
    task = await session.scalar(sa.select(Task).where(Task.name == "beta"))
    assert task is not None
    task.contributor_id = STRANGER
    task.visibility = TaskVisibility.PRIVATE
    await session.commit()
    original = bundle_storage.get_prefix
    reads = []

    async def record_read(key, max_bytes):
        """Record any manifest I/O attempted before authorization completes."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 404, response.text
    assert reads == []


async def test_listing_accepts_more_than_former_member_limit(
    client, session, users, repo, tmp_path
) -> None:
    """A repository with 1,001 real imported members returns every instruction."""
    benchmark, _ = await _many_tasks(client, repo, tmp_path, count=1001)
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    tasks = response.json()["tasks"]
    assert len(tasks) == 1001
    assert [task["folder"] for task in tasks] == sorted(repo.folders)
    assert all(
        task["instruction_paths"] == [f"{task['folder']}/instruction.md"]
        for task in tasks
    )


async def test_generic_manifest_reader_ignores_prompt_listing_policy(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Task browsing keeps visibility checks without inheriting prompt listing caps."""
    from ge_api.services.task_tree import read_visible_task_manifests
    from ge_core.ports.identity import Principal, Role

    await _linked(client, repo)
    task_ids = list(await session.scalars(sa.select(Task.task_id)))
    manifests = await read_visible_task_manifests(
        session,
        bundle_storage,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        task_ids,
    )
    assert set(manifests) == set(task_ids)
    assert all(
        any(entry.path == "instruction.md" for entry in entries)
        for entries in manifests.values()
    )


@pytest.mark.parametrize("scope", ["user", "process"])
async def test_listing_admission_refuses_before_source_or_manifest_reads(
    client, users, repo, bundle_storage, api_app, monkeypatch, scope
) -> None:
    """User and process admission reject concurrent listing work before any reads."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    held = (
        {OWNER: limits.MAX_LISTINGS_PER_USER}
        if scope == "user"
        else {
            "other-a": limits.MAX_LISTINGS_PER_USER,
            "other-b": limits.MAX_LISTINGS_PER_USER,
        }
    )
    monkeypatch.setattr(limits, "_listings_in_flight", held)
    reads = []
    source_reads = []
    original = bundle_storage.get_prefix
    transport = api_app.state.github_app._client._transport
    handler = transport.handler

    def record_source_read(request):
        """Observe every real GitHub request while admission is exhausted."""
        source_reads.append(str(request.url))
        return handler(request)

    async def record_read(key, max_bytes):
        """Record unexpected storage reads after admission refusal."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    monkeypatch.setattr(transport, "handler", record_source_read)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "30"
    assert reads == []
    assert source_reads == []
    held.clear()
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert source_reads
    assert limits._listings_in_flight == {}


@pytest.mark.parametrize("scope", ["user", "process"])
async def test_picking_prompts_refuses_before_repo_reads_and_preserves_saved_picks(
    client, session, users, repo, monkeypatch, scope
) -> None:
    """Busy admission stops PUT picks before GitHub reads or changing saved roots."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    saved = {
        "skills": [f"{SKILLS}/review-orchestrator"],
        "files": [TEMPLATE],
    }
    assert (await _picks(client, benchmark_id, saved)).status_code == 200
    repo.blob_reads = 0
    repo.tree_reads = 0
    held = (
        {OWNER: limits.MAX_LISTINGS_PER_USER}
        if scope == "user"
        else {
            "other-a": limits.MAX_LISTINGS_PER_USER,
            "other-b": limits.MAX_LISTINGS_PER_USER,
        }
    )
    monkeypatch.setattr(limits, "_listings_in_flight", held)

    refused = await _picks(
        client,
        benchmark_id,
        {"skills": [f"{SKILLS}/review-security"], "files": []},
    )

    assert refused.status_code == 429, refused.text
    assert refused.headers["Retry-After"] == "30"
    assert repo.blob_reads == repo.tree_reads == 0
    stored = await session.execute(
        sa.select(PromptWorkspace.picked_skills, PromptWorkspace.picked_files).where(
            PromptWorkspace.benchmark_id == UUID(benchmark_id)
        )
    )
    assert stored.one() == (
        [f"{SKILLS}/review-orchestrator"],
        [TEMPLATE],
    )


async def test_cancelled_listing_drains_configuration_reads_before_releasing_admission(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Repeated cancellation holds admission until active config reads have finished."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    configs = await _task_configs(bundle_storage, digests)
    original = bundle_storage.get_prefix
    started, release = asyncio.Event(), asyncio.Event()
    active = 0

    async def observe(key, max_bytes):
        """Keep config transfers active while the listing caller is cancelled."""
        nonlocal active
        if key not in configs:
            return await original(key, max_bytes)
        active += 1
        started.set()
        try:
            await release.wait()
            return await original(key, max_bytes)
        finally:
            active -= 1

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    request = asyncio.create_task(_listing(client, benchmark_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        for _ in range(2):
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done()
            assert active > 0
            assert limits._listings_in_flight.get(OWNER) == 1
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    assert request.cancelled()
    assert active == 0
    assert limits._listings_in_flight == {}


async def test_cancelled_listing_holds_admission_until_manifest_decode_finishes(
    client, users, repo, monkeypatch
) -> None:
    """Cancellation drains running manifest threads before releasing listing slots."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services import task_tree

    benchmark_id, _ = await _linked(client, repo)
    started, release = threading.Event(), threading.Event()
    decode = task_tree._decode_entries

    def blocked_decode(raw, digest, subject):
        """Retain a real decoder thread until the cancellation assertion finishes."""
        started.set()
        assert release.wait(timeout=5)
        return decode(raw, digest, subject)

    monkeypatch.setattr(task_tree, "_decode_entries", blocked_decode)
    request = asyncio.create_task(_listing(client, benchmark_id))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
        assert limits._listings_in_flight.get(OWNER) == 1
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
        assert limits._listings_in_flight.get(OWNER) == 1
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    assert request.cancelled()
    assert limits._listings_in_flight == {}


async def test_listing_indexes_instruction_trees_in_worker_threads(
    client, session, users, repo, monkeypatch
) -> None:
    """Manifest indexing belongs to the same worker as Harbor declaration parsing."""
    from ge_api.services import prompt_task_listing

    benchmark, _ = await _linked(client, repo)
    loop_thread = threading.get_ident()
    original = prompt_task_listing.ManifestTree
    threads = []

    def observe(*args, **kwargs):
        """Observe the real index constructor without replacing its implementation."""
        threads.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(prompt_task_listing, "ManifestTree", observe)
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    assert threads and all(thread != loop_thread for thread in threads)


async def test_listing_keeps_loop_responsive_and_drains_instruction_parsing(
    client, users, repo, monkeypatch
) -> None:
    """Instruction parsing yields to cancellation and retains its listing slot."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services import prompt_task_listing

    benchmark_id, _ = await _linked(client, repo)
    started, release = threading.Event(), threading.Event()
    declared = prompt_task_listing.declared_instruction_paths

    def blocked_declaration(root):
        """Hold the real TOML parser until the event loop observes its active work."""
        started.set()
        assert release.wait(timeout=5)
        return declared(root)

    monkeypatch.setattr(
        prompt_task_listing, "declared_instruction_paths", blocked_declaration
    )
    request = asyncio.create_task(_listing(client, benchmark_id))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        assert not request.done()
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
        assert limits._listings_in_flight.get(OWNER) == 1
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
        assert limits._listings_in_flight.get(OWNER) == 1
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    assert request.cancelled()
    assert limits._listings_in_flight == {}


async def test_listing_releases_database_transaction_during_github_reads(
    client, session, users, repo, api_app, monkeypatch
) -> None:
    """Remote source discovery runs after the route releases its transaction."""
    benchmark_id, _ = await _linked(client, repo)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    reads = []

    def observe(request):
        """Record transaction state at every real GitHub transport request."""
        reads.append((request.url.path, session.in_transaction()))
        return original(request)

    monkeypatch.setattr(transport, "handler", observe)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert reads
    assert not any(held for _, held in reads), reads


async def test_listing_reuses_base_and_budgets_draft_revision_manifests(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Edited tasks fetch each base and draft revision once under the same budget."""
    benchmark_id, _ = await _linked(client, repo)
    saved = await _put(
        client, benchmark_id, "evals/tasks/alpha/instruction.md", b"Edited prompt.\n"
    )
    assert saved.status_code == 200, saved.text
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    draft = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
    revision = await session.get_one(DraftRevision, draft.current_revision_id)
    expected = (
        set(digests + [revision.manifest_digest])
        | (await _task_configs(bundle_storage, digests)).keys()
    )
    original = bundle_storage.get_prefix
    reads = []

    async def observe(key, max_bytes):
        """Count every manifest prefix and payload read through the real store."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert set(reads) == expected
    assert len(reads) == len(expected)
    edited = next(task for task in response.json()["tasks"] if task["edited"])
    assert edited["revision_id"] == str(revision.revision_id)
    assert edited["other_changes"] == []


@pytest.mark.parametrize("legacy_files", [[ORCHESTRATOR, ORCHESTRATOR], None])
async def test_listing_normalizes_legacy_picks(
    client, session, users, repo, api_app, legacy_files
) -> None:
    """Legacy skill-file picks and absent file arrays retain normalized roots."""
    from ge_api.services import prompt_workspaces as workspace
    from ge_core.ports.identity import Principal, Role

    benchmark_id, _ = await _linked(client, repo)
    link = await session.get_one(RepoBenchmark, UUID(benchmark_id))
    session.add(
        PromptWorkspace(
            benchmark_id=UUID(benchmark_id),
            import_id=link.import_id,
            picked_skills=[],
            picked_files=legacy_files,
        )
    )
    await session.commit()
    listing = await workspace.list_prompts(
        session,
        api_app.state.services.storage,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        UUID(benchmark_id),
        api_app.state.github_app,
    )
    assert listing.roots.skills == (
        [ORCHESTRATOR.rpartition("/")[0]] if legacy_files else []
    )
    assert listing.roots.files == []


async def test_open_repo_flushes_authorized_rename_without_committing_caller(
    client, session, users, repo, api_app
) -> None:
    """Authorized renames become visible without committing the caller writes."""
    from ge_api.db.tables import RepoSource
    from ge_api.services import prompt_workspaces as workspace
    from ge_core.ports.identity import Principal, Role

    benchmark_id, source_id = await _linked(client, repo)
    source = await session.get_one(RepoSource, UUID(source_id))
    source.full_name = "acme/previous-name"
    await session.commit()
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    base = await workspace.load_base(session, principal, UUID(benchmark_id))
    commits = []

    def record_commit(sync_session):
        """Record commits attempted while opening the caller's repository."""
        commits.append(True)

    sa.event.listen(session.sync_session, "after_commit", record_commit)
    try:
        await workspace.open_repo(session, base, api_app.state.github_app, principal)
        name = await session.scalar(
            sa.select(RepoSource.full_name).where(
                RepoSource.source_id == UUID(source_id)
            )
        )
    finally:
        sa.event.remove(session.sync_session, "after_commit", record_commit)
    assert name == "davidbzyk/Ollama"
    assert commits == []


async def test_listing_unsaved_defaults_include_step_only_task_instructions(
    client, session, users, repo, bundle_storage
) -> None:
    """A task without root instructions defaults to its real executable step prompt."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    folder = repo.folders["evals/tasks/alpha"]
    (folder / "instruction.md").unlink()
    config = folder / "task.toml"
    config.write_text(config.read_text() + '\n[[steps]]\nname = "review"\n')
    step = folder / "steps/review/instruction.md"
    step.parent.mkdir(parents=True)
    step.write_text("Review this step.\n")
    task = await session.scalar(sa.select(Task).where(Task.name == "alpha"))
    task.archive_digest = (await bundle_storage.put_dir_layered(folder)).digest
    await session.commit()
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert response.json()["view"]["open_paths"] == [
        "evals/tasks/alpha/steps/review/instruction.md",
        "evals/tasks/beta/instruction.md",
    ]


async def test_phased_listing_revalidates_source_and_preserves_caller_transaction(
    client, session, users, repo, api_app, bundle_storage
) -> None:
    """A changed source refuses prefetched data without committing caller writes."""
    from ge_api.db.tables import RepoSource
    from ge_api.services import prompt_workspaces as workspace
    from ge_core.ports.identity import Principal, Role

    benchmark_id, source_id = await _linked(client, repo)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    prepared = await workspace.prepare_repo_read(session, principal, UUID(benchmark_id))
    assert session.in_transaction()
    await session.commit()
    fetched = await workspace.fetch_repo_read(prepared, api_app.state.github_app)
    assert not session.in_transaction()
    await session.execute(
        sa.update(RepoSource)
        .where(RepoSource.source_id == UUID(source_id))
        .values(github_user_id=1)
    )
    commits = []

    def record_commit(sync_session):
        """Record any unintended commit during stale-source refusal."""
        commits.append(True)

    sa.event.listen(session.sync_session, "after_commit", record_commit)
    try:
        with pytest.raises(WorkspaceRefused, match="source or import changed"):
            await workspace.list_prepared_prompts(
                session,
                bundle_storage,
                principal,
                UUID(benchmark_id),
                api_app.state.github_app,
                prepared=fetched,
            )
    finally:
        sa.event.remove(session.sync_session, "after_commit", record_commit)
    assert commits == []
    assert session.in_transaction()


async def test_picks_release_database_transaction_during_github_reads(
    client, session, users, repo, api_app, monkeypatch
) -> None:
    """Picking prompts performs every GitHub request without a database transaction."""
    benchmark_id, _ = await _linked(client, repo)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    reads = []

    def observe(request):
        """Retain transaction state at the real GitHub transport boundary."""
        reads.append((request.url.path, session.in_transaction()))
        return original(request)

    monkeypatch.setattr(transport, "handler", observe)
    response = await _picks(client, benchmark_id, {"skills": [SKILLS], "files": []})
    assert response.status_code == 200, response.text
    assert reads
    assert not any(held for _, held in reads), reads


@pytest.mark.parametrize("changed", ["source", "import"])
async def test_picks_revalidate_source_after_github_reads(
    client, session, users, repo, api_app, monkeypatch, changed
) -> None:
    """Concurrent source and import changes refuse stale picks before persistence."""
    from test_repo_imports_api import COMMIT

    from ge_api.db.tables import RepoImport, RepoSource

    benchmark_id, source_id = await _linked(client, repo)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    modified = False

    async def observe(request):
        """Change authoritative inputs while the remote tree read is in flight."""
        nonlocal modified
        response = original(request)
        if request.url.path.endswith(f"/git/trees/{COMMIT}") and not modified:
            modified = True
            statement = (
                sa.update(RepoSource)
                .where(RepoSource.source_id == UUID(source_id))
                .values(github_user_id=1)
                if changed == "source"
                else sa.update(RepoImport)
                .where(RepoImport.source_id == UUID(source_id))
                .values(commit_sha="f" * 40)
            )
            await session.execute(
                statement.execution_options(synchronize_session=False)
            )
        return response

    monkeypatch.setattr(transport, "handler", observe)
    response = await _picks(client, benchmark_id, {"skills": [SKILLS], "files": []})
    assert modified
    assert response.status_code == 409, response.text
    assert "source or import changed" in response.json()["detail"]
    assert await session.scalar(sa.select(PromptWorkspace)) is None


async def test_listing_releases_full_inputs_between_batches(
    client, session, users, repo, tmp_path, bundle_storage, monkeypatch
):
    """Retained manifest objects and config bytes stay bounded as members grow."""
    import weakref

    from ge_api.services import task_tree

    class TrackedEntry(LayerEntry):
        """Make one real decoded entry per manifest observable until released."""

    benchmark, _ = await _many_tasks(client, repo, tmp_path, count=24)
    for folder in sorted(repo.folders)[:9]:
        saved = await _put(client, benchmark, f"{folder}/instruction.md", b"Changed.\n")
        assert saved.status_code == 200, saved.text
    live = weakref.WeakValueDictionary()
    peak = config_peak = 0
    decode = task_tree._decode_entries
    read_file = task_tree.ManifestReadBudget.read_file

    def tracked(raw, digest, subject):
        """Track actual returned entries rather than only cache dictionary sizes."""
        nonlocal peak
        entries = decode(raw, digest, subject)
        first = entries[0]
        observed = TrackedEntry(
            first.path, first.digest, first.size, first.directory, first.mode
        )
        live[id(observed)] = observed
        peak = max(peak, len(live))
        return (observed, *entries[1:])

    async def configured(cache, *args, **kwargs):
        """Observe retained verified configuration bytes in the actual cache."""
        nonlocal config_peak
        result = await read_file(cache, *args, **kwargs)
        config_peak = max(config_peak, len(cache.files))
        return result

    monkeypatch.setattr(task_tree, "_decode_entries", tracked)
    monkeypatch.setattr(task_tree.ManifestReadBudget, "read_file", configured)
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["tasks"]) == 24
    assert sum(task["edited"] for task in body["tasks"]) == 9
    assert all(task["other_changes"] == [] for task in body["tasks"])
    print(f"LISTING_RETAINED_INPUTS members=24 manifests={peak} configs={config_peak}")
    assert peak <= 16
    assert config_peak <= 8
    assert not live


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
