"""Shared repository setup and requests for prompt workspace API tests."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from test_custom_benchmarks_api import BODY as BENCHMARK
from test_repo_imports_api import COMMIT, REPO, FakeRepo, _import, _source, task_folder
from test_repo_imports_api import repo as repo
from test_repo_sources_api import OWNER, VALID_MANIFEST, recorded

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, IssueState
from ge_api.db.tables import Analysis, ImprovementIssue
from ge_api.testing import as_user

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
    as its `ge.toml`, for `repo.install(...)` once the folders are imported."""
    base = repo.routes()[f"GET {REPO}/git/trees/{COMMIT}"][1]["tree"]
    entries, routes = list(base), {}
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
        routes[f"GET {REPO}/contents/ge.toml"] = (200, manifest)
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


async def _many_tasks(client, repo, tmp_path, *, count: int = 16):
    """Import *count* task folders, the first ten holding `MARKER` in their
    instruction, and keep a benchmark on them: (benchmark id, source id)."""
    folders = {}
    for index in range(count - len(repo.folders)):
        name = f"task{index:02d}"
        folders[f"evals/tasks/{name}"] = task_folder(tmp_path / name, name, gate=None)
    repo.folders.update(folders)
    for index, folder in enumerate(repo.folders.values()):
        text = (folder / "instruction.md").read_text()
        (folder / "instruction.md").write_text(
            text + (f"\n{MARKER}\n" if index < 10 else "\n")
        )
    repo.install()
    return await _linked(client, repo)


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
