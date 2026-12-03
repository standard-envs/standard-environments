"""Mocked unit tests for task_qa_proposals helper, context, and result decisions."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, RunGroup
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
from ge_api.prompt_workspace_schemas import PromptViewRead
from ge_api.services import task_qa_proposals
from ge_api.services.authoring import MAX_FILE_BYTES, AuthoringFile, AuthoringNotFound
from ge_api.services.prompt_discovery import (
    PROMPT_TOO_LARGE,
    BlobTooLarge,
    PromptSourceIdentity,
)
from ge_api.services.task_qa_prompt_types import PromptDiscovery, PromptInputs
from ge_api.services.task_qa_proposals import (
    NOT_PROMPT,
    _collection_prompt_file,
    _prepared_prompt_bytes,
    _prompt_content,
    _require_prompt_paths,
    _validate_prompt_source,
    _workspace_prompt,
    experiment_origin,
    prepare_prompt_discovery,
    prompt_bytes,
    prompt_context,
    prompt_context_files,
    record_experiment_result,
    with_prompt_paths,
)
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage


def _principal() -> Principal:
    """Build a contributor principal."""
    return Principal(user_id="user-1", role=Role.CONTRIBUTOR)


def _session_row(benchmark_id: UUID | None = None) -> TaskQaSession:
    """Build a real TaskQaSession row."""
    return TaskQaSession(
        session_id=uuid4(), owner_id="user-1", benchmark_id=benchmark_id, context={}
    )


def _source(
    *,
    source_id: UUID | None = None,
    import_id: UUID | None = None,
    picked: tuple[str, ...] | None = None,
) -> PromptSourceIdentity:
    """Build a real PromptSourceIdentity."""
    return PromptSourceIdentity(
        source_id=source_id or uuid4(),
        import_id=import_id or uuid4(),
        picked_skills=picked,
        picked_files=None,
    )


def test_require_prompt_paths_and_with_prompt_paths() -> None:
    """Path subset check rejects unknown paths; baseline selection is stripped."""
    _require_prompt_paths(["a.md"], {"a.md", "b.md"})
    with pytest.raises(HTTPException) as exc:
        _require_prompt_paths(["a.md", "bad.py"], {"a.md"})
    assert exc.value.status_code == 422

    merged = with_prompt_paths(
        {"task_ids": ["t1"], "prompt_selection": {"old": True}},
        {"editable_paths": ["a.md"], "extra": "ignored"},
    )
    assert merged == {"task_ids": ["t1"], "editable_paths": ["a.md"]}


async def test_prompt_context_files_and_prepare_prompt_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty collections skip discovery; prepare commits before remote fetch."""
    discovered = PromptDiscovery([{"path": "discovered.md"}])
    discover_mock = AsyncMock(return_value=discovered)
    monkeypatch.setattr(task_qa_proposals, "discover_prompt_files", discover_mock)
    db = cast(AsyncSession, Mock(get=AsyncMock(return_value=None)))
    storage = cast(ObjectStorage, Mock())
    principal = _principal()
    row = _session_row()

    empty = await prompt_context_files(db, storage, principal, None, row, {})
    assert empty.files == []
    discover_mock.assert_not_awaited()

    editable_ctx = {"editable_paths": ["a.md"]}
    found = await prompt_context_files(db, storage, principal, None, row, editable_ctx)
    assert found is discovered
    discover_mock.assert_awaited_once_with(
        db, storage, principal, None, row, editable_ctx, prepared=None
    )

    events: list[str] = []
    prepared_source = object()
    fetched_sources = object()
    github = cast(GithubApp, Mock())
    repo_row = _session_row(uuid4())

    class _Nested:
        """Async context manager recording savepoint entry/exit order."""

        async def __aenter__(self) -> None:
            """Record savepoint entry."""
            events.append("nested_enter")

        async def __aexit__(self, *_a: Any) -> None:
            """Record savepoint exit."""
            events.append("nested_exit")

    async def fake_commit() -> None:
        """Record a transaction commit."""
        events.append("commit")

    async def fake_prepare(
        in_db: AsyncSession, in_principal: Principal, in_row: TaskQaSession
    ) -> object:
        """Verify prepare arguments and return the prepared source sentinel."""
        assert (in_db, in_principal, in_row) == (tx_db, principal, repo_row)
        events.append("prepare")
        return prepared_source

    async def fake_fetch(source: object, in_github: GithubApp | None) -> object:
        """Verify fetch receives the prepared source and return fetched sources."""
        assert (source, in_github) == (prepared_source, github)
        events.append("fetch")
        return fetched_sources

    async def fake_discover(
        in_db: AsyncSession,
        in_storage: ObjectStorage,
        in_principal: Principal,
        in_github: GithubApp | None,
        in_row: TaskQaSession,
        in_ctx: dict[str, Any],
        *,
        prepared: object = None,
    ) -> PromptDiscovery:
        """Verify discovery receives fetched sources and return discovered files."""
        assert (in_db, in_storage, in_principal, in_github, in_row, in_ctx) == (
            tx_db,
            storage,
            principal,
            github,
            repo_row,
            editable_ctx,
        )
        assert prepared is fetched_sources
        events.append("discover")
        return discovered

    tx_db = cast(
        AsyncSession,
        Mock(
            get=AsyncMock(return_value=object()),
            commit=AsyncMock(side_effect=fake_commit),
            begin_nested=Mock(return_value=_Nested()),
        ),
    )
    monkeypatch.setattr(task_qa_proposals, "prepare_prompt_sources", fake_prepare)
    monkeypatch.setattr(task_qa_proposals, "fetch_prompt_sources", fake_fetch)
    monkeypatch.setattr(task_qa_proposals, "discover_prompt_files", fake_discover)
    prepared = await prepare_prompt_discovery(
        tx_db, storage, principal, github, repo_row, editable_ctx
    )
    assert prepared is discovered
    assert events == [
        "prepare",
        "commit",
        "fetch",
        "nested_enter",
        "discover",
        "nested_exit",
        "commit",
    ]


async def test_validate_prompt_source_distinguishes_import_vs_picked_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source validation distinguishes import changes from picked-prompt changes."""
    sid, imp1, imp2 = uuid4(), uuid4(), uuid4()
    src = _source(source_id=sid, import_id=imp1, picked=("a",))
    row = _session_row(uuid4())
    db = cast(AsyncSession, Mock())

    await _validate_prompt_source(db, row, PromptDiscovery([], source=None))

    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "read_prompt_source_identity",
        AsyncMock(return_value=_source(source_id=sid, import_id=imp2, picked=("a",))),
    )
    with pytest.raises(HTTPException) as imp_exc:
        await _validate_prompt_source(db, row, PromptDiscovery([], source=src))
    assert imp_exc.value.status_code == 409 and "import changed" in str(
        imp_exc.value.detail
    )

    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "read_prompt_source_identity",
        AsyncMock(return_value=_source(source_id=sid, import_id=imp1, picked=("b",))),
    )
    with pytest.raises(HTTPException) as pick_exc:
        await _validate_prompt_source(db, row, PromptDiscovery([], source=src))
    assert pick_exc.value.status_code == 409 and "picked prompts" in str(
        pick_exc.value.detail
    )


async def test_prompt_context_handles_collection_and_repo_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collection drops prompt_selection; repo locks and splits ticked prompts."""
    db = cast(AsyncSession, Mock())
    monkeypatch.setattr(
        task_qa_proposals, "repository_benchmark", AsyncMock(return_value=None)
    )
    stripped = await prompt_context(
        db,
        cast(ObjectStorage, Mock()),
        _principal(),
        None,
        _session_row(),
        {"prompt_selection": {"x": 1}, "task_ids": ["t1"]},
        lock=False,
    )
    assert stripped == {"task_ids": ["t1"]}

    monkeypatch.setattr(
        task_qa_proposals,
        "discover_prompt_files",
        AsyncMock(return_value=PromptDiscovery([{"path": "ok.md"}])),
    )
    col = await prompt_context(
        db,
        cast(ObjectStorage, Mock()),
        _principal(),
        None,
        _session_row(),
        {"editable_paths": ["ok.md"], "prompt_selection": {"x": 1}},
        lock=False,
    )
    assert col == {"editable_paths": ["ok.md"]}

    bench_id = uuid4()
    ident = _source()
    locks: list[str] = []
    monkeypatch.setattr(
        task_qa_proposals, "repository_benchmark", AsyncMock(return_value=bench_id)
    )
    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "lock_source",
        AsyncMock(side_effect=lambda *_a: locks.append("source")),
    )
    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "lock_source_import",
        AsyncMock(side_effect=lambda *_a: locks.append("import")),
    )
    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "lock_view",
        AsyncMock(side_effect=lambda *_a: locks.append("view")),
    )
    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "read_prompt_source_identity",
        AsyncMock(return_value=ident),
    )
    monkeypatch.setattr(
        task_qa_proposals.workspace,
        "read_view",
        AsyncMock(
            return_value=PromptViewRead(
                saved=True, open_paths=["ok.md", "known.py", "other.tpl"]
            )
        ),
    )
    disc = PromptDiscovery(
        files=[{"path": "ok.md"}],
        source=ident,
        unavailable=({"path": "known.py", "kind": "skill", "reason": "bad ext"},),
    )
    repo_ctx = await prompt_context(
        db,
        cast(ObjectStorage, Mock()),
        _principal(),
        None,
        _session_row(bench_id),
        {"prompt_selection": {"x": 1}},
        lock=True,
        discovery=disc,
    )
    assert locks == ["source", "import", "view"]
    assert repo_ctx == {
        "editable_paths": ["ok.md"],
        "unavailable_prompts": [
            {"path": "known.py", "reason": "bad ext"},
            {"path": "other.tpl", "reason": NOT_PROMPT},
        ],
    }


async def test_prompt_content_workspace_prompt_and_collection_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Byte cap and BlobTooLarge map to 413; missing collection file returns empty."""

    async def _gen(*parts: bytes) -> AsyncGenerator[bytes]:
        """Yield byte chunks for _prompt_content tests."""
        for part in parts:
            yield part

    assert await _prompt_content(_gen(b"ab", b"cd")) == b"abcd"
    assert len(await _prompt_content(_gen(b"a" * MAX_FILE_BYTES))) == MAX_FILE_BYTES

    with pytest.raises(HTTPException) as big_exc:
        await _prompt_content(_gen(b"a" * MAX_FILE_BYTES, b"b"))
    assert big_exc.value.status_code == 413 and PROMPT_TOO_LARGE in str(
        big_exc.value.detail
    )

    async def _raise_blob() -> AsyncGenerator[bytes]:
        """Simulate BlobTooLarge from workspace reader."""
        raise BlobTooLarge("too big")

    with pytest.raises(HTTPException) as blob_exc:
        await _workspace_prompt(_raise_blob())
    assert blob_exc.value.status_code == 413

    task_id, draft_id, rev_id = uuid4(), uuid4(), uuid4()
    rev = DraftRevision(revision_id=rev_id, draft_id=draft_id, manifest_digest="d")
    db = cast(AsyncSession, Mock(get_one=AsyncMock(return_value=rev)))
    storage = cast(ObjectStorage, Mock())
    monkeypatch.setattr(
        task_qa_proposals,
        "create_or_resume_draft",
        AsyncMock(
            return_value=SimpleNamespace(draft_id=draft_id, current_revision_id=rev_id)
        ),
    )
    existing = AuthoringFile(
        revision_id=rev_id, path="instruction.md", content="real prompt"
    )
    read_mock = AsyncMock(return_value=existing)
    monkeypatch.setattr(task_qa_proposals, "read_draft_revision_file", read_mock)
    got_id, got_file = await _collection_prompt_file(
        db,
        storage,
        _principal(),
        {"task_id": str(task_id), "relative_path": "instruction.md"},
    )
    assert got_id == draft_id
    assert got_file == existing
    read_mock.assert_awaited_once_with(storage, rev, "instruction.md")

    monkeypatch.setattr(
        task_qa_proposals,
        "read_draft_revision_file",
        AsyncMock(side_effect=AuthoringNotFound("missing")),
    )
    got_id, got_file = await _collection_prompt_file(
        db,
        storage,
        _principal(),
        {"task_id": str(task_id), "relative_path": "instruction.md"},
    )
    assert got_id == draft_id
    assert got_file == AuthoringFile(
        revision_id=rev_id, path="instruction.md", content=""
    )


async def test_prompt_bytes_and_prepared_prompt_bytes_route_repo_vs_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repo reads require github and pass committed_blobs; collections read drafts."""
    bench_id, task_id, rev_id = uuid4(), uuid4(), uuid4()
    db = cast(AsyncSession, Mock())
    monkeypatch.setattr(
        task_qa_proposals, "repository_benchmark", AsyncMock(return_value=bench_id)
    )
    with pytest.raises(HTTPException) as no_gh:
        await prompt_bytes(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            None,
            _session_row(bench_id),
            {"path": "a.md"},
        )
    assert no_gh.value.status_code == 503

    async def _stream(*_a: Any, **_kw: Any) -> AsyncGenerator[bytes]:
        """Return a tiny UTF-8 byte stream."""
        yield b"repo-bytes"

    read_mock = AsyncMock(side_effect=lambda *_a, **_kw: _stream())
    monkeypatch.setattr(task_qa_proposals.workspace, "read_prompt_file", read_mock)
    assert (
        await prompt_bytes(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            cast(GithubApp, Mock()),
            _session_row(bench_id),
            {"path": "a.md"},
        )
        == b"repo-bytes"
    )
    inputs = PromptInputs(PromptDiscovery([]), None, committed_blobs={})
    repo_handle = cast(Any, object())
    assert (
        await _prepared_prompt_bytes(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            cast(GithubApp, Mock()),
            _session_row(bench_id),
            {"path": "a.md"},
            inputs,
            repo_handle,
        )
        == b"repo-bytes"
    )
    assert read_mock.call_args_list[0].kwargs == {}
    assert read_mock.call_args_list[1].kwargs == {
        "prepared": repo_handle,
        "committed_blobs": inputs.committed_blobs,
    }

    monkeypatch.setattr(
        task_qa_proposals, "repository_benchmark", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        task_qa_proposals,
        "_collection_prompt_file",
        AsyncMock(
            return_value=(
                uuid4(),
                AuthoringFile(revision_id=rev_id, path="i.md", content="col"),
            )
        ),
    )
    assert (
        await _prepared_prompt_bytes(
            db,
            cast(ObjectStorage, Mock()),
            _principal(),
            None,
            _session_row(),
            {"task_id": str(task_id), "relative_path": "i.md"},
            inputs,
            None,
        )
        == b"col"
    )


async def test_experiment_origin_and_record_experiment_result() -> None:
    """Origin resolves refinement issue_id; result records deduplicated history."""
    prop = TaskQaProposal(
        proposal_id=uuid4(),
        session_id=uuid4(),
        turn_id=uuid4(),
        request_id=uuid4(),
        rationale="r",
        changes=[],
        result={},
    )
    scalar_none = AsyncMock(return_value=None)
    db_none = cast(AsyncSession, Mock(scalar=scalar_none))
    assert await experiment_origin(db_none, prop) is None
    scalar_none.assert_not_awaited()

    issue_id = uuid4()
    prop.result = {"refinement_id": str(uuid4())}
    db_hit = cast(AsyncSession, Mock(scalar=AsyncMock(return_value=issue_id)))
    origin = await experiment_origin(db_hit, prop)
    assert origin is not None and origin.issue_id == issue_id

    @dataclass
    class _CompResult:
        """Minimal comparison result with comparison_id and groups."""

        comparison_id: UUID
        groups: list[RunGroup]

    bench_id, g1, g2, c1, c2 = (uuid4() for _ in range(5))
    rg1 = RunGroup(group_id=g1, custom_benchmark_id=bench_id, launch_request={"k": 1})
    rg2 = RunGroup(group_id=g2, custom_benchmark_id=bench_id, launch_request=None)
    prop.result = {
        "comparison_id": str(c1),
        "benchmark_id": str(bench_id),
        "group_ids": [str(g1)],
    }
    db_res = cast(AsyncSession, Mock(scalars=AsyncMock(return_value=[rg1, rg2])))
    await record_experiment_result(db_res, prop, _CompResult(c2, [rg1, rg2]))

    assert prop.result["comparison_id"] == str(c2)
    assert prop.result["evaluation_history"] == [
        {
            "comparison_id": str(c1),
            "benchmark_id": str(bench_id),
            "group_ids": [str(g1)],
        }
    ]
    assert rg1.launch_request == {"k": 1, "qa_proposal_id": str(prop.proposal_id)}
    assert rg2.launch_request == {"qa_proposal_id": str(prop.proposal_id)}

    scalars_dup = AsyncMock()
    db_dup = cast(AsyncSession, Mock(scalars=scalars_dup))
    await record_experiment_result(db_dup, prop, _CompResult(c1, [rg1]))
    scalars_dup.assert_not_awaited()
