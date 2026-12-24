"""`batch_attested` conjunction: every predicate mutated names its reason."""

from __future__ import annotations

import io
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from harbor.models.trial.result import ExceptionInfo, StepResult
from harbor.trial.regrade import RegradeTrial

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor import batch_evidence
from ge_core.harbor.batch_evidence import (
    BATCH_INVALID_REASONS,
    UNCARRIED_PREDICATES,
    agent_phase_window,
    batch_job_dir,
    inspect_batch_runs,
    load_phase_tree,
    read_batch_handle,
    tree_digest,
)
from ge_core.harbor.evidence import (
    EvidenceInvalidReason,
    FilesystemEvidence,
    inspect_completed_runs,
)
from ge_core.task_tree import ManifestPath, StoredTreeCorrupt

TASK_DIGEST = "sha256:" + "1" * 64


def _trial(
    root: Path,
    trial_id: UUID,
    *,
    task_digest: str = TASK_DIGEST,
    source: UUID | None = None,
    source_task_digest: str | None = None,
    manifest: bytes = b'{"entries":[]}',
    steps: tuple[str, ...] = (),
) -> Path:
    """One recorded trial; with *steps*, each step keeps its own artifacts manifest
    and there is none at the top, as Harbor writes a multi-step trial."""
    trial = root / f"trial-{trial_id.hex[:8]}"
    for unit in [trial / "steps" / step for step in steps] or [trial]:
        (unit / "artifacts").mkdir(parents=True)
        (unit / "artifacts" / "manifest.json").write_bytes(manifest)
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
            "task": {"name": "t", "digest": source_task_digest or task_digest},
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

    def inspect(
        self, expected_task_digests: frozenset[str] | None = None
    ) -> FilesystemEvidence:
        """The grader trial's evidence, optionally bound to the job's task versions."""
        return inspect_batch_runs(
            self.grader_out,
            expected_platform_job_id=self.job_id,
            trial_ids=[self.grader_trial_id],
            expected_task_digests=expected_task_digests,
        )[self.grader_trial_id]


def test_the_whole_conjunction_grants_batch_attested(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    evidence = tree.inspect()
    assert evidence == FilesystemEvidence("batch_attested", None, True)
    assert evidence.receipt_digest == tree_digest(tree.job_dir / "grader")
    assert batch_job_dir(tree.grader_out) == tree.job_dir


def _rewardless_batch_tree(tmp_path: Path, kind: str) -> Tree:
    """Build the existing split evidence tree with an empty, completed budget grade."""
    tree = Tree(tmp_path)
    agent = next(tree.agent_out.glob("trial-*/result.json"))
    grader = next(tree.grader_out.glob("trial-*/result.json"))
    finished = "2026-08-28T12:01:00Z"
    agent.write_text(
        json.dumps(
            {
                "id": str(tree.agent_trial_id),
                "finished_at": finished,
                "exception_info": {"exception_type": kind},
                "verifier_result": None,
            }
        )
    )
    grader.write_text(
        json.dumps(
            {
                "id": str(tree.grader_trial_id),
                "finished_at": finished,
                "verifier": {"started_at": "2026-08-28T12:00:00Z"},
                "verifier_result": None,
            }
        )
    )
    tree.write_handle()
    return tree


@pytest.mark.parametrize("budget_error", [True, False])
def test_a_rewardless_batch_grade_needs_a_finished_budget_error(
    tmp_path: Path, budget_error: bool
) -> None:
    """An attested grader that ran may leave a budget attempt's reward empty."""
    kind = "OutputTokenExceededError" if budget_error else "ModelNotFoundError"
    tree = _rewardless_batch_tree(tmp_path, kind)

    expected = (
        FilesystemEvidence("batch_attested", None, True)
        if budget_error
        else FilesystemEvidence("invalid", "batch_grader_incomplete", False)
    )
    assert tree.inspect() == expected


@pytest.mark.parametrize(
    ("mismatch", "reason"),
    [
        ("source", "batch_source_trial_mismatch"),
        ("task", "batch_task_digest_mismatch"),
        ("manifest", "batch_source_trial_mismatch"),
    ],
)
def test_a_rewardless_budget_grade_keeps_its_batch_bindings(
    tmp_path: Path, mismatch: str, reason: EvidenceInvalidReason
) -> None:
    """An otherwise admissible budget zero still requires matching source evidence."""
    tree = _rewardless_batch_tree(tmp_path, "OutputTokenExceededError")
    grader = next(tree.grader_out.glob("trial-*"))
    lock = json.loads((grader / "lock.json").read_text())
    if mismatch == "source":
        lock["source_trial"]["trial_id"] = str(uuid4())
    if mismatch == "task":
        lock["source_trial"]["task"]["digest"] = "sha256:" + "2" * 64
    if mismatch == "manifest":
        (grader / "artifacts" / "manifest.json").write_bytes(b'{"entries":[1]}')
    (grader / "lock.json").write_text(json.dumps(lock))
    tree.write_handle()

    assert tree.inspect() == FilesystemEvidence("invalid", reason, False)


def _error(kind: str, occurred_at: datetime) -> ExceptionInfo:
    """An exception as Harbor records it on a trial."""
    return ExceptionInfo(
        exception_type=kind,
        exception_message="",
        exception_traceback="",
        occurred_at=occurred_at,
    )


def grade_after_agent_error(
    tree: Tree,
    kind: str,
    rewards: dict[str, float],
    *,
    own_error: str | None = None,
    own_error_at: int = 5,
    timed: bool = True,
    fields: dict | None = None,
) -> None:
    """Write both records of a run whose agent raised *kind*: the grader's holds that
    error as Harbor's regrade copies it, or its own error at minute *own_error_at*."""
    raised, verified, finished = (
        datetime(2026, 8, 28, 12, minute, tzinfo=UTC) for minute in (0, 4, 5)
    )
    agent_error = _error(kind, raised)
    regrade = object.__new__(RegradeTrial)
    regrade.config = SimpleNamespace(override_error_policy={})
    grader_error = (
        _error(own_error, raised.replace(minute=own_error_at))
        if own_error is not None
        else regrade._source_agent_exception(
            StepResult(step_name="", exception_info=agent_error)
        )
    )
    assert grader_error is not None
    shared = {"finished_at": finished.isoformat(), **(fields or {})}
    for output, trial_id, error, graded in (
        (tree.agent_out, tree.agent_trial_id, agent_error, {}),
        (
            tree.grader_out,
            tree.grader_trial_id,
            grader_error,
            {
                "verifier": {"started_at": verified.isoformat()},
                "verifier_result": {"rewards": rewards},
                "reward_valid": bool(rewards) and grader_error.policy.has_valid_reward,
            },
        ),
    ):
        info = error.model_dump(mode="json")
        if not timed:
            del info["occurred_at"]
        path = next(output.glob("trial-*/result.json"))
        path.write_text(
            json.dumps(
                {"id": str(trial_id), "exception_info": info, **shared, **graded}
            )
        )
    tree.write_handle()


@pytest.mark.parametrize(
    "error",
    [
        {"own_error": "RewardFileNotFoundError"},
        {"own_error": "VerifierTimeoutError"},
        {"own_error": "AgentTimeoutError"},
        {"own_error": "VerifierTimeoutError", "own_error_at": 0},
        {"timed": False},
    ],
    ids=[
        "no-reward-file",
        "verifier-timeout",
        "same-type-later",
        "other-type-same-time",
        "neither-timed",
    ],
)
def test_a_grader_error_not_proved_to_be_the_agents_stays_incomplete(
    tmp_path: Path, error: dict
) -> None:
    """A timed-out agent never excuses a grader that raised: only the same type at the
    same recorded time is the agent's own error, and two missing times are no match."""
    tree = Tree(tmp_path)
    grade_after_agent_error(tree, "AgentTimeoutError", {"reward": 0.84}, **error)

    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_grader_incomplete", False
    )


@pytest.mark.parametrize(
    ("kind", "rewards"),
    [
        ("AgentTimeoutError", {"reward": 0.84}),
        ("ContextWindowExceededError", {"reward": 0.84}),
        ("OutputTokenExceededError", {"reward": 0.84}),
        ("NonZeroAgentExitCodeError", {"reward": 0.84}),
        ("AgentTimeoutError", {}),
        ("OutputTokenExceededError", {}),
    ],
)
def test_a_grade_beside_the_agents_copied_error_is_attested(
    tmp_path: Path, kind: str, rewards: dict[str, float]
) -> None:
    """STA-1564: since 0.28 Harbor's regrade copies the agent's error onto a grade that
    finished, which says nothing about the grader; scoring decides if it counts."""
    tree = Tree(tmp_path)
    grade_after_agent_error(tree, kind, rewards)

    assert tree.inspect() == FilesystemEvidence("batch_attested", None, True)


def test_an_uncounted_agent_error_with_no_reward_stays_incomplete(
    tmp_path: Path,
) -> None:
    """Only an exhausted budget scores 0 without a reward, so a copied non-zero exit
    beside an empty result is still no grade."""
    tree = Tree(tmp_path)
    grade_after_agent_error(tree, "NonZeroAgentExitCodeError", {})

    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_grader_incomplete", False
    )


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


def _other_version_tree(tmp_path: Path) -> Tree:
    """A regrade whose grader ran task version 3 of an agent run on version 1."""
    tree = Tree(tmp_path)
    shutil.rmtree(tree.grader_out)
    _trial(
        tree.grader_out,
        tree.grader_trial_id,
        task_digest="sha256:" + "3" * 64,
        source=tree.agent_trial_id,
        source_task_digest=TASK_DIGEST,
    )
    (tree.grader_out / "result.json").write_text(json.dumps({"id": str(tree.job_id)}))
    tree.write_handle()
    return tree


def test_a_regrade_against_the_jobs_other_task_version_is_attested(
    tmp_path: Path,
) -> None:
    """The grader may run another version when the job configured that version."""
    tree = _other_version_tree(tmp_path)
    expected = frozenset({"sha256:" + "3" * 64})
    assert tree.inspect(expected) == FilesystemEvidence("batch_attested", None, True)


def test_a_grader_task_the_job_did_not_configure_is_refused(tmp_path: Path) -> None:
    """Security review: the grader's task is bound to the job's own task versions."""
    tree = _other_version_tree(tmp_path)
    assert tree.inspect(frozenset({TASK_DIGEST})) == FilesystemEvidence(
        "invalid", "batch_task_digest_mismatch", False
    )


def test_a_malformed_grader_digest_is_refused_not_raised(tmp_path: Path) -> None:
    """Review: a list digest in a corrupt lock.json is unhashable; set membership
    must classify the trial, not abort the whole job's ingest."""
    tree = _other_version_tree(tmp_path)
    trial = next(tree.grader_out.glob("trial-*"))
    lock = json.loads((trial / "lock.json").read_text())
    lock["task"]["digest"] = ["sha256:" + "3" * 64]
    (trial / "lock.json").write_text(json.dumps(lock))
    tree.write_handle()
    assert tree.inspect(frozenset({"sha256:" + "3" * 64})) == FilesystemEvidence(
        "invalid", "batch_task_digest_mismatch", False
    )


def test_without_the_jobs_task_versions_the_grader_must_match_the_agent(
    tmp_path: Path,
) -> None:
    """A caller that cannot name the job's versions keeps the same-version rule."""
    tree = _other_version_tree(tmp_path)
    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_task_digest_mismatch", False
    )


def _multi_step_tree(tmp_path: Path, grader_manifest: bytes) -> Tree:
    """A Tree whose agent and grader trials are multi-step (manifests per step)."""
    tree = Tree(tmp_path)
    for out, trial_id, source in (
        (tree.agent_out, tree.agent_trial_id, None),
        (tree.grader_out, tree.grader_trial_id, tree.agent_trial_id),
    ):
        shutil.rmtree(out)
        _trial(
            out,
            trial_id,
            source=source,
            steps=("security", "validator"),
            manifest=grader_manifest if source else b'{"entries":[]}',
        )
        (out / "result.json").write_text(json.dumps({"id": str(tree.job_id)}))
    tree.write_handle()
    return tree


def test_a_multi_step_regrade_compares_every_step_manifest(tmp_path: Path) -> None:
    """Harbor records a multi-step trial's manifests per step, none at the top."""
    tree = _multi_step_tree(tmp_path, b'{"entries":[]}')
    assert tree.inspect() == FilesystemEvidence("batch_attested", None, True)


def test_a_multi_step_regrade_with_a_changed_step_manifest_is_refused(
    tmp_path: Path,
) -> None:
    """A step whose recorded artifacts differ was not regraded from the source."""
    tree = _multi_step_tree(tmp_path, b'{"entries":[1]}')
    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_source_trial_mismatch", False
    )


def test_a_change_in_only_a_later_step_manifest_is_refused(tmp_path: Path) -> None:
    """Review: the first step matches and only the validator's manifest differs."""
    tree = _multi_step_tree(tmp_path, b'{"entries":[]}')
    trial = next(tree.grader_out.glob("trial-*"))
    (trial / "steps" / "validator" / "artifacts" / "manifest.json").write_bytes(
        b'{"entries":[1]}'
    )
    tree.write_handle()
    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_source_trial_mismatch", False
    )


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


def _regrade_only(tmp_path: Path, trial_result: dict | None = None) -> Tree:
    """A regrade-only job as `_submit_grading_only` writes it (job 6337fb22): the agent
    record holds only the source digest, and no agent phase ran under this job."""
    tree = Tree(tmp_path)
    if trial_result is not None:
        trial = tree.grader_out / f"trial-{tree.grader_trial_id.hex[:8]}"
        record = {"id": str(tree.grader_trial_id), **trial_result}
        (trial / "result.json").write_text(json.dumps(record))
    tree.write_handle(
        regrade_source_job_id=uuid4(),
        agent=PhaseRecord(output_digest="sha256:" + "9" * 64),
    )
    shutil.rmtree(tree.job_dir / "agent")
    return tree


def test_a_regrade_only_job_carries_its_grader_evidence(tmp_path: Path) -> None:
    """The grader phase proves out, so its per-criterion sidecars are readable."""
    assert _regrade_only(tmp_path).inspect() == FilesystemEvidence(
        "invalid", "batch_regrade_agent_elsewhere", True
    )


def test_a_rewardless_regrade_can_read_its_verifier_sidecars(tmp_path: Path) -> None:
    """Allow failure checks on the new grade when the mounted agent hit a limit."""
    finished = "2026-08-28T12:01:00Z"
    tree = _regrade_only(
        tmp_path,
        {
            "finished_at": finished,
            "verifier": {"started_at": "2026-08-28T12:00:00Z"},
            "verifier_result": None,
        },
    )
    handle = read_batch_handle(tree.job_dir)
    assert handle is not None and handle.regrade_source_job_id is not None
    source_output = tree.job_dir / "agent" / "jobs" / str(handle.regrade_source_job_id)
    source = _trial(source_output, tree.agent_trial_id)
    (source / "result.json").write_text(
        json.dumps(
            {
                "id": str(tree.agent_trial_id),
                "finished_at": finished,
                "exception_info": {"exception_type": "ContextLengthExceededError"},
            }
        )
    )

    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_regrade_agent_elsewhere", True
    )


@pytest.mark.parametrize(
    ("rewards", "own_error", "readable"),
    [
        ({"reward": 0.84}, None, True),
        ({}, None, True),
        ({"reward": 0.84}, "VerifierTimeoutError", False),
        ({}, "AgentTimeoutError", False),
    ],
)
def test_a_regrade_of_a_timed_out_agent_reads_its_sidecars_unless_it_raised(
    tmp_path: Path, rewards: dict[str, float], own_error: str | None, readable: bool
) -> None:
    """Retry grading mounts the source job's agent phase, whose error Harbor copies onto
    the new grade: its criteria are read, but not those of a grader that raised."""
    tree = Tree(tmp_path)
    grade_after_agent_error(tree, "AgentTimeoutError", rewards, own_error=own_error)
    source_job_id = uuid4()
    tree.write_handle(
        regrade_source_job_id=source_job_id,
        agent=PhaseRecord(output_digest="sha256:" + "9" * 64),
    )
    tree.agent_out.rename(tree.agent_out.parent / str(source_job_id))

    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_regrade_agent_elsewhere", readable
    )


@pytest.mark.parametrize("regrade", [False, True], ids=["split", "retry-grading"])
def test_an_inspection_lists_each_phase_folder_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, regrade: bool
) -> None:
    """A listing reads every trial's record, so listing the agent folder again for each
    trial made 40 trials cost 1,880 reads where main made 200 (STA-1564)."""
    tree = Tree(tmp_path)
    grade_after_agent_error(tree, "AgentTimeoutError", {"reward": 0.84})
    agent_out = tree.agent_out
    if regrade:
        source_job_id = uuid4()
        agent_out = tree.agent_out.rename(tree.agent_out.parent / str(source_job_id))
        tree.write_handle(regrade_source_job_id=source_job_id)
    else:
        tree.write_handle()
    listed: list[Path] = []
    trial_dirs = batch_evidence._trial_dirs

    def listing(job_output: Path) -> dict[UUID, Path]:
        """Record the folder, then list it."""
        listed.append(job_output)
        return trial_dirs(job_output)

    monkeypatch.setattr(batch_evidence, "_trial_dirs", listing)

    assert tree.inspect().sidecars_allowed
    assert listed == [agent_out, tree.grader_out]


def test_a_regrade_trial_that_never_graded_reads_no_sidecars(tmp_path: Path) -> None:
    """Codex, PR 1299: the phase succeeds while a trial raises (job 8228b53f), and that
    trial's partial files are not a grade."""
    tree = _regrade_only(
        tmp_path,
        {
            "exception_info": {"exception_type": "RewardFileNotFoundError"},
            "verifier_result": None,
        },
    )

    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_regrade_agent_elsewhere", False
    )


def test_a_regrade_only_job_whose_grader_failed_stays_refused(tmp_path: Path) -> None:
    """Only the agent phase is excused: a failed grader phase proves nothing."""
    tree = _regrade_only(tmp_path)
    handle = read_batch_handle(tree.job_dir)
    assert handle is not None and handle.grader is not None
    failed = handle.grader.model_copy(update={"state": "FAILED"})
    (tree.job_dir / "handle.json").write_text(
        handle.model_copy(update={"grader": failed}).model_dump_json()
    )

    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_phase_not_succeeded", False
    )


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


class ShippedTree(Tree):
    """SN-U11: the same job as the worker reads it. Each phase is shipped to the
    bucket with a large output file, and ingest reads the manifests, not a copy."""

    BIG = b"x" * 4096

    @classmethod
    async def ship(
        cls, tmp_path: Path, *, delete_big_output: bool = False
    ) -> tuple[ShippedTree, LocalFileStorage, ManifestPath]:
        """Ship both phases to a local bucket; the job's grader tree from it."""
        tree = cls(tmp_path / "vm")
        for out in (tree.agent_out, tree.grader_out):
            trial = next(p for p in out.iterdir() if p.is_dir())
            (trial / "artifacts" / "tmp").mkdir()
            (trial / "artifacts" / "tmp" / "apex_final.tar.gz").write_bytes(cls.BIG)
        tree.write_handle()  # the digests the VM reported, big file included
        bucket = LocalFileStorage(tmp_path / "bucket")
        phases = []
        for phase in BatchPhase:
            shipped = await bucket.put_dir_layered(tree.job_dir / phase.value)
            phases.append((phase, bucket, shipped.digest))
        if delete_big_output:
            from ge_core.layer_manifest import digest_bytes

            await bucket.delete(digest_bytes(cls.BIG))
        handle = (tree.job_dir / "handle.json").read_text()
        root = (await load_phase_tree(tree.job_id, phases, handle)).root
        return (
            tree,
            bucket,
            root / str(tree.job_id) / "grader" / "jobs" / str(tree.job_id),
        )

    def inspect_stored(self, output: ManifestPath) -> FilesystemEvidence:
        """The grader trial's evidence, read from the stored phase tree."""
        return inspect_batch_runs(
            output,
            expected_platform_job_id=self.job_id,
            trial_ids=[self.grader_trial_id],
        )[self.grader_trial_id]


async def test_a_shipped_tree_is_attested_without_fetching_large_outputs(
    tmp_path: Path,
) -> None:
    """The worker never fetches an unopened trial output from storage, and every
    file ingest reads is still proven to be the shipped one."""
    tree, _, output = await ShippedTree.ship(tmp_path, delete_big_output=True)
    trial = next(path for path in output.iterdir() if path.is_dir())

    assert (trial / "artifacts" / "tmp" / "apex_final.tar.gz").exists()
    assert json.loads((output / "result.json").read_text())["id"] == str(tree.job_id)
    assert tree.inspect_stored(output) == FilesystemEvidence(
        "batch_attested", None, True
    )
    assert batch_job_dir(output) == output.tree.root / str(tree.job_id)


async def test_a_large_stored_team_ledger_keeps_checkout_failure() -> None:
    """A modeled large ledger reaches the checkout classifier via Batch ingest."""
    from ge_core.harbor.attempt_outcome import collect_team_checkout_failure
    from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest

    row = b'{"event":"verify_checkout_failed","error":"checkout failed"}\n'
    entry = LayerEntry(
        path="jobs/trial/sandbox-ledger.jsonl",
        digest=digest_bytes(row),
        size=64 * 1024 * 1024 + 1,
    )
    manifest = encode_layer_manifest([entry])
    manifest_digest = digest_bytes(manifest)

    class Store:
        """Model a large manifest entry while serving a short ledger stream."""

        opened = False

        async def get_prefix(self, digest: str, size: int) -> bytes:
            """Return the modeled phase manifest."""
            return manifest[:size]

        def open_reader(self, digest: str, *, expected_size: int) -> io.BytesIO:
            """Expose the checkout row and record the attempted object open."""
            self.opened = True
            return io.BytesIO(row)

    store = Store()
    job_id = uuid4()
    phases = [(BatchPhase.AGENT, store, manifest_digest)]
    tree = await load_phase_tree(job_id, phases, "{}")  # type: ignore[arg-type]
    trial = tree.root / str(job_id) / "agent" / "jobs" / "trial"

    assert collect_team_checkout_failure(trial) == "checkout failed"
    assert store.opened


async def test_a_stored_file_over_the_old_cap_is_read_whole() -> None:
    """A mocked stored file over 64 MiB is returned whole by Batch ingest."""
    from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest

    payload = b'{"steps": []}' + b" " * (64 * 1024 * 1024)
    entry = LayerEntry(
        path="jobs/trial/agent/trajectory.json",
        digest=digest_bytes(payload),
        size=len(payload),
    )
    manifest = encode_layer_manifest([entry])
    manifest_digest = digest_bytes(manifest)

    class Store:
        """Serve the mocked phase manifest and the whole stored file."""

        async def get_prefix(self, digest: str, size: int) -> bytes:
            """Return the phase manifest."""
            return manifest[:size]

        def open_reader(self, digest: str, *, expected_size: int) -> io.BytesIO:
            """Return the stored file a whole read asks for."""
            return io.BytesIO(payload)

    job_id = uuid4()
    phases = [(BatchPhase.AGENT, Store(), manifest_digest)]
    tree = await load_phase_tree(job_id, phases, "{}")  # type: ignore[arg-type]
    stored = (
        tree.root
        / str(job_id)
        / "agent"
        / "jobs"
        / "trial"
        / "agent"
        / "trajectory.json"
    )

    assert stored.read_bytes() == payload


async def test_phase_tree_keeps_large_artifact_manifest_and_skips_outputs() -> None:
    """A >8 MiB artifacts manifest stays readable while unopened outputs never fetch."""
    from manifest_rows import convention_row

    from ge_core.harbor.regrade_policy import collection_failed
    from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest

    manifest_rows = json.dumps([convention_row()]).encode() + b" " * (8 * 1024 * 1024)
    manifest_entry = LayerEntry(
        path="jobs/job/trial/artifacts/manifest.json",
        digest=digest_bytes(manifest_rows),
        size=len(manifest_rows),
    )
    big_digest = "sha256:" + "b" * 64
    big_output = LayerEntry(
        path="jobs/job/trial/artifacts/tmp/apex_final.tar.gz",
        digest=big_digest,
        size=1_400_000_000,
    )
    phase_manifest = encode_layer_manifest([manifest_entry, big_output])
    phase_digest = digest_bytes(phase_manifest)

    class Store:
        """Record every digest opened while serving the modeled artifact manifest."""

        def __init__(self) -> None:
            """Initialize the set of fetched file digests."""
            self.opened: list[str] = []

        async def get_prefix(self, digest: str, size: int) -> bytes:
            """Return the phase manifest prefix."""
            return phase_manifest[:size]

        def open_reader(self, digest: str, *, expected_size: int) -> io.BytesIO:
            """Serve the artifact manifest and record file reads."""
            self.opened.append(digest)
            assert digest == manifest_entry.digest
            return io.BytesIO(manifest_rows)

    store = Store()
    job_id = uuid4()
    tree = await load_phase_tree(
        job_id,
        [(BatchPhase.AGENT, store, phase_digest)],  # type: ignore[list-item]
        "{}",
    )
    trial = tree.root / str(job_id) / "agent" / "jobs" / "job" / "trial"

    assert (trial / "artifacts" / "manifest.json").is_file()
    assert (trial / "artifacts" / "tmp" / "apex_final.tar.gz").is_file()
    assert collection_failed(trial) is False
    assert big_digest not in store.opened


async def test_split_grading_refuses_artifact_manifest_over_64_mib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Split grading refuses identical artifact manifests over 64 MiB."""
    from dataclasses import replace
    from typing import Any

    from ge_core.harbor import batch_evidence
    from ge_core.layer_manifest import (
        decode_layer_manifest,
        digest_bytes,
        encode_layer_manifest,
    )

    tree, bucket, _ = await ShippedTree.ship(tmp_path)
    prefix = b'[{"source":"/logs/artifacts","destination":"artifacts","status":"ok"}]'
    cap = 64 * 1024 * 1024
    total_size = cap + 1
    big_digest = "sha256:" + "c" * 64
    reads: list[int] = []

    class _OverCapStream(io.RawIOBase):
        """Serve a valid manifest prefix followed by trailing spaces."""

        def __init__(self) -> None:
            """Start streaming from byte zero."""
            self._pos = 0

        def readable(self) -> bool:
            """Report this stream as readable."""
            return True

        def readinto(self, buffer: Any) -> int:
            """Fill *buffer* with prefix bytes then trailing spaces."""
            remaining = total_size - self._pos
            if remaining <= 0:
                return 0
            n = min(len(buffer), remaining)
            out = bytearray(b" " * n)
            if self._pos < len(prefix):
                take = min(n, len(prefix) - self._pos)
                out[:take] = prefix[self._pos : self._pos + take]
            buffer[:n] = out
            self._pos += n
            reads[-1] += n
            return n

    class _ProxyStore:
        """Delegate normal blobs to *bucket* and stream the oversized manifest."""

        def __init__(self, manifests: dict[str, bytes]) -> None:
            """Store synthesized phase manifests beside *bucket*."""
            self._manifests = manifests

        async def get_prefix(self, digest: str, size: int) -> bytes:
            """Return synthesized phase manifest bytes or delegate to *bucket*."""
            if digest in self._manifests:
                return self._manifests[digest][:size]
            return await bucket.get_prefix(digest, size)

        def open_reader(self, digest: str, *, expected_size: int) -> Any:
            """Stream the oversized manifest or delegate small files to *bucket*."""
            if digest == big_digest:
                reads.append(0)
                return _OverCapStream()
            return bucket.open_reader(digest, expected_size=expected_size)

    handle = tree_handle(tree)
    manifests: dict[str, bytes] = {}
    phase_digests: dict[BatchPhase, str] = {}
    for phase, record in (
        (BatchPhase.AGENT, handle.agent),
        (BatchPhase.GRADER, handle.grader),
    ):
        assert record is not None and record.output_digest is not None
        raw = await bucket.get_prefix(record.output_digest, 1024 * 1024)
        entries = [
            replace(e, digest=big_digest, size=total_size)
            if e.path.endswith("/artifacts/manifest.json")
            else e
            for e in decode_layer_manifest(raw)
        ]
        encoded = encode_layer_manifest(entries)
        digest = digest_bytes(encoded)
        manifests[digest] = encoded
        phase_digests[phase] = digest

    assert handle.agent is not None and handle.grader is not None
    updated = handle.model_copy(
        update={
            "agent": handle.agent.model_copy(
                update={"output_digest": phase_digests[BatchPhase.AGENT]}
            ),
            "grader": handle.grader.model_copy(
                update={"output_digest": phase_digests[BatchPhase.GRADER]}
            ),
        }
    )
    store = _ProxyStore(manifests)
    phases = [(phase, store, phase_digests[phase]) for phase in BatchPhase]
    stored = await load_phase_tree(
        tree.job_id,
        phases,  # type: ignore[arg-type]
        updated.model_dump_json(),
    )
    output = stored.root / str(tree.job_id) / "grader" / "jobs" / str(tree.job_id)

    assert tree.inspect_stored(output) == FilesystemEvidence(
        "invalid", "batch_source_trial_mismatch", False
    )
    assert reads == []

    local_tree = Tree(tmp_path / "local")
    manifest_len = len(b'{"entries":[]}')
    monkeypatch.setattr(batch_evidence, "MAX_INGEST_JSON_BYTES", manifest_len)
    assert local_tree.inspect() == FilesystemEvidence("batch_attested", None, True)
    monkeypatch.setattr(batch_evidence, "MAX_INGEST_JSON_BYTES", manifest_len - 1)
    assert local_tree.inspect() == FilesystemEvidence(
        "invalid", "batch_source_trial_mismatch", False
    )


async def test_a_manifest_the_handle_does_not_name_is_refused(
    tmp_path: Path,
) -> None:
    """A phase tree whose manifest is not the digest the VM reported is never
    attested, so a swapped or stale tree cannot grant a score."""
    tree, _, _ = await ShippedTree.ship(tmp_path)
    tree.write_handle(
        grader=tree_handle(tree).grader.model_copy(
            update={"output_digest": "sha256:" + "0" * 64}
        )
    )
    bucket = LocalFileStorage(tmp_path / "bucket")
    phases = [
        (phase, bucket, digest)
        for phase, digest in (
            (BatchPhase.AGENT, tree_handle(tree).agent.output_digest),
            (BatchPhase.GRADER, tree_digest(tree.job_dir / "grader")),
        )
    ]
    handle = (tree.job_dir / "handle.json").read_text()
    stored = await load_phase_tree(tree.job_id, phases, handle)
    job_dir = stored.root / str(tree.job_id)

    evidence = tree.inspect_stored(job_dir / "grader" / "jobs" / str(tree.job_id))

    assert evidence.reason == "batch_output_digest_mismatch"


async def test_a_corrupt_stored_file_aborts_ingest_rather_than_reading_as_missing(
    tmp_path: Path,
) -> None:
    """Disk extraction failed the whole collect on a corrupt object; a read from
    the bucket must too, never fall back to "unreadable"."""
    tree, bucket, output = await ShippedTree.ship(tmp_path)
    trial = next(path for path in output.iterdir() if path.is_dir())
    entry = output.tree.entry((trial / "lock.json").as_posix())
    assert entry is not None and entry.digest is not None
    blob = bucket._path_for(entry.digest)
    blob.chmod(0o644)
    blob.write_bytes(b"x" * (entry.size or 0))

    with pytest.raises(StoredTreeCorrupt):
        tree.inspect_stored(output)


def tree_handle(tree: Tree) -> GcpBatchHandle:
    """The handle the fixture wrote beside its phase trees."""
    return GcpBatchHandle.model_validate_json(
        (tree.job_dir / "handle.json").read_text()
    )


class InPlaceTree:
    """A job graded in place: one agent phase whose own trial carries the verifier;
    *settled*, a split job whose agent phase recorded no agent output and ended it."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        result: dict | None = None,
        settled: bool = False,
        extra_files: dict[str, bytes] | None = None,
    ) -> None:
        """Write an attested agent-phase trial tree and its handle on disk."""
        self.job_id = uuid4()
        self.trial_id = uuid4()
        self.job_dir = tmp_path / str(self.job_id)
        self.agent_out = self.job_dir / "agent" / "jobs" / str(self.job_id)
        trial = _trial(self.agent_out, self.trial_id)
        if result is not None:
            (trial / "result.json").write_text(
                json.dumps({"id": str(self.trial_id), **result})
            )
        for relative, content in (extra_files or {}).items():
            target = trial / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (self.agent_out / "result.json").write_text(
            json.dumps({"id": str(self.job_id)})
        )
        _shim_state(self.job_dir / "agent")
        now = datetime(2026, 10, 12, tzinfo=UTC)
        handle = GcpBatchHandle(
            job_id=self.job_id,
            project="p",
            region="r",
            bucket="b",
            phase=BatchPhase.AGENT,
            agent=PhaseRecord(
                job_name=f"projects/p/locations/r/jobs/ge-{self.job_id}-agent",
                state="SUCCEEDED",
                harbor_status="succeeded",
                harbor_exit_code=0,
                output_digest=tree_digest(self.job_dir / "agent"),
                created_at=now,
                ended_at=now,
            ),
            materialised=True,
            secret_deleted=True,
            graded_in_place=not settled,
            settled_at_agent=settled,
        )
        (self.job_dir / "handle.json").write_text(handle.model_dump_json())

    def inspect(self) -> FilesystemEvidence:
        return inspect_batch_runs(
            self.agent_out,
            expected_platform_job_id=self.job_id,
            trial_ids=[self.trial_id],
        )[self.trial_id]


def test_a_job_graded_in_place_is_attested_from_its_agent_tree(tmp_path: Path) -> None:
    """Its one phase both ran and graded the trial, so that tree is the evidence."""
    tree = InPlaceTree(tmp_path)
    assert batch_job_dir(tree.agent_out) == tree.job_dir
    evidence = tree.inspect()
    assert evidence == FilesystemEvidence("batch_attested", None, True)
    assert evidence.receipt_digest == tree_digest(tree.job_dir / "agent")


@pytest.mark.parametrize(
    "result",
    [
        {
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": {"rewards": {"reward": 0.5}},
        },
        {"exception_info": {"exception_type": "AgentTimeoutError"}},
        {},
    ],
    ids=["graded-timeout", "ungraded-timeout", "no-verifier-result"],
)
def test_an_in_place_trial_is_attested_and_its_outcome_left_to_scoring(
    tmp_path: Path, result: dict
) -> None:
    """Its one record carries the agent's errors too, as a local trial does, so the
    tree is attested and attempt_outcome decides what an agent timeout scores."""
    tree = InPlaceTree(tmp_path, result=result)
    assert tree.inspect() == FilesystemEvidence("batch_attested", None, True)


def test_a_job_settled_at_its_agent_phase_is_attested_from_that_tree(
    tmp_path: Path,
) -> None:
    """No grader ran, so the agent record, which carries Harbor's build exception, is
    the job's evidence, as for a job graded in place."""
    built = {"exception_info": {"exception_type": "TaskImageBuildError"}}
    tree = InPlaceTree(tmp_path, result={**built, "agent_result": None}, settled=True)
    evidence = tree.inspect()
    assert evidence == FilesystemEvidence("batch_attested", None, True)
    assert evidence.receipt_digest == tree_digest(tree.job_dir / "agent")


@pytest.mark.parametrize(
    ("result", "extra_files"),
    [
        (
            {"agent_result": None, "verifier_result": {"rewards": {"reward": 1.0}}},
            None,
        ),
        (
            {
                "agent_result": None,
                "step_results": [
                    {"step_name": "judge", "verifier_result": {"rewards": {"score": 1}}}
                ],
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            {"verifier/reward.json": b'{"reward": 1.0}'},
        ),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            {"verifier/reward.txt": b"1\n"},
        ),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            {"verifier/reward-details.json": b'{"criteria": []}'},
        ),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            {"verifier/grade_details.json": b'{"verifier_results": []}'},
        ),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            {"steps/s1/verifier/reward.json": b'{"reward": 1.0}'},
        ),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            {"verifier/reward-errors.json": b'{"reward": {"kind": "aggregate"}}'},
        ),
        (
            {
                "agent_result": {"n_input_tokens": 10},
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "step_results": [
                    {"step_name": "s1", "agent_result": {"n_input_tokens": 5}}
                ],
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "verifier": {"started_at": "2026-11-18T22:41:00Z"},
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "step_results": [
                    {
                        "step_name": "judge",
                        "verifier": {"started_at": "2026-11-18T22:41:00Z"},
                    }
                ],
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "verifier_result": {"rewards": {"reward": 1.0}},
                "step_results": [
                    {
                        "step_name": "solve",
                        "agent_result": None,
                        "exception_info": {"exception_type": "TaskImageBuildError"},
                    }
                ],
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [
                    {
                        "step_name": "solve",
                        "agent_result": None,
                        "verifier_result": {"rewards": {"score": 1.0}},
                        "exception_info": {"exception_type": "TaskImageBuildError"},
                    }
                ],
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [
                    {
                        "step_name": "solve",
                        "agent_result": None,
                        "exception_info": {"exception_type": "TaskImageBuildError"},
                    }
                ],
            },
            {"verifier/reward.json": b'{"reward": 1.0}'},
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [
                    {
                        "step_name": "solve",
                        "agent_result": {"n_input_tokens": 5},
                        "exception_info": {"exception_type": "TaskImageBuildError"},
                    }
                ],
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [
                    {
                        "step_name": "solve",
                        "agent_result": None,
                        "verifier": {"started_at": "2026-11-18T22:41:00Z"},
                        "exception_info": {"exception_type": "AgentTimeoutError"},
                    }
                ],
            },
            None,
        ),
        ({"agent_result": None}, None),
        ({"agent_result": None, "exception_info": {}}, None),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_message": "docker build failed"},
            },
            None,
        ),
        ({"agent_result": None, "exception_info": {"exception_type": None}}, None),
        (
            {
                "agent_result": None,
                "exception_info": {"exception_type": "   "},
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [{"step_name": "solve", "exception_info": {}}],
            },
            None,
        ),
        (
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [
                    {
                        "step_name": "solve",
                        "exception_info": {"exception_type": "	 "},
                    }
                ],
            },
            None,
        ),
    ],
    ids=[
        "forged-top-reward",
        "forged-step-reward",
        "forged-reward-json",
        "forged-reward-txt",
        "forged-reward-details",
        "forged-grade-details",
        "forged-step-reward-file",
        "forged-reward-errors",
        "recorded-agent-output",
        "recorded-step-agent-output",
        "forged-timeout-verifier-started",
        "forged-step-timeout-verifier-started",
        "step-exception-top-reward",
        "step-exception-step-reward",
        "step-exception-reward-file",
        "step-exception-recorded-output",
        "step-exception-started-verifier",
        "missing-exception",
        "empty-exception-mapping",
        "exception-mapping-without-type",
        "null-exception-type",
        "blank-exception-type",
        "step-empty-exception-mapping",
        "step-blank-exception-type",
    ],
)
def test_settled_at_agent_rejects_rewards_files_or_recorded_output(
    tmp_path: Path, result: dict, extra_files: dict[str, bytes] | None
) -> None:
    """Settled-at-agent jobs never attest rewards, output, or started verifiers."""
    tree = InPlaceTree(tmp_path, result=result, settled=True, extra_files=extra_files)
    assert tree.inspect() == FilesystemEvidence(
        "invalid", "batch_grader_incomplete", False
    )


def test_settled_at_agent_accepts_multistep_failure_without_output(
    tmp_path: Path,
) -> None:
    """A settled multi-step trial whose exception sits only on a step is attested."""
    tree = InPlaceTree(
        tmp_path,
        result={
            "agent_result": None,
            "exception_info": None,
            "step_results": [
                {
                    "step_name": "solve",
                    "agent_result": None,
                    "exception_info": {"exception_type": "TaskImageBuildError"},
                }
            ],
        },
        settled=True,
    )
    assert tree.inspect() == FilesystemEvidence("batch_attested", None, True)


def test_settled_at_agent_keeps_genuine_timeout_without_verifier_start(
    tmp_path: Path,
) -> None:
    """A genuine no-output agent timeout without a started verifier stays attested."""
    tree = InPlaceTree(
        tmp_path,
        result={
            "agent_result": None,
            "agent_execution": {"finished_at": "2026-11-18T22:41:00Z"},
            "exception_info": {"exception_type": "AgentTimeoutError"},
        },
        settled=True,
    )
    assert tree.inspect() == FilesystemEvidence("batch_attested", None, True)


def test_a_two_phase_jobs_agent_tree_is_not_its_result(tmp_path: Path) -> None:
    """Only the grading phase's tree is a job's result: here, the grader's."""
    tree = Tree(tmp_path)
    evidence = inspect_batch_runs(
        tree.agent_out,
        expected_platform_job_id=tree.job_id,
        trial_ids=[tree.agent_trial_id],
    )[tree.agent_trial_id]
    assert evidence == FilesystemEvidence("invalid", "batch_handle_missing", False)


@pytest.mark.parametrize("verifier_result", [{}, {"rewards": None}, {"rewards": {}}])
def test_a_regrade_with_an_empty_result_did_not_finish(verifier_result) -> None:
    """Review, PR 1299: an empty result is no grade, so no criterion rows follow it."""
    from ge_core.harbor.batch_evidence import _finished_grade

    assert not _finished_grade({"verifier_result": verifier_result})
    assert _finished_grade({"verifier_result": {"rewards": {"reward": 0.0}}})
