"""Shared repository setup and requests for prompt workspace API tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from custom_benchmarks_api_support import BODY as BENCHMARK
from sqlalchemy.dialects.postgresql import insert as pg_insert
from test_repo_imports_api import COMMIT, REPO, FakeRepo, _import, _source, task_folder
from test_repo_imports_api import repo as repo
from repo_sources_api_support import OWNER, VALID_MANIFEST, recorded

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, IssueState
from ge_api.db.tables import (
    Analysis,
    CustomBenchmarkTask,
    ImprovementIssue,
    JobSubmission,
    RepoBenchmark,
    RepoBlobObject,
    RepoImport,
    RepoImportTask,
    ScoreRefreshQueue,
    Task,
    Trial,
    ValidityGateResult,
)
from ge_api.services.bundle_stream import store_listed_bundle
from ge_api.services.bundles import harbor_content_digest_from_entries
from ge_api.services.human_review_bindings import review_binding
from ge_api.testing import as_user
from ge_core.bundle import bundle_entries

SKILLS = "src/plugin/skills"

ORCHESTRATOR = f"{SKILLS}/review-orchestrator/SKILL.md"

REFERENCE = f"{SKILLS}/review-orchestrator/references/checklist.md"

SECURITY = f"{SKILLS}/review-security/SKILL.md"

TEMPLATE = "scripts/templates/instruction.md.tmpl"

PROMPTS_MANIFEST = (
    VALID_MANIFEST.replace(b'"build/tasks"', b'"evals"')
    + b'[prompts]\nskills = ["src/plugin/skills"]\n'
    + b'files = ["scripts/templates/*.tmpl"]\n'
)

#: Files committed by the plugin repository.
PLUGIN_FILES = {
    ORCHESTRATOR: b"---\nname: review-orchestrator\n---\n# Orchestrator\n",
    REFERENCE: b"# Checklist\n- read the diff\n",
    SECURITY: b"---\nname: review-security\n---\n# Security\n",
    TEMPLATE: b"Review {{ repo }} carefully.\n",
    "README.md": b"# plugin\n",
}


async def issue_on(session, benchmark_id: UUID, owner: str) -> ImprovementIssue:
    """An open agent-setup issue on *benchmark_id*, from a report *owner* launched."""
    now = datetime.now(UTC)
    analysis = Analysis(
        target_kind=AnalysisTarget.JOBS,
        producer="run-analysis@0.13.0",
        submitted_by=owner,
        status=AnalysisStatus.READY,
        manifest_digest="sha256:" + "a" * 64,
        file_count=1,
        unpacked_bytes=1,
        ended_at=now,
    )
    session.add(analysis)
    await session.flush()
    issue = ImprovementIssue(
        custom_benchmark_id=benchmark_id,
        origin_analysis_id=analysis.analysis_id,
        suggestion_id="run:1",
        suggestion={"where": "agent_setup", "change": "Ask first"},
        tasks=[],
        state=IssueState.OPEN,
        first_seen_at=now,
        last_seen_at=now,
    )
    session.add(issue)
    await session.flush()
    return issue


def committed(
    repo: FakeRepo, files: dict[str, bytes] | None = None, manifest: bytes | None = None
) -> dict:
    """Routes that add *files* to the repository's tree at `COMMIT` and serve *manifest*
    as its `se.toml`, for `repo.install(...)` once the folders are imported."""
    base = repo.routes()[f"GET {REPO}/git/trees/{COMMIT}"][1]["tree"]
    entries = list(base)
    routes: dict = {}
    for path, data in (PLUGIN_FILES if files is None else files).items():
        parts = path.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if not any(entry["path"] == ancestor for entry in entries):
                entries.append(
                    {
                        "path": ancestor,
                        "mode": "040000",
                        "type": "tree",
                        "sha": "t" + ancestor,
                    }
                )
        sha = FakeRepo._blob_sha(data)
        entries.append(
            {
                "path": path,
                "mode": "100644",
                "type": "blob",
                "sha": sha,
                "size": len(data),
            }
        )
        routes[f"GET {REPO}/git/blobs/{sha}"] = (200, data)
    routes[f"GET {REPO}/git/trees/{COMMIT}"] = (
        200,
        {"sha": COMMIT, "tree": entries, "truncated": False},
    )
    routes[f"GET {REPO}/commits/{COMMIT}"] = (200, recorded("commit_head"))
    if manifest is not None:
        routes[f"GET {REPO}/contents/se.toml"] = (200, manifest)
    return routes


async def _linked(client, repo, *, manifest: bytes | None = PROMPTS_MANIFEST):
    """Import the repository, keep a benchmark on it, and show the plugin's files in
    the tree: (benchmark id, source id)."""
    source_id = await _source(client)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    assert created.status_code == 201, created.text
    benchmark_id = created.json()["benchmark_id"]
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    assert linked.status_code == 200, linked.text
    assert (await _import(client, source_id)).status_code == 202
    repo.install(committed(repo, manifest=manifest))
    return benchmark_id, source_id


async def _listing(client, benchmark_id: str, user: str = OWNER):
    """GET the benchmark's prompt listing as *user*."""
    return await client.get(
        f"/custom-benchmarks/{benchmark_id}/prompts", headers=as_user(user)
    )


def _files(benchmark_id: str, path: str) -> str:
    """The URL of one prompt file of the benchmark's workspace."""
    return f"/custom-benchmarks/{benchmark_id}/prompts/files/{path}"


async def _put(client, benchmark_id: str, path: str, body: bytes, user: str = OWNER):
    """Save *body* as the workspace's content of *path*, as *user*."""
    return await client.put(
        _files(benchmark_id, path),
        content=body,
        headers={**as_user(user), "content-type": "text/plain"},
    )


MARKER = "Review the diff."


def _row_values(row, *omitted: str) -> dict:
    """Copy persisted fixture values except columns generated for each new member."""
    return {
        column.key: getattr(row, column.key)
        for column in sa.inspect(type(row)).columns
        if column.key not in omitted and column.computed is None
    }


async def _seed_imported_members(session, storage, repo, benchmark_id, folders):
    """Seed distinct CAS-backed copies of a real imported task."""
    if not folders:
        return
    link = await session.get_one(RepoBenchmark, UUID(benchmark_id))
    imported = await session.get_one(RepoImport, link.import_id)
    original = await session.scalar(
        sa.select(RepoImportTask)
        .where(RepoImportTask.import_id == imported.import_id)
        .order_by(RepoImportTask.path.desc())
    )
    template = await session.get_one(Task, original.task_id)
    gate = await session.get_one(ValidityGateResult, template.task_id)
    entries = await bundle_entries(storage, template.archive_digest)
    tasks, members, references, gates = [], [], [], []
    blobs = {}
    next_ordinal = await session.scalar(
        sa.select(
            sa.func.coalesce(sa.func.max(CustomBenchmarkTask.ordinal), -1) + 1
        ).where(CustomBenchmarkTask.benchmark_id == link.benchmark_id)
    )
    for ordinal, (path, folder) in enumerate(
        sorted(folders.items()), start=next_ordinal
    ):
        replacements = {}
        for name in ("task.toml", "instruction.md"):
            data = (folder / name).read_bytes()
            stored = await storage.put_bytes(data)
            replacements[name] = stored
            sha = FakeRepo._blob_sha(data)
            blobs[sha] = {
                "source_id": link.source_id,
                "blob_sha": sha,
                "digest": stored.digest,
                "size_bytes": len(data),
            }
        files = tuple(
            replace(
                entry,
                digest=replacements[entry.path].digest,
                size=replacements[entry.path].size_bytes,
            )
            if entry.path in replacements
            else entry
            for entry in entries
        )
        bundled = await store_listed_bundle(
            storage, [entry for entry in files if not entry.directory]
        )
        digest = harbor_content_digest_from_entries(folder, bundled.entries)
        task_id = uuid4()
        tasks.append(
            {
                **_row_values(template, "task_id", "created_at"),
                "task_id": task_id,
                "name": folder.name,
                "title": folder.name,
                "digest": digest,
                "archive_digest": bundled.manifest.digest,
                "declared_instruction_bytes": replacements["instruction.md"].size_bytes,
            }
        )
        binding = review_binding(template.review_metadata or {}, digest, imported)
        members.append(
            {
                **_row_values(original),
                "path": path,
                "tree_sha": repo.tree_sha(path),
                "task_id": task_id,
                "review_snapshot": binding.snapshot,
                "machine_result_role": binding.machine_result_role,
            }
        )
        references.append(
            {
                "benchmark_id": link.benchmark_id,
                "ordinal": ordinal,
                "task_id": task_id,
                "task_digest": digest,
            }
        )
        gates.append({**_row_values(gate), "task_id": task_id, "digest": digest})
    await session.execute(sa.insert(Task), tasks)
    await session.execute(sa.insert(ValidityGateResult), gates)
    await session.execute(sa.insert(RepoImportTask), members)
    await session.execute(sa.insert(CustomBenchmarkTask), references)
    await session.execute(
        pg_insert(RepoBlobObject).values(list(blobs.values())).on_conflict_do_nothing()
    )
    names = [task["name"] for task in tasks]
    task_ids = [task["task_id"] for task in tasks]
    assert await session.scalar(
        sa.select(sa.func.count())
        .select_from(Task)
        .where(Task.org == template.org, Task.name.in_(names))
    ) == len(tasks)
    for table in (JobSubmission, Trial):
        assert not await session.scalar(
            sa.select(sa.exists().where(table.task_id.in_(task_ids)))
        )
    # New families without jobs or trials have empty score projections.
    # Clear only their setup marks; parity tests check the real projection output.
    await session.execute(
        sa.delete(ScoreRefreshQueue).where(
            ScoreRefreshQueue.task_org == template.org,
            ScoreRefreshQueue.task_name.in_(names),
        )
    )
    await session.commit()


async def _many_tasks(client, session, storage, repo, tmp_path, *, count: int = 16):
    """Import two tasks and seed the rest; the first ten contain MARKER."""
    initial = dict(repo.folders)
    folders = {}
    for index in range(count - len(initial)):
        name = f"task{index:02d}"
        folders[f"evals/tasks/{name}"] = task_folder(tmp_path / name, name, gate=None)
    for index, folder in enumerate([*initial.values(), *folders.values()]):
        text = (folder / "instruction.md").read_text()
        (folder / "instruction.md").write_text(
            text + (f"\n{MARKER}\n" if index < 10 else "\n")
        )
    repo.install()
    benchmark_id, source_id = await _linked(client, repo)
    repo.folders.update(folders)
    repo.install(committed(repo, manifest=PROMPTS_MANIFEST))
    await _seed_imported_members(session, storage, repo, benchmark_id, folders)
    return benchmark_id, source_id


async def _picks(client, benchmark_id: str, body: dict | None, user: str = OWNER):
    """PUT the benchmark's picked prompts as *user*, or DELETE them with no *body*."""
    url = f"/custom-benchmarks/{benchmark_id}/prompts/picks"
    if body is None:
        return await client.delete(url, headers=as_user(user))
    return await client.put(url, json=body, headers=as_user(user))


async def as_new_commit(session) -> None:
    """Drop the import's kept tree after `repo.install` rewrites files at `COMMIT`; in
    production a changed tree is a new commit, so a new import with no kept tree."""
    from ge_api.db.tables import RepoImportTree

    await session.execute(sa.delete(RepoImportTree))
    await session.commit()


async def forget_kept_blobs(session) -> None:
    """Drop every kept repository blob copy, so the next read fetches and verifies
    from GitHub as a blob read for the first time does."""
    from ge_api.db.tables import RepoBlobObject

    await session.execute(sa.delete(RepoBlobObject))
    await session.commit()
