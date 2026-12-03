"""Mocked unit tests for task_qa_comparisons and task_qa_approval decisions."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, Task
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.services import task_qa_approval, task_qa_comparisons
from ge_api.services.task_qa_approval import approval_state, prepare_approval_inputs
from ge_api.services.task_qa_comparisons import (
    _prompt_draft_revision,
    comparison_diffs,
    prepare_experiment,
)
from ge_api.services.task_qa_prompt_types import PromptDiscovery, PromptInputs
from ge_api.services.task_tree import ManifestReadBudget
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage


class _MemoryStorage:
    """In-memory ObjectStorage subset with zero disk or network IO."""

    def __init__(self) -> None:
        """Initialize an empty content-addressed blob map."""
        self._blobs: dict[str, bytes] = {}

    def store_blob(self, data: bytes) -> str:
        """Store raw bytes under their SHA-256 digest and return that digest."""
        key = digest_bytes(data)
        self._blobs[key] = data
        return key

    def store_manifest(self, files: dict[str, str]) -> str:
        """Encode UTF-8 files into a real layer manifest stored in memory."""
        entries: list[LayerEntry] = []
        for path, text in sorted(files.items()):
            raw = text.encode("utf-8")
            blob_digest = self.store_blob(raw)
            entries.append(
                LayerEntry(
                    path=path,
                    digest=blob_digest,
                    size=len(raw),
                    directory=False,
                    mode=0o644,
                )
            )
        manifest_bytes = encode_layer_manifest(entries)
        return self.store_blob(manifest_bytes)

    async def get_prefix(self, blob_digest: str, max_bytes: int) -> bytes:
        """Return up to max_bytes from the stored in-memory blob."""
        if blob_digest not in self._blobs:
            raise FileNotFoundError(blob_digest)
        return self._blobs[blob_digest][:max_bytes]


def _principal(user_id: str = "user-1") -> Principal:
    """Build a contributor principal."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def _session_row(
    *,
    owner_id: str = "user-1",
    benchmark_id: UUID | None = None,
    context_revision: int = 1,
    context: dict[str, Any] | None = None,
) -> TaskQaSession:
    """Build a real TaskQaSession row."""
    return TaskQaSession(
        session_id=uuid4(),
        owner_id=owner_id,
        benchmark_id=benchmark_id,
        context_revision=context_revision,
        context=context if context is not None else {"task_ids": []},
    )


def _proposal_row(
    session_id: UUID,
    turn_id: UUID,
    *,
    status: str = "approved",
    changes: list[dict[str, Any]] | None = None,
    experiment: dict[str, Any] | None = None,
    rationale: str = "tighten wording",
    request_id: UUID | None = None,
) -> TaskQaProposal:
    """Build a real TaskQaProposal row."""
    return TaskQaProposal(
        proposal_id=uuid4(),
        session_id=session_id,
        turn_id=turn_id,
        request_id=request_id or uuid4(),
        kind="prompt",
        rationale=rationale,
        changes=changes if changes is not None else [],
        experiment=experiment,
        status=status,
    )


def _turn_row(
    session_id: UUID,
    *,
    turn_id: UUID | None = None,
    context: dict[str, Any] | None = None,
) -> TaskQaTurn:
    """Build a real TaskQaTurn row."""
    return TaskQaTurn(
        turn_id=turn_id or uuid4(),
        session_id=session_id,
        request_id=uuid4(),
        message="check prompt",
        context=context if context is not None else {"task_ids": []},
        context_revision=1,
        status="completed",
    )


@dataclass(frozen=True)
class _DraftHandle:
    """Minimal draft handle returned by create_or_resume_draft."""

    draft_id: UUID


def test_approval_state_is_order_independent_and_tracks_every_field() -> None:
    """approval_state canonicalizes dict key order and changes on any tracked field."""
    bench_id = uuid4()
    turn_id = uuid4()
    req_id = uuid4()
    row = _session_row(
        benchmark_id=bench_id,
        context_revision=2,
        context={"b": 2, "a": 1},
    )
    reordered = _session_row(
        benchmark_id=bench_id,
        context_revision=2,
        context={"a": 1, "b": 2},
    )
    proposal = _proposal_row(
        row.session_id,
        turn_id,
        request_id=req_id,
        rationale="initial",
        changes=[{"path": "instruction.md", "digest": "a" * 64}],
    )
    baseline = approval_state(row, proposal)
    assert approval_state(reordered, proposal) == baseline

    variants = [
        (
            _session_row(
                benchmark_id=uuid4(), context_revision=2, context={"a": 1, "b": 2}
            ),
            proposal,
        ),
        (
            _session_row(
                benchmark_id=bench_id, context_revision=3, context={"a": 1, "b": 2}
            ),
            proposal,
        ),
        (
            _session_row(benchmark_id=bench_id, context_revision=2, context={"a": 9}),
            proposal,
        ),
        (
            row,
            _proposal_row(
                row.session_id,
                uuid4(),
                request_id=req_id,
                rationale="initial",
                changes=proposal.changes,
            ),
        ),
        (
            row,
            _proposal_row(
                row.session_id,
                turn_id,
                request_id=uuid4(),
                rationale="initial",
                changes=proposal.changes,
            ),
        ),
        (
            row,
            _proposal_row(
                row.session_id,
                turn_id,
                request_id=req_id,
                rationale="changed",
                changes=proposal.changes,
            ),
        ),
        (
            row,
            _proposal_row(
                row.session_id,
                turn_id,
                request_id=req_id,
                rationale="initial",
                changes=[{"path": "other.md"}],
            ),
        ),
    ]
    for mutated_row, mutated_proposal in variants:
        assert approval_state(mutated_row, mutated_proposal) != baseline


async def test_prepare_approval_inputs_deduplicates_paths_and_binds_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_approval_inputs passes deduplicated paths, row.context, and state."""
    import json

    bench_id = uuid4()
    turn_id = uuid4()
    row = _session_row(
        benchmark_id=bench_id, context_revision=3, context={"task_ids": ["t1"]}
    )
    proposal = _proposal_row(
        row.session_id,
        turn_id,
        rationale="tighten",
        changes=[
            {"path": "a.md"},
            {"path": "b.md"},
            {"path": "a.md"},
        ],
    )
    discovery = PromptDiscovery(files=[{"path": "a.md"}])
    inputs = PromptInputs(discovery=discovery, prepared=None, committed_blobs={})
    captured: list[tuple[dict[str, Any], set[str]]] = []

    async def fake_prepare(
        _db: Any,
        _storage: Any,
        _principal: Any,
        _github: Any,
        _row: Any,
        ctx: dict[str, Any],
        paths: set[str],
    ) -> PromptInputs:
        """Capture context and prompt paths and return stubbed PromptInputs."""
        captured.append((ctx, paths))
        return inputs

    monkeypatch.setattr(task_qa_approval, "prepare_prompt_inputs", fake_prepare)
    db = cast(AsyncSession, Mock())
    storage = cast(ObjectStorage, _MemoryStorage())

    result = await prepare_approval_inputs(
        db, storage, _principal(), None, row, proposal
    )

    assert captured == [({"task_ids": ["t1"]}, {"a.md", "b.md"})]
    state_doc = json.loads(result.state)
    assert state_doc["benchmark"] == str(bench_id)
    assert state_doc["revision"] == 3
    assert state_doc["turn"] == str(turn_id)
    assert state_doc["rationale"] == "tighten"
    assert state_doc["context"] == {"task_ids": ["t1"]}


async def test_comparison_diffs_builds_real_unified_diffs_and_skips_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changed, added, and removed prompts emit diffs; identical entries are skipped."""
    storage = _MemoryStorage()
    task_id, rev_id = uuid4(), uuid4()
    before_digest = storage.store_manifest(
        {
            "instruction.md": "old line\n",
            "same.md": "unchanged\n",
            "removed.md": "gone\n",
        }
    )
    after_digest = storage.store_manifest(
        {
            "instruction.md": "new line\n",
            "same.md": "unchanged\n",
            "added.md": "fresh\n",
        }
    )
    task = Task(
        task_id=task_id, org="o", name="t", version=1, archive_digest=before_digest
    )
    revision = DraftRevision(
        revision_id=rev_id, draft_id=uuid4(), manifest_digest=after_digest
    )
    objects: dict[tuple[type[Any], UUID], Any] = {
        (Task, task_id): task,
        (DraftRevision, rev_id): revision,
    }
    db = cast(
        AsyncSession,
        Mock(get_one=AsyncMock(side_effect=lambda model, key: objects[(model, key)])),
    )
    monkeypatch.setattr(
        task_qa_comparisons.workspace,
        "instruction_paths",
        AsyncMock(return_value=["instruction.md", "same.md", "added.md", "removed.md"]),
    )

    diffs = await comparison_diffs(
        db,
        cast(ObjectStorage, storage),
        {str(task_id): {"expected_revision_id": str(rev_id)}},
    )

    by_path = {entry["path"]: entry["diff"] for entry in diffs}
    assert set(by_path) == {
        f"{task_id}/instruction.md",
        f"{task_id}/added.md",
        f"{task_id}/removed.md",
    }
    assert "--- committed/instruction.md" in by_path[f"{task_id}/instruction.md"]
    assert "+++ edited/instruction.md" in by_path[f"{task_id}/instruction.md"]
    assert "-old line" in by_path[f"{task_id}/instruction.md"]
    assert "+new line" in by_path[f"{task_id}/instruction.md"]
    assert "+fresh" in by_path[f"{task_id}/added.md"]
    assert "-gone" in by_path[f"{task_id}/removed.md"]


async def test_prompt_draft_revision_accepts_prompt_only_and_refuses_code_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only drafts whose changed files are declared instructions are frozen."""
    storage = _MemoryStorage()
    task_id, draft_id, rev_id = uuid4(), uuid4(), uuid4()
    manifest_digest = storage.store_manifest({"instruction.md": "hi\n"})
    task = Task(
        task_id=task_id, org="o", name="t", version=1, archive_digest=manifest_digest
    )
    db = cast(AsyncSession, Mock(get_one=AsyncMock(return_value=task)))
    monkeypatch.setattr(
        task_qa_comparisons.workspace,
        "instruction_paths",
        AsyncMock(return_value=["instruction.md"]),
    )
    monkeypatch.setattr(
        task_qa_comparisons.workspace,
        "task_draft_changes",
        AsyncMock(return_value=(rev_id, ["instruction.md"])),
    )

    frozen_rev = await _prompt_draft_revision(
        db,
        cast(ObjectStorage, storage),
        task_id,
        draft_id,
        budget=ManifestReadBudget(),
    )
    assert frozen_rev == rev_id

    monkeypatch.setattr(
        task_qa_comparisons.workspace,
        "task_draft_changes",
        AsyncMock(return_value=(rev_id, ["instruction.md", "tests/test_a.py"])),
    )
    with pytest.raises(HTTPException) as exc_info:
        await _prompt_draft_revision(
            db,
            cast(ObjectStorage, storage),
            task_id,
            draft_id,
            budget=ManifestReadBudget(),
        )
    assert exc_info.value.status_code == 409
    assert "prompt-only draft" in str(exc_info.value.detail)


@pytest.mark.parametrize(
    "case",
    ["wrong-owner", "wrong-proposal-session", "missing-turn", "wrong-turn-session"],
)
async def test_prepare_experiment_refuses_missing_or_mismatched_turn_and_owner(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Owner, proposal session, or turn ownership mismatch raises 404."""
    row = _session_row(owner_id="other-user" if case == "wrong-owner" else "user-1")
    turn_id = uuid4()
    proposal = _proposal_row(
        uuid4() if case == "wrong-proposal-session" else row.session_id,
        turn_id,
        experiment={"commit": "immutable tasks"},
    )
    turn = (
        None
        if case == "missing-turn"
        else _turn_row(
            uuid4() if case == "wrong-turn-session" else row.session_id,
            turn_id=turn_id,
        )
    )
    db = cast(AsyncSession, Mock(get=AsyncMock(return_value=turn)))
    storage = cast(ObjectStorage, _MemoryStorage())
    monkeypatch.setattr(
        task_qa_comparisons,
        "authorize_context",
        AsyncMock(return_value={"task_ids": []}),
    )
    monkeypatch.setattr(
        task_qa_comparisons, "repository_benchmark", AsyncMock(return_value=None)
    )

    with pytest.raises(HTTPException) as exc_info:
        await prepare_experiment(
            db, storage, _principal("user-1"), None, row, proposal, None
        )

    assert exc_info.value.status_code == 404
    assert "Proposal turn not found" in str(exc_info.value.detail)


async def test_prepare_experiment_checks_status_existing_experiment_and_repo_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unapproved and repository proposals raise 409; existing experiment returns."""
    row = _session_row()
    turn = _turn_row(row.session_id)
    db = cast(AsyncSession, Mock(get=AsyncMock(return_value=turn)))
    storage = cast(ObjectStorage, _MemoryStorage())
    monkeypatch.setattr(
        task_qa_comparisons,
        "authorize_context",
        AsyncMock(return_value={"task_ids": []}),
    )
    monkeypatch.setattr(
        task_qa_comparisons, "repository_benchmark", AsyncMock(return_value=None)
    )
    bytes_mock = AsyncMock()
    monkeypatch.setattr(task_qa_comparisons, "_prepared_prompt_bytes", bytes_mock)

    pending = _proposal_row(row.session_id, turn.turn_id, status="pending")
    with pytest.raises(HTTPException) as pending_exc:
        await prepare_experiment(db, storage, _principal(), None, row, pending, None)
    assert pending_exc.value.status_code == 409
    assert "Approve a benchmark prompt proposal" in str(pending_exc.value.detail)

    cached = {"commit": "immutable tasks", "task_ids": ["t1"]}
    already = _proposal_row(row.session_id, turn.turn_id, experiment=cached)
    assert (
        await prepare_experiment(db, storage, _principal(), None, row, already, None)
        is cached
    )
    bytes_mock.assert_not_awaited()

    monkeypatch.setattr(
        task_qa_comparisons, "repository_benchmark", AsyncMock(return_value=uuid4())
    )
    repo_prop = _proposal_row(row.session_id, turn.turn_id)
    with pytest.raises(HTTPException) as repo_exc:
        await prepare_experiment(db, storage, _principal(), None, row, repo_prop, None)
    assert repo_exc.value.status_code == 409
    assert "Prompts tab" in str(repo_exc.value.detail)


async def test_prepare_experiment_refuses_drifted_approved_prompt_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed prompt body fails real SHA-256 digest verification with 409."""
    row = _session_row()
    turn = _turn_row(row.session_id)
    proposal = _proposal_row(
        row.session_id,
        turn.turn_id,
        changes=[
            {
                "target": {"task_id": str(uuid4()), "path": "instruction.md"},
                "digest": f"sha256:{hashlib.sha256(b'approved body').hexdigest()}",
            }
        ],
    )
    db = cast(AsyncSession, Mock(get=AsyncMock(return_value=turn)))
    storage = cast(ObjectStorage, _MemoryStorage())
    inputs = PromptInputs(PromptDiscovery([]), None, {})
    monkeypatch.setattr(
        task_qa_comparisons,
        "authorize_context",
        AsyncMock(return_value={"task_ids": []}),
    )
    monkeypatch.setattr(
        task_qa_comparisons, "repository_benchmark", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        task_qa_comparisons,
        "_prepared_prompt_bytes",
        AsyncMock(return_value=b"drifted body"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await prepare_experiment(db, storage, _principal(), None, row, proposal, inputs)

    assert exc_info.value.status_code == 409
    assert "Approved prompt changed" in str(exc_info.value.detail)


async def test_prepare_experiment_freezes_collection_experiment_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matching prompt bytes freeze drafts, unified diffs, and affected task ids."""
    storage = _MemoryStorage()
    row = _session_row()
    t1, t2 = uuid4(), uuid4()
    d1, d2 = uuid4(), uuid4()
    r1, r2 = uuid4(), uuid4()
    t1_before = storage.store_manifest(
        {"instruction.md": "before\n", "extra.md": "old extra\n"}
    )
    t1_after = storage.store_manifest(
        {"instruction.md": "after\n", "extra.md": "extra\n"}
    )
    t2_before = storage.store_manifest({"instruction.md": "same\n"})
    t2_after = storage.store_manifest({"instruction.md": "same\n"})
    objects: dict[tuple[type[Any], UUID], Any] = {
        (Task, t1): Task(
            task_id=t1, org="o", name="t1", version=1, archive_digest=t1_before
        ),
        (Task, t2): Task(
            task_id=t2, org="o", name="t2", version=1, archive_digest=t2_before
        ),
        (DraftRevision, r1): DraftRevision(
            revision_id=r1, draft_id=d1, manifest_digest=t1_after
        ),
        (DraftRevision, r2): DraftRevision(
            revision_id=r2, draft_id=d2, manifest_digest=t2_after
        ),
    }
    turn = _turn_row(row.session_id, context={"task_ids": [str(t1), str(t2)]})
    bytes_by_path = {"instruction.md": b"after\n", "extra.md": b"extra\n"}
    proposal = _proposal_row(
        row.session_id,
        turn.turn_id,
        changes=[
            {
                "target": {"task_id": str(t1), "path": "instruction.md"},
                "digest": (
                    "sha256:"
                    + hashlib.sha256(bytes_by_path["instruction.md"]).hexdigest()
                ),
            },
            {
                "target": {"task_id": str(t1), "path": "extra.md"},
                "digest": (
                    "sha256:" + hashlib.sha256(bytes_by_path["extra.md"]).hexdigest()
                ),
            },
        ],
    )
    db = cast(
        AsyncSession,
        Mock(
            get=AsyncMock(return_value=turn),
            get_one=AsyncMock(side_effect=lambda model, key: objects[(model, key)]),
        ),
    )
    draft_map = {t1: _DraftHandle(d1), t2: _DraftHandle(d2)}
    rev_map = {t1: (r1, ["instruction.md", "extra.md"]), t2: (r2, [])}
    verified_targets: list[dict[str, Any]] = []

    async def fake_prompt_bytes(
        _db: Any,
        _st: Any,
        _p: Any,
        _gh: Any,
        _row: Any,
        target: dict[str, Any],
        _inputs: Any,
        _repo: Any,
    ) -> bytes:
        """Record verified target and return its corresponding approved bytes."""
        verified_targets.append(target)
        return bytes_by_path[target["path"]]

    monkeypatch.setattr(
        task_qa_comparisons,
        "authorize_context",
        AsyncMock(return_value={"task_ids": [str(t1), str(t2)]}),
    )
    monkeypatch.setattr(
        task_qa_comparisons, "repository_benchmark", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        task_qa_comparisons, "_prepared_prompt_bytes", fake_prompt_bytes
    )
    monkeypatch.setattr(
        task_qa_comparisons,
        "create_or_resume_draft",
        AsyncMock(side_effect=lambda _db, _st, _p, tid: draft_map[tid]),
    )
    monkeypatch.setattr(
        task_qa_comparisons.workspace,
        "instruction_paths",
        AsyncMock(return_value=["instruction.md", "extra.md"]),
    )
    monkeypatch.setattr(
        task_qa_comparisons.workspace,
        "task_draft_changes",
        AsyncMock(side_effect=lambda _db, _st, tid, _did, **_kw: rev_map[tid]),
    )
    inputs = PromptInputs(PromptDiscovery([]), None, {})

    experiment = await prepare_experiment(
        db, cast(ObjectStorage, storage), _principal(), None, row, proposal, inputs
    )

    assert proposal.experiment is experiment
    assert [target["path"] for target in verified_targets] == [
        "instruction.md",
        "extra.md",
    ]
    assert experiment["task_ids"] == [str(t1), str(t2)]
    assert experiment["affected_task_ids"] == [str(t1)]
    assert experiment["task_drafts"] == {
        str(t1): {"draft_id": str(d1), "expected_revision_id": str(r1)},
        str(t2): {"draft_id": str(d2), "expected_revision_id": str(r2)},
    }
    assert experiment["committed_overlay_id"] is None
    assert experiment["edited_overlay_id"] is None
    assert experiment["commit"] == "immutable tasks"
    diffs_by_path = {d["path"]: d["diff"] for d in experiment["prompt_diffs"]}
    assert set(diffs_by_path) == {f"{t1}/instruction.md", f"{t1}/extra.md"}
    assert "+after" in diffs_by_path[f"{t1}/instruction.md"]
    assert "+extra" in diffs_by_path[f"{t1}/extra.md"]
