"""Prompt discovery budgets, transaction phases, and source consistency."""

from __future__ import annotations

import asyncio
import json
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
@pytest.mark.parametrize("overflow", [False, True])
async def test_instruction_output_budget_counts_json_bytes_without_truncation(
    client, session, users, repo, monkeypatch, escaped, overflow
) -> None:
    """Count escaped UTF-8 arrays separately and refuse whole over-budget lists."""
    from ge_api import prompt_listing_limits as limits

    if escaped:
        repo.folders = {
            path.replace("alpha", 'álpha"quoted'): folder
            for path, folder in repo.folders.items()
        }
        repo.install()
    benchmark, _ = await _linked(client, repo)
    original = await _listing(client, benchmark)
    assert original.status_code == 200, original.text
    tasks = original.json()["tasks"]
    size = sum(
        len(
            json.dumps(
                task["instruction_paths"], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        for task in tasks
    )
    monkeypatch.setattr(
        limits, "MAX_INSTRUCTION_PATH_JSON_BYTES", size - int(overflow), raising=False
    )
    response = await _listing(client, benchmark)
    if overflow:
        assert response.status_code == 409, response.text
        assert "output" in response.json()["detail"]
        assert "tasks" not in response.json()
        monkeypatch.setattr(limits, "MAX_INSTRUCTION_PATH_JSON_BYTES", size)
        response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    assert response.json()["tasks"] == tasks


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
    assert len(reads) == len(set(reads)) == 16 + len(configs)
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
    from ge_api import prompt_listing_limits as limits

    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", 256 * 1024 * 1024)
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


async def test_configuration_batches_fit_remaining_budget_and_reuse_digests(
    bundle_storage, monkeypatch
) -> None:
    """Config batches reserve their probes, shrink to fit, and refund unused bytes."""
    entries = []
    for content in [b"aaaa", b"bbbb", b"cccc"]:
        stored = await bundle_storage.put_bytes(content)
        entries.append(LayerEntry("task.toml", stored.digest, len(content), mode=0o644))
    budget = ManifestReadBudget(remaining=13)
    original = bundle_storage.get_prefix
    active = peak = 0
    reads = []
    first_batch = asyncio.Event()

    async def observe(key, max_bytes):
        """Hold two file transfers while their combined allowance is reserved."""
        nonlocal active, peak
        assert budget.remaining is not None and budget.remaining >= 0
        active += 1
        peak = max(peak, active)
        reads.append((key, max_bytes))
        if active == 2:
            assert budget.remaining == 3
            first_batch.set()
        try:
            await asyncio.wait_for(first_batch.wait(), timeout=2)
            return await original(key, max_bytes)
        finally:
            active -= 1

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    await budget.read_files(bundle_storage, [*entries, entries[0]], max_bytes=4)
    assert peak == 2
    assert budget.remaining == 1
    assert reads == [(entry.digest, 5) for entry in entries]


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


async def test_listing_member_budget_refuses_before_manifest_io(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """A complete listing refuses excess members, including duplicate manifests."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    tasks = list(await session.scalars(sa.select(Task)))
    tasks[1].archive_digest = tasks[0].archive_digest
    await session.commit()
    configs = await _task_configs(bundle_storage, [tasks[0].archive_digest])
    original = bundle_storage.get_prefix
    reads = []

    async def record_read(key, max_bytes):
        """Retain every requested manifest read."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    monkeypatch.setattr(limits, "MAX_TASK_MANIFESTS", 1)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 409, response.text
    assert "capacity" in response.json()["detail"]
    assert reads == []
    monkeypatch.setattr(limits, "MAX_TASK_MANIFESTS", 2)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert len(response.json()["tasks"]) == 2
    assert len(reads) == 1 + len(configs)


@pytest.mark.parametrize("extra_probe_byte", [0, 1])
async def test_listing_manifest_bytes_are_bounded_before_decoding(
    client, session, users, repo, bundle_storage, monkeypatch, extra_probe_byte
) -> None:
    """The aggregate cap bounds transferred bytes and refuses before excess decode."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services import task_tree

    benchmark_id, _ = await _linked(client, repo)
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    original = bundle_storage.get_prefix
    total = sum([len(await original(key, 16 * 1024 * 1024 + 1)) for key in digests])
    configs = await _task_configs(bundle_storage, digests)
    budget = total + (sum(configs.values()) + 1 if extra_probe_byte else 0)
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", budget)
    decoded, transferred = [], []
    decode = task_tree._decode_entries

    async def record_read(key, max_bytes):
        """Retain transfer sizes and enforce each reader's aggregate allowance."""
        raw = await original(key, max_bytes)
        transferred.append(len(raw))
        assert sum(transferred) <= budget
        return raw

    def record_decode(raw, digest, subject):
        """Record only payloads admitted to the authoritative decoder."""
        decoded.append(digest)
        return decode(raw, digest, subject)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    monkeypatch.setattr(task_tree, "_decode_entries", record_decode)
    response = await _listing(client, benchmark_id)
    if extra_probe_byte:
        assert response.status_code == 200, response.text
        assert len(response.json()["tasks"]) == len(decoded) == 2
    else:
        assert response.status_code == 409, response.text
        assert "capacity" in response.json()["detail"]
        assert len(decoded) == 1
    assert sum(transferred) <= budget
    assert limits._listings_in_flight == {}


async def test_generic_manifest_reader_ignores_prompt_listing_policy(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Task browsing keeps visibility checks without inheriting prompt listing caps."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services.task_tree import read_visible_task_manifests
    from ge_core.ports.identity import Principal, Role

    await _linked(client, repo)
    task_ids = list(await session.scalars(sa.select(Task.task_id)))
    monkeypatch.setattr(limits, "MAX_TASK_MANIFESTS", 1)
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", 1)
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


@pytest.mark.parametrize("fits", [False, True])
async def test_listing_manifest_budget_spans_multiple_batches(
    client, session, users, repo, tmp_path, bundle_storage, monkeypatch, fits
) -> None:
    """Later batches spend the remaining bytes and refuse excess before decoding."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services import task_tree

    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=10)
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    assert len(set(digests)) == 10
    original = bundle_storage.get_prefix
    sizes = {
        key: len(await original(key, task_tree.MAX_MANIFEST_BYTES + 1))
        for key in digests
    }
    cap = max(sizes.values())
    total = sum(sizes.values())
    configs = await _task_configs(bundle_storage, digests)
    budget = total + sum(configs.values()) + 1 if fits else total - cap
    assert budget >= 8 * (cap + 1)
    monkeypatch.setattr(task_tree, "MAX_MANIFEST_BYTES", cap)
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", budget)
    reads, decoded, batches = [], [], []
    decode = task_tree._decode_entries
    read_batch = task_tree._read_manifest_batch

    async def record_read(key, max_bytes):
        """Record actual transfers and their reserved limits across all batches."""
        raw = await original(key, max_bytes)
        reads.append((key, len(raw), max_bytes))
        return raw

    async def record_batch(storage, batch, max_bytes):
        """Retain batch boundaries while running the real bounded reader."""
        batches.append(tuple(batch))
        return await read_batch(storage, batch, max_bytes)

    def record_decode(raw, digest, subject):
        """Record only manifests admitted to the authoritative decoder."""
        decoded.append(digest)
        return decode(raw, digest, subject)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    monkeypatch.setattr(task_tree, "_read_manifest_batch", record_batch)
    monkeypatch.setattr(task_tree, "_decode_entries", record_decode)
    response = await _listing(client, benchmark_id)
    assert len(batches[0]) == 8
    assert len(batches) >= 2
    assert sum(size for _, size, _ in reads) <= budget
    assert all(size <= reserved for _, size, reserved in reads)
    if fits:
        assert response.status_code == 200, response.text
        assert len(response.json()["tasks"]) == len(decoded) == 10
        assert len(reads) == 10 + len(configs)
    else:
        assert response.status_code == 409, response.text
        assert "capacity" in response.json()["detail"]
        assert set(batches[0]) <= set(decoded)
        refused = {key for key, size, reserved in reads if size == reserved}
        assert refused
        assert refused.isdisjoint(decoded)
    assert limits._listings_in_flight == {}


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


async def test_listing_draft_revision_cannot_bypass_aggregate_manifest_budget(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Draft revisions consume the remaining aggregate allowance before decoding."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    saved = await _put(
        client, benchmark_id, "evals/tasks/alpha/instruction.md", b"Edited prompt.\n"
    )
    assert saved.status_code == 200, saved.text
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    draft = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
    revision = await session.get_one(DraftRevision, draft.current_revision_id)
    original = bundle_storage.get_prefix
    total = sum(
        [
            len(await original(key, 16 * 1024 * 1024 + 1))
            for key in digests + [revision.manifest_digest]
        ]
    )
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", total - 1)
    transferred = []

    async def observe(key, max_bytes):
        """Retain actual transfer sizes for base and draft manifests together."""
        raw = await original(key, max_bytes)
        transferred.append(len(raw))
        return raw

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 409, response.text
    assert "capacity" in response.json()["detail"]
    assert sum(transferred) <= limits.MAX_MANIFEST_READ_BYTES


@pytest.mark.parametrize("legacy_files", [[ORCHESTRATOR, ORCHESTRATOR], None])
async def test_listing_source_identity_matches_normalized_legacy_picks(
    client, session, users, repo, api_app, legacy_files
) -> None:
    """Legacy skill-file picks and absent file arrays share the applied identity."""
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
    listing, identity = await workspace.discover_prompts(
        session,
        api_app.state.services.storage,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        UUID(benchmark_id),
        api_app.state.github_app,
    )
    assert identity == await workspace.read_prompt_source_identity(
        session, UUID(benchmark_id)
    )
    assert identity.picked_skills == tuple(listing.roots.skills)
    assert identity.picked_files == tuple(listing.roots.files)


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
        await workspace.open_repo(session, base, api_app.state.github_app)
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
            await workspace.discover_prompts(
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
