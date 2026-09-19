"""`batch_attested` conjunction: every predicate mutated names its reason."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.batch_evidence import (
    BATCH_INVALID_REASONS,
    UNCARRIED_PREDICATES,
    agent_phase_window,
    batch_job_dir,
    inspect_batch_runs,
    tree_digest,
)
from ge_core.harbor.evidence import (
    EvidenceInvalidReason,
    FilesystemEvidence,
    inspect_completed_runs,
)

TASK_DIGEST = "sha256:" + "1" * 64


def _trial(
    root: Path,
    trial_id: UUID,
    *,
    task_digest: str = TASK_DIGEST,
    source: UUID | None = None,
    manifest: bytes = b'{"entries":[]}',
) -> Path:
    trial = root / f"trial-{trial_id.hex[:8]}"
    (trial / "artifacts").mkdir(parents=True)
    (trial / "artifacts" / "manifest.json").write_bytes(manifest)
    payload: dict = {
        "id": str(trial_id),
        "verifier_result": {"rewards": {"reward": 1.0}},
    }
    (trial / "result.json").write_text(json.dumps(payload))
    lock: dict = {"task": {"name": "t", "digest": task_digest}}
    if source is not None:
        lock["source_trial"] = {
            "action": "regrade",
            "type": "local",
            "trial_id": str(source),
            "task": {"name": "t", "digest": task_digest},
        }
    (trial / "lock.json").write_text(json.dumps(lock))
    return trial


def _shim_state(phase_root: Path) -> Path:
    state = phase_root / "evidence" / (".harbor-state-" + "a" * 32)
    state.mkdir(parents=True)
    (state / "hmac.key").write_bytes(b"k")
    (state / "child-exit.json").write_text("{}")
    return state


class Tree:
    """A materialised Batch job dir with one agent trial and its regrade."""

    def __init__(self, tmp_path: Path) -> None:
        self.job_id = uuid4()
        self.agent_trial_id = uuid4()
        self.grader_trial_id = uuid4()
        self.job_dir = tmp_path / str(self.job_id)
        self.agent_out = self.job_dir / "agent" / "jobs" / str(self.job_id)
        self.grader_out = self.job_dir / "grader" / "jobs" / str(self.job_id)
        _trial(self.agent_out, self.agent_trial_id)
        _trial(self.grader_out, self.grader_trial_id, source=self.agent_trial_id)
        (self.agent_out / "result.json").write_text(
            json.dumps({"id": str(self.job_id)})
        )
        (self.grader_out / "result.json").write_text(
            json.dumps({"id": str(self.job_id)})
        )
        _shim_state(self.job_dir / "agent")
        _shim_state(self.job_dir / "grader")
        self.write_handle()

    def write_handle(self, **overrides: object) -> None:
        now = datetime(2026, 8, 28, tzinfo=UTC)

        def record(phase: str) -> PhaseRecord:
            return PhaseRecord(
                job_name=f"projects/p/locations/r/jobs/ge-{self.job_id}-{phase}",
                state="SUCCEEDED",
                harbor_status="succeeded",
                harbor_exit_code=0,
                output_digest=tree_digest(self.job_dir / phase),
                created_at=now,
                ended_at=now,
            )

        handle = GcpBatchHandle(
            job_id=self.job_id,
            project="p",
            region="r",
            bucket="b",
            phase=BatchPhase.GRADER,
            agent=record("agent"),
            grader=record("grader"),
            materialised=True,
            secret_deleted=True,
        )
        handle = handle.model_copy(update=overrides)
        (self.job_dir / "handle.json").write_text(handle.model_dump_json())

    def inspect(self) -> FilesystemEvidence:
        return inspect_batch_runs(
            self.grader_out,
            expected_platform_job_id=self.job_id,
            trial_ids=[self.grader_trial_id],
        )[self.grader_trial_id]


def test_the_whole_conjunction_grants_batch_attested(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    evidence = tree.inspect()
    assert evidence == FilesystemEvidence("batch_attested", None, True)
    assert evidence.receipt_digest == tree_digest(tree.job_dir / "grader")
    assert batch_job_dir(tree.grader_out) == tree.job_dir


async def test_tree_digest_matches_the_layered_store_digest(tmp_path: Path) -> None:
    """What the VM shipped and what the worker re-hashes are the same address."""
    tree = Tree(tmp_path)
    store = LocalFileStorage(tmp_path / "cas")
    stored = await store.put_dir_layered(tree.job_dir / "grader")
    restored = tmp_path / "restored"
    await store.materialise_dir(stored.digest, restored)
    assert tree_digest(restored) == stored.digest


@pytest.mark.parametrize(
    "mutate, reason",
    [
        ("handle_missing", "batch_handle_missing"),
        ("handle_other_job", "batch_handle_missing"),
        ("agent_phase_failed", "batch_phase_not_succeeded"),
        ("harbor_failed_in_grader", "batch_phase_not_succeeded"),
        ("still_in_agent_phase", "batch_phase_not_succeeded"),
        ("agent_tree_tampered", "batch_output_digest_mismatch"),
        ("grader_tree_tampered", "batch_output_digest_mismatch"),
        ("agent_shim_state_missing", "batch_shim_state_missing"),
        ("grader_source_unknown", "batch_source_trial_mismatch"),
        ("grader_no_source", "batch_source_trial_mismatch"),
        ("artifact_manifest_differs", "batch_source_trial_mismatch"),
        ("task_digest_differs", "batch_task_digest_mismatch"),
        ("grader_raised", "batch_grader_incomplete"),
        ("grader_no_verifier_result", "batch_grader_incomplete"),
    ],
)
def test_each_mutated_predicate_names_its_reason(
    tmp_path: Path, mutate: str, reason: EvidenceInvalidReason
) -> None:
    tree = Tree(tmp_path)
    rehash = False
    match mutate:
        case "handle_missing":
            (tree.job_dir / "handle.json").unlink()
        case "handle_other_job":
            tree.write_handle(job_id=uuid4())
        case "agent_phase_failed":
            handle = GcpBatchHandle.model_validate_json(
                (tree.job_dir / "handle.json").read_text()
            )
            tree.write_handle(agent=handle.agent.model_copy(update={"state": "FAILED"}))
        case "harbor_failed_in_grader":
            handle = GcpBatchHandle.model_validate_json(
                (tree.job_dir / "handle.json").read_text()
            )
            assert handle.grader is not None
            tree.write_handle(
                grader=handle.grader.model_copy(update={"harbor_status": "failed"})
            )
        case "still_in_agent_phase":
            tree.write_handle(phase=BatchPhase.AGENT, grader=None)
        case "agent_tree_tampered":
            (tree.agent_out / "extra.txt").write_text("late edit")
        case "grader_tree_tampered":
            (tree.grader_out / "result.json").write_text("{}")
        case "agent_shim_state_missing":
            shutil.rmtree(tree.job_dir / "agent" / "evidence")
            rehash = True
        case "grader_source_unknown":
            shutil.rmtree(tree.grader_out)
            _trial(tree.grader_out, tree.grader_trial_id, source=uuid4())
            (tree.grader_out / "result.json").write_text(
                json.dumps({"id": str(tree.job_id)})
            )
            rehash = True
        case "grader_no_source":
            shutil.rmtree(tree.grader_out)
            _trial(tree.grader_out, tree.grader_trial_id)
            (tree.grader_out / "result.json").write_text(
                json.dumps({"id": str(tree.job_id)})
            )
            rehash = True
        case "artifact_manifest_differs":
            trial = next(tree.grader_out.glob("trial-*"))
            (trial / "artifacts" / "manifest.json").write_bytes(b'{"entries":[1]}')
            rehash = True
        case "grader_raised":
            trial = next(tree.grader_out.glob("trial-*"))
            payload = json.loads((trial / "result.json").read_text())
            payload["exception_info"] = {"exception_type": "RewardFileNotFoundError"}
            (trial / "result.json").write_text(json.dumps(payload))
            rehash = True
        case "grader_no_verifier_result":
            trial = next(tree.grader_out.glob("trial-*"))
            (trial / "result.json").write_text(
                json.dumps({"id": str(tree.grader_trial_id)})
            )
            rehash = True
        case "task_digest_differs":
            shutil.rmtree(tree.agent_out)
            _trial(
                tree.agent_out, tree.agent_trial_id, task_digest="sha256:" + "2" * 64
            )
            (tree.agent_out / "result.json").write_text(
                json.dumps({"id": str(tree.job_id)})
            )
            rehash = True
    if rehash:
        # The VM would have reported digests for exactly these bytes; only the
        # semantic predicate under test is what differs.
        tree.write_handle()
    assert tree.inspect() == FilesystemEvidence("invalid", reason, False)


def test_cancelled_grader_trial_is_absent(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    state = next((tree.job_dir / "grader" / "evidence").glob(".harbor-state-*"))
    (state / f"cancellation-status-{tree.grader_trial_id}.json").write_bytes(
        b'{"authority":"absent","reason":"trial_cancelled"}\n'
    )
    tree.write_handle()
    assert tree.inspect() == FilesystemEvidence("absent", "trial_cancelled", False)


def test_the_local_chain_never_sees_a_batch_tree(tmp_path: Path) -> None:
    """No widening: the local classifier lands a Batch tree on the compatibility
    path rather than on any host_attested branch."""
    tree = Tree(tmp_path)
    local = inspect_completed_runs(
        tree.grader_out,
        expected_platform_job_id=tree.job_id,
        trial_ids=[tree.grader_trial_id],
    )[tree.grader_trial_id]
    assert local.authority == "legacy_unverified"


def test_uncarried_predicates_are_named_with_reasons() -> None:
    assert set(UNCARRIED_PREDICATES) == {
        "_confirms_rotation",
        "_confirms_private_state",
        "_discover_local_state",
    }
    assert set(UNCARRIED_PREDICATES.values()) == {
        "rotation_receipt_not_portable",
        "private_state_not_observed",
        "launch_binding_remote",
    }
    # Uncarried reasons are documentation, never a classification outcome.
    assert not set(UNCARRIED_PREDICATES.values()) & set(BATCH_INVALID_REASONS)


def test_agent_phase_window_comes_from_the_source_trial(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    agent_dir = tree.agent_out / f"trial-{tree.agent_trial_id.hex[:8]}"
    result = json.loads((agent_dir / "result.json").read_text())
    result.update(
        started_at="2026-08-28T22:24:07Z",
        finished_at="2026-08-28T22:38:21Z",
        agent_execution={"started_at": "2026-08-28T22:25:43Z"},
    )
    (agent_dir / "result.json").write_text(json.dumps(result))
    grader_dir = tree.grader_out / f"trial-{tree.grader_trial_id.hex[:8]}"

    assert agent_phase_window(grader_dir) == {
        "started_at": "2026-08-28T22:24:07Z",
        "finished_at": "2026-08-28T22:38:21Z",
        "agent_execution": {"started_at": "2026-08-28T22:25:43Z"},
    }
    # A local tree (no handle.json two levels up) is left alone.
    assert agent_phase_window(agent_dir) is None


class SlicedTree(Tree):
    """445 D6: the same job as a worker now holds it. The VM's trees carry a large
    output file; each is shipped, and `extract_phase_tree` brings back the slice."""

    BIG = b"x" * 4096

    @classmethod
    async def ship(cls, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SlicedTree:
        import ge_core.harbor.batch_evidence as batch_evidence
        from ge_core.batch_scratch import extract_phase_tree

        monkeypatch.setattr(batch_evidence, "INGEST_ARTIFACT_MAX_BYTES", 1024)
        tree = cls(tmp_path / "vm")
        for out in (tree.agent_out, tree.grader_out):
            trial = next(p for p in out.iterdir() if p.is_dir())
            (trial / "artifacts" / "tmp").mkdir()
            (trial / "artifacts" / "tmp" / "apex_final.tar.gz").write_bytes(cls.BIG)
        tree.write_handle()  # the digests the VM reported, big file included
        bucket = LocalFileStorage(tmp_path / "bucket")
        for phase in ("agent", "grader"):
            shipped = await bucket.put_dir_layered(tree.job_dir / phase)
            shutil.rmtree(tree.job_dir / phase)
            await extract_phase_tree(bucket, shipped.digest, tree.job_dir / phase)
        return tree

    def big_files(self) -> list[Path]:
        return list(self.job_dir.rglob("apex_final.tar.gz"))


async def test_a_sliced_tree_is_attested_without_the_large_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker never downloads a trial's large outputs, and every file ingest reads
    is still proven to be the shipped one. Red before: a digest mismatch."""
    tree = await SlicedTree.ship(tmp_path, monkeypatch)

    assert tree.big_files() == []
    assert (tree.grader_out / "result.json").is_file()
    assert next(tree.grader_out.glob("*/artifacts/manifest.json")).is_file()
    assert tree.inspect() == FilesystemEvidence("batch_attested", None, True)


@pytest.mark.parametrize(
    "tamper",
    ["rewrite_a_result", "delete_a_small_file", "add_a_file", "swap_the_receipt"],
)
async def test_a_sliced_tree_that_is_not_the_shipped_one_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    tree = await SlicedTree.ship(tmp_path, monkeypatch)
    trial = next(p for p in tree.grader_out.iterdir() if p.is_dir())
    if tamper == "rewrite_a_result":
        payload = json.loads((trial / "result.json").read_text())
        payload["verifier_result"] = {"rewards": {"reward": 0.0}}
        (trial / "result.json").write_text(json.dumps(payload))
    elif tamper == "delete_a_small_file":
        (trial / "lock.json").unlink()
    elif tamper == "add_a_file":
        (trial / "verifier").mkdir()
        (trial / "verifier" / "reward.json").write_text('{"reward": 1.0}')
    else:
        from ge_core.harbor.batch_evidence import manifest_receipt

        other = manifest_receipt(tree.job_dir / "agent").read_bytes()
        manifest_receipt(tree.job_dir / "grader").write_bytes(other)

    assert tree.inspect().reason == "batch_output_digest_mismatch"
