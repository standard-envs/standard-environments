"""Mocked unit tests for task_qa_prompt_types, discovery, and reads decisions."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RepoBenchmark
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.prompt_workspace_schemas import (
    PromptFileRead,
    PromptInstructionRecoveryRead,
    PromptListingRead,
    PromptRebaseConflictRead,
    PromptSkillRead,
    PromptTaskRead,
)
from ge_api.services import (
    prompt_workspaces as workspace,
)
from ge_api.services import (
    repo_blobs,
    task_qa_prompt_discovery,
    task_qa_prompt_reads,
)
from ge_api.services.prompt_discovery import PROMPT_TOO_LARGE, PromptSourceIdentity
from ge_api.services.task_qa_prompt_discovery import (
    CHANGED_UPSTREAM,
    NOT_TEXT,
    RETAINED,
    discover_prompt_files,
    fetch_prompt_sources,
    prepare_prompt_sources,
    repository_benchmark,
)
from ge_api.services.task_qa_prompt_reads import prepare_prompt_inputs
from ge_api.services.task_qa_prompt_types import (
    PromptDiscovery,
    parse_prompt_call,
)
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage, StoredObject


def _principal() -> Principal:
    """Build a contributor principal."""
    return Principal(user_id="user-1", role=Role.CONTRIBUTOR)


def _session_row(benchmark_id: UUID | None = None) -> TaskQaSession:
    """Build a real TaskQaSession row."""
    return TaskQaSession(
        session_id=uuid4(),
        owner_id="user-1",
        benchmark_id=benchmark_id,
        context={},
    )


def _source_id(import_id: UUID | None = None) -> PromptSourceIdentity:
    """Build a real PromptSourceIdentity."""
    return PromptSourceIdentity(
        source_id=uuid4(),
        import_id=import_id or uuid4(),
        picked_skills=None,
        picked_files=None,
    )


def test_parse_prompt_call_parses_all_tools_and_paths() -> None:
    """prompts, read_prompt, and prepare_proposal parse into PromptCall with paths."""
    p = parse_prompt_call("prompts", {})
    assert p.name == "prompts" and p.paths == set()

    r = parse_prompt_call("read_prompt", {"path": "skills/a.md"})
    assert r.path == "skills/a.md" and r.paths == {"skills/a.md"}

    digest_a = "sha256:" + "a" * 64
    req_id = uuid4()
    prop = parse_prompt_call(
        "prepare_proposal",
        {
            "request_id": str(req_id),
            "rationale": "tighten",
            "changes": [
                {"path": "a.md", "base_digest": digest_a, "content": "x"},
                {"path": "b.md", "base_digest": digest_a, "content": "y"},
                {"path": "a.md", "base_digest": digest_a, "content": "z"},
            ],
        },
    )
    assert prop.proposal is not None
    assert prop.proposal.request_id == req_id
    assert prop.proposal.rationale == "tighten"
    assert len(prop.proposal.changes) == 3 and prop.paths == {"a.md", "b.md"}


@pytest.mark.parametrize(
    ("name", "args", "detail"),
    [
        ("read_prompt", {}, "Invalid evidence tool arguments"),
        ("read_prompt", {"path": 123}, "Invalid evidence tool arguments"),
        ("prepare_proposal", {"rationale": "x"}, "Invalid evidence tool arguments"),
        ("other_tool", {}, "Unknown prompt tool"),
    ],
    ids=["missing-path", "non-str-path", "bad-proposal", "unknown-tool"],
)
def test_parse_prompt_call_rejects_bad_args_and_unknown_tools(
    name: str, args: dict[str, Any], detail: str
) -> None:
    """Invalid arguments and unknown tool names raise 422."""
    with pytest.raises(HTTPException) as exc:
        parse_prompt_call(name, args)
    assert exc.value.status_code == 422 and detail in str(exc.value.detail)


async def test_repository_benchmark_checks_benchmark_id_and_repo_row() -> None:
    """Returns benchmark_id only when row.benchmark_id names a RepoBenchmark."""
    get_none = AsyncMock(return_value=None)
    db_none = cast(AsyncSession, Mock(get=get_none))
    assert await repository_benchmark(db_none, _session_row(None)) is None
    get_none.assert_not_awaited()

    bench_id = uuid4()
    assert await repository_benchmark(db_none, _session_row(bench_id)) is None

    repo = RepoBenchmark(
        benchmark_id=bench_id, source_id=uuid4(), manifest_path="m.toml"
    )
    db_hit = cast(AsyncSession, Mock(get=AsyncMock(return_value=repo)))
    assert await repository_benchmark(db_hit, _session_row(bench_id)) == bench_id


async def test_discover_prompt_files_filters_repo_skills_and_retained_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repo discovery classifies non-text, upstream-changed, and retained paths."""
    bench_id, src_id, task_id = uuid4(), uuid4(), uuid4()
    repo = RepoBenchmark(
        benchmark_id=bench_id, source_id=src_id, manifest_path="m.toml"
    )
    db = cast(AsyncSession, Mock(get=AsyncMock(return_value=repo)))
    listing = PromptListingRead(
        benchmark_id=bench_id,
        source_id=src_id,
        full_name="org/repo",
        commit="abc123",
        skills=[
            PromptSkillRead(
                folder="skills/s1",
                path="skills/s1",
                files=[
                    PromptFileRead(path="skills/s1/ok.md", size=10, edited=True),
                    PromptFileRead(path="skills/s1/tool.py", size=10),
                    PromptFileRead(
                        path="skills/s1/stale.txt", size=10, changed_upstream=True
                    ),
                ],
            )
        ],
        files=[],
        tasks=[
            PromptTaskRead(
                task_id=task_id,
                name="t1",
                folder="tasks/t1",
                path="tasks/t1",
                instruction_paths=["tasks/t1/instruction.md", "tasks/t1/conflict.md"],
            )
        ],
        rebase_conflict=PromptRebaseConflictRead(
            message="conflict",
            import_id=None,
            instructions=[
                PromptInstructionRecoveryRead(
                    path="tasks/t1/conflict.md",
                    size=5,
                    folder="tasks/t1",
                    task_id=task_id,
                    draft_id=uuid4(),
                    revision_id=uuid4(),
                )
            ],
        ),
    )
    ident = _source_id()
    monkeypatch.setattr(
        task_qa_prompt_discovery.workspace,
        "discover_prompts",
        AsyncMock(return_value=(listing, ident)),
    )

    with pytest.raises(HTTPException) as no_gh:
        await discover_prompt_files(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            None,
            _session_row(bench_id),
            {},
        )
    assert no_gh.value.status_code == 503

    found = await discover_prompt_files(
        db,
        cast(ObjectStorage, Mock()),
        _principal(),
        cast(GithubApp, Mock()),
        _session_row(bench_id),
        {},
    )
    assert [f["path"] for f in found.files] == [
        "skills/s1/ok.md",
        "tasks/t1/instruction.md",
    ]
    assert found.files[1]["relative_path"] == "instruction.md"
    assert found.files[0]["commit"] == "abc123"
    assert found.source == ident
    assert found.edited_paths == frozenset({"skills/s1/ok.md"})
    assert found.skill_roots == ("skills/s1",)
    assert found.tick_skills == ("skills/s1/ok.md", "skills/s1/tool.py")
    assert found.tick_instructions == (
        "tasks/t1/instruction.md",
        "tasks/t1/conflict.md",
    )
    assert list(found.unavailable) == [
        {"path": "skills/s1/tool.py", "kind": "skill", "reason": NOT_TEXT},
        {"path": "skills/s1/stale.txt", "kind": "skill", "reason": CHANGED_UPSTREAM},
        {"path": "tasks/t1/conflict.md", "kind": "instruction", "reason": RETAINED},
    ]


async def test_discover_prompt_files_collection_projects_task_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-repo sessions project visible task manifests into instruction items."""
    t1 = uuid4()
    db = cast(AsyncSession, Mock(get=AsyncMock(return_value=None)))
    monkeypatch.setattr(
        task_qa_prompt_discovery,
        "read_visible_task_manifest",
        AsyncMock(return_value=()),
    )
    monkeypatch.setattr(
        task_qa_prompt_discovery.workspace,
        "instruction_paths",
        AsyncMock(return_value=["instruction.md"]),
    )

    found = await discover_prompt_files(
        db,
        cast(ObjectStorage, Mock()),
        _principal(),
        None,
        _session_row(None),
        {"task_ids": [str(t1)]},
    )
    assert found.files == [
        {
            "path": f"{t1}/instruction.md",
            "task_id": str(t1),
            "relative_path": "instruction.md",
            "kind": "instruction",
        }
    ]


async def test_prepare_and_fetch_prompt_sources_gate_repo_and_github(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_prompt_sources skips non-repos; fetch requires github when prepared."""
    bench_id = uuid4()
    db_none = cast(AsyncSession, Mock(get=AsyncMock(return_value=None)))
    assert (
        await prepare_prompt_sources(db_none, _principal(), _session_row(None)) is None
    )

    repo = RepoBenchmark(
        benchmark_id=bench_id, source_id=uuid4(), manifest_path="m.toml"
    )
    db_hit = cast(AsyncSession, Mock(get=AsyncMock(return_value=repo)))
    read_input = object()
    monkeypatch.setattr(
        task_qa_prompt_discovery.workspace,
        "prepare_repo_read",
        AsyncMock(return_value=read_input),
    )
    assert (
        await prepare_prompt_sources(db_hit, _principal(), _session_row(bench_id))
        is read_input
    )

    assert await fetch_prompt_sources(None, None) is None
    with pytest.raises(HTTPException) as exc:
        await fetch_prompt_sources(cast(Any, read_input), None)
    assert exc.value.status_code == 503

    repo_read = object()
    monkeypatch.setattr(
        task_qa_prompt_discovery.workspace,
        "fetch_repo_read",
        AsyncMock(return_value=repo_read),
    )
    assert (
        await fetch_prompt_sources(cast(Any, read_input), cast(GithubApp, Mock()))
        is repo_read
    )


@dataclass(frozen=True)
class _TreeEntry:
    """Minimal git tree entry for prepare_prompt_inputs."""

    path: str
    sha: str


def _prepared_repo(entries: list[_TreeEntry]) -> Any:
    """Build a prepared RepoRead-shaped namespace."""
    return SimpleNamespace(
        token="tok",
        full_name="org/repo",
        reports=[SimpleNamespace(tree=entries)],
        prepared=SimpleNamespace(
            manifest_path="m.toml", source=SimpleNamespace(source_id=uuid4())
        ),
    )


def _stub_prompt_reads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: Any,
    prepared: Any,
    discovery: PromptDiscovery,
) -> AsyncMock:
    """Wire discovery and keep_import_tree boundaries for prepare_prompt_inputs."""
    keep_tree = AsyncMock()
    monkeypatch.setattr(
        task_qa_prompt_reads.discovery_service,
        "prepare_prompt_sources",
        AsyncMock(return_value=source),
    )
    monkeypatch.setattr(
        task_qa_prompt_reads.discovery_service,
        "fetch_prompt_sources",
        AsyncMock(return_value=prepared),
    )
    monkeypatch.setattr(
        task_qa_prompt_reads.discovery_service,
        "discover_prompt_files",
        AsyncMock(return_value=discovery),
    )
    monkeypatch.setattr(task_qa_prompt_reads.workspace, "keep_import_tree", keep_tree)
    return keep_tree


async def test_prepare_prompt_inputs_collection_skips_remote_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When prepared is None, tree and blob persistence are skipped after rollback."""
    disc = PromptDiscovery(files=[{"path": "t/instruction.md", "kind": "instruction"}])
    rollback = AsyncMock()
    db = cast(AsyncSession, Mock(commit=AsyncMock(), rollback=rollback))
    keep_tree = _stub_prompt_reads(
        monkeypatch, source=None, prepared=None, discovery=disc
    )
    kept_blobs = AsyncMock()
    monkeypatch.setattr(task_qa_prompt_reads.repo_blobs, "kept_blobs", kept_blobs)

    res = await prepare_prompt_inputs(
        db, cast(ObjectStorage, Mock()), _principal(), None, _session_row(), {}, set()
    )
    assert res.discovery is disc and res.prepared is None and res.committed_blobs == {}
    keep_tree.assert_not_awaited()
    kept_blobs.assert_not_awaited()
    rollback.assert_awaited_once()


async def test_prepare_prompt_inputs_refuses_drifted_source_identity_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed source_identity raises 409 and still rolls back discovery writes."""
    rollback = AsyncMock()
    db = cast(AsyncSession, Mock(commit=AsyncMock(), rollback=rollback))
    _stub_prompt_reads(
        monkeypatch,
        source=None,
        prepared=None,
        discovery=PromptDiscovery([], source=_source_id()),
    )

    with pytest.raises(HTTPException) as exc:
        await prepare_prompt_inputs(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            None,
            _session_row(),
            {},
            set(),
            source_identity=_source_id(),
        )
    assert exc.value.status_code == 409 and "changed" in str(exc.value.detail)
    rollback.assert_awaited_once()


async def test_prepare_prompt_inputs_fetches_only_unedited_requested_skill_blobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only unedited, requested skill files not already kept are fetched and stored."""
    prepared = _prepared_repo(
        [
            _TreeEntry("s/cached.md", "sha-cached"),
            _TreeEntry("s/new.md", "sha-new"),
            _TreeEntry("s/edited.md", "sha-edited"),
            _TreeEntry("s/unasked.md", "sha-unasked"),
            _TreeEntry("t/inst.md", "sha-inst"),
        ]
    )
    ident = _source_id()
    disc = PromptDiscovery(
        files=[
            {"path": "s/cached.md", "kind": "skill"},
            {"path": "s/new.md", "kind": "skill"},
            {"path": "s/edited.md", "kind": "skill"},
            {"path": "s/unasked.md", "kind": "skill"},
            {"path": "t/inst.md", "kind": "instruction"},
        ],
        source=ident,
        edited_paths=frozenset({"s/edited.md"}),
    )
    cached_obj = StoredObject(digest="sha256:" + "1" * 64, size_bytes=3)
    new_obj = StoredObject(digest="sha256:" + "2" * 64, size_bytes=4)
    fetched: list[str] = []

    async def fake_fetch(_gh: Any, _tok: str, _repo: str, sha: str) -> bytes:
        """Record each fetched blob sha."""
        fetched.append(sha)
        return b"body"

    db = cast(AsyncSession, Mock(commit=AsyncMock(), rollback=AsyncMock()))
    _stub_prompt_reads(monkeypatch, source=object(), prepared=prepared, discovery=disc)
    monkeypatch.setattr(
        task_qa_prompt_reads.repo_blobs,
        "kept_blobs",
        AsyncMock(return_value={"sha-cached": cached_obj}),
    )
    monkeypatch.setattr(
        task_qa_prompt_reads.repo_blobs, "fetch_verified_blob", fake_fetch
    )
    monkeypatch.setattr(
        task_qa_prompt_reads.repo_blobs, "keep_blob", AsyncMock(return_value=new_obj)
    )

    res = await prepare_prompt_inputs(
        db,
        cast(ObjectStorage, Mock()),
        _principal(),
        cast(GithubApp, Mock()),
        _session_row(uuid4()),
        {},
        {"s/cached.md", "s/new.md", "s/edited.md", "t/inst.md"},
        source_identity=ident,
    )
    assert fetched == ["sha-new"]
    assert res.committed_blobs == {"sha-cached": cached_obj, "sha-new": new_obj}


@pytest.mark.parametrize(
    ("fetch_err", "exc_type", "expected_text"),
    [
        (repo_blobs.BlobTooLarge("big"), HTTPException, PROMPT_TOO_LARGE),
        (
            workspace.WorkspaceRefused("stale"),
            workspace.WorkspaceRefused,
            "Prepared prompt base changed: s/new.md",
        ),
    ],
    ids=["blob-too-large", "workspace-refused"],
)
async def test_prepare_prompt_inputs_translates_blob_fetch_errors(
    monkeypatch: pytest.MonkeyPatch,
    fetch_err: Exception,
    exc_type: type[Exception],
    expected_text: str,
) -> None:
    """BlobTooLarge maps to 413 and WorkspaceRefused names the changed path."""
    prepared = _prepared_repo([_TreeEntry("s/new.md", "sha-new")])
    disc = PromptDiscovery(files=[{"path": "s/new.md", "kind": "skill"}])
    db = cast(AsyncSession, Mock(commit=AsyncMock(), rollback=AsyncMock()))
    _stub_prompt_reads(monkeypatch, source=object(), prepared=prepared, discovery=disc)
    monkeypatch.setattr(
        task_qa_prompt_reads.repo_blobs, "kept_blobs", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        task_qa_prompt_reads.repo_blobs,
        "fetch_verified_blob",
        AsyncMock(side_effect=fetch_err),
    )

    with pytest.raises(exc_type) as exc:
        await prepare_prompt_inputs(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            cast(GithubApp, Mock()),
            _session_row(uuid4()),
            {},
            {"s/new.md"},
        )
    if isinstance(exc.value, HTTPException):
        assert exc.value.status_code == 413 and expected_text in str(exc.value.detail)
    else:
        assert expected_text in str(exc.value)
