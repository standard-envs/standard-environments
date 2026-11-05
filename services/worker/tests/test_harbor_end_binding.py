"""R10a: END observations bind verifier bytes through post-scrub ingest."""

from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import _read_trial_results
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"


class _CountingOps(harbor_evidence._RealOps):  # noqa: SLF001 - private test seam
    def __init__(self) -> None:
        super().__init__()
        self.reads: Counter[str] = Counter()
        self.lstats: Counter[str] = Counter()

    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        self.reads[path.name] += 1
        return path.read_bytes()

    def lstat(self, path: Path) -> os.stat_result:
        self.lstats[path.name] += 1
        return path.lstat()

    def provider_session_state(self, session_id: str) -> str:
        del session_id
        return "absent"


class _CountingObservation(dict[str, object]):
    def __init__(self, value: dict[str, object], counts: Counter[str]) -> None:
        super().__init__(value)
        self._counts = counts

    def get(self, key: str, default=None):
        if key == "trial_id":
            self._counts["observation_lookup_steps"] += 1
        return super().get(key, default)


def _stage_multi_trial_reference(
    tmp_path: Path, trial_count: int = 4
) -> tuple[Path, list[UUID]]:
    capture = tmp_path / "capture"
    shutil.copytree(FIXTURE, capture)
    [captured_trial_result] = capture.glob("*/result.json")
    shutil.rmtree(captured_trial_result.parent)
    [source_trial_result] = FIXTURE.glob("*/result.json")
    trial_ids = [UUID(int=index + 1) for index in range(trial_count)]
    for index, trial_id in enumerate(trial_ids):
        trial_name = f"batch-trial-{index}"
        trial_dir = capture / trial_name
        shutil.copytree(source_trial_result.parent, trial_dir)
        trial_result = json.loads((trial_dir / "result.json").read_text())
        trial_result["id"] = str(trial_id)
        trial_result["trial_name"] = trial_name
        (trial_dir / "result.json").write_text(json.dumps(trial_result))

    harbor_result = json.loads((capture / "result.json").read_text())
    destination = tmp_path / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    output_identity = output.stat()
    staged = stage_reference_run(
        capture=capture,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=UUID(int=100),
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=UUID(int=200),
        ),
        hmac_key=bytes(range(32)),
    )
    return staged.output_dir, trial_ids


def test_r10a_multi_trial_reader_parses_and_indexes_end_observation_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One shared journal read plus one index insertion serves every trial."""
    trial_count = 4
    output_dir, _ = _stage_multi_trial_reference(tmp_path, trial_count)

    ops = _CountingOps()
    counts: Counter[str] = Counter()
    original_read = harbor_evidence._ObservationRotationCore._read_reference_object  # noqa: SLF001

    def counting_read(core, path: Path):
        value = original_read(core, path)
        if path.name == "end-observation.json" and value is not None:
            counts["journal_parses"] += 1
            observations = value.get("observations")
            assert isinstance(observations, list)
            value = dict(value)
            value["observations"] = [
                _CountingObservation(observation, counts)
                for observation in observations
                if isinstance(observation, dict)
            ]
        return value

    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)
    monkeypatch.setattr(
        harbor_evidence._ObservationRotationCore,  # noqa: SLF001
        "_read_reference_object",
        counting_read,
    )

    batch = _read_trial_results(output_dir, expected_platform_job_id=UUID(int=100))

    assert len(batch.candidates) == trial_count
    assert batch.unreadable == 0
    assert {candidate.evidence.reason for candidate in batch.candidates} == {
        "verifier_isolation_unproven"
    }
    assert {
        "shared_reads": {
            name: ops.reads[name]
            for name in (
                "reference-envelope.json",
                "run-binding.json",
                "end-observation.json",
                "hmac.key",
            )
        },
        "journal_parses": counts["journal_parses"],
        "observation_lookup_steps": counts["observation_lookup_steps"],
    } == {
        "shared_reads": {
            "reference-envelope.json": 1,
            "run-binding.json": 1,
            "end-observation.json": 1,
            "hmac.key": 1,
        },
        "journal_parses": 1,
        "observation_lookup_steps": trial_count,
    }


def test_r13_resource_refusal_precedes_job_receipt_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir, trial_ids = _stage_multi_trial_reference(tmp_path, trial_count=2)
    state = output_dir.parent / "platform-state"
    resource_trial, receipt_trial = trial_ids
    (state / f"isolation-status-{resource_trial}.json").write_bytes(
        b'{"authority":"invalid","reason":"verifier_resource_bounds_exceeded"}\n'
    )
    receipt = state / "receipt.json"
    receipt.write_bytes(b"conflicting-canonical-receipt\n")
    os.chmod(receipt, 0o600)

    ops = _CountingOps()
    receipt_calls = 0
    original_reconcile = harbor_evidence._ObservationRotationCore._reconcile_receipt  # noqa: SLF001

    def counting_reconcile(core, *args, **kwargs):
        nonlocal receipt_calls
        receipt_calls += 1
        return original_reconcile(core, *args, **kwargs)

    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)
    monkeypatch.setattr(
        harbor_evidence._ObservationRotationCore,  # noqa: SLF001
        "_reconcile_receipt",
        counting_reconcile,
    )

    classified = harbor_evidence.reconcile_completed_runs(
        output_dir,
        expected_platform_job_id=UUID(int=100),
        expected_harbor_job_id=UUID(
            json.loads((output_dir / "result.json").read_text())["id"]
        ),
        trial_ids=trial_ids,
    )

    assert classified[resource_trial] == harbor_evidence.FilesystemEvidence(
        "invalid", "verifier_resource_bounds_exceeded", False
    )
    assert classified[receipt_trial] == harbor_evidence.FilesystemEvidence(
        "invalid", "receipt_bytes_conflict", False
    )
    assert receipt_calls == 1
    assert sum(ops.reads[name] for name in harbor_evidence._ARTIFACT_NAMES) == 0  # noqa: SLF001
    assert receipt.read_bytes() == b"conflicting-canonical-receipt\n"


def test_r13_resource_refusal_skips_only_its_artifacts_with_valid_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir, trial_ids = _stage_multi_trial_reference(tmp_path, trial_count=2)
    state = output_dir.parent / "platform-state"
    resource_trial, receipt_trial = trial_ids
    (state / f"isolation-status-{resource_trial}.json").write_bytes(
        b'{"authority":"invalid","reason":"verifier_resource_bounds_exceeded"}\n'
    )

    class _PathCountingOps(_CountingOps):
        def __init__(self) -> None:
            super().__init__()
            self.read_paths: list[Path] = []

        def read_bytes(self, path: Path) -> bytes:
            self.read_paths.append(path)
            return super().read_bytes(path)

    ops = _PathCountingOps()
    receipt_calls = 0
    original_reconcile = harbor_evidence._ObservationRotationCore._reconcile_receipt  # noqa: SLF001

    def counting_reconcile(core, *args, **kwargs):
        nonlocal receipt_calls
        receipt_calls += 1
        return original_reconcile(core, *args, **kwargs)

    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)
    monkeypatch.setattr(
        harbor_evidence._ObservationRotationCore,  # noqa: SLF001
        "_reconcile_receipt",
        counting_reconcile,
    )

    classified = harbor_evidence.reconcile_completed_runs(
        output_dir,
        expected_platform_job_id=UUID(int=100),
        expected_harbor_job_id=UUID(
            json.loads((output_dir / "result.json").read_text())["id"]
        ),
        trial_ids=trial_ids,
    )

    assert classified[resource_trial].reason == "verifier_resource_bounds_exceeded"
    # The sibling is untampered and R4b activated it: one refused scope does not
    # take the batch down with it, which is the point of the assertion.
    assert classified[receipt_trial] == harbor_evidence.FilesystemEvidence(
        "host_attested", None, True
    )
    assert receipt_calls == 1
    resource_artifacts = [
        path
        for path in ops.read_paths
        if "batch-trial-0" in path.parts
        and path.name in harbor_evidence._ARTIFACT_NAMES  # noqa: SLF001
    ]
    receipt_artifacts = [
        path
        for path in ops.read_paths
        if "batch-trial-1" in path.parts
        and path.name in harbor_evidence._ARTIFACT_NAMES  # noqa: SLF001
    ]
    assert resource_artifacts == []
    assert receipt_artifacts


@pytest.mark.parametrize("conflicting", [False, True], ids=["duplicate", "conflict"])
def test_r10a_duplicate_observation_ids_fail_closed_for_the_batch(
    tmp_path: Path, conflicting: bool
) -> None:
    output_dir, trial_ids = _stage_multi_trial_reference(tmp_path)
    journal_path = output_dir.parent / "platform-state/end-observation.json"
    journal = json.loads(journal_path.read_text())
    duplicate = dict(journal["observations"][0])
    if conflicting:
        duplicate["trial_name"] = "conflicting-trial-name"
    journal["observations"].append(duplicate)
    journal_path.write_text(json.dumps(journal))

    batch = _read_trial_results(output_dir, expected_platform_job_id=UUID(int=100))

    assert len(batch.candidates) == len(trial_ids)
    assert batch.unreadable == 0
    assert {
        (candidate.evidence.authority, candidate.evidence.reason)
        for candidate in batch.candidates
    } == {("invalid", "observation_failed")}
    assert all(
        candidate.evidence.reward_details is None
        and candidate.evidence.reward_errors is None
        for candidate in batch.candidates
    )


def _same_inode_rewrite(path: Path) -> None:
    before = path.stat()
    payload = path.read_bytes()
    offset = payload.index(b"reasoning")
    replacement = b"Reasoning"
    with path.open("r+b") as artifact:
        artifact.seek(offset)
        artifact.write(replacement)
        artifact.flush()
        os.fsync(artifact.fileno())
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
    )


def _replace_file(path: Path) -> None:
    before = path.stat()
    replacement = path.with_name("replacement.json")
    replacement.write_bytes(path.read_bytes())
    os.replace(replacement, path)
    after = path.stat()
    assert (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)


def _substitute_symlink(path: Path) -> None:
    target = path.with_name("symlink-target.json")
    target.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(target.name)
    assert path.is_symlink()


def _scrub_credential(path: Path) -> None:
    before = path.stat()
    payload = path.read_bytes()
    original = b"sk-test-credential"
    scrubbed = b"[REDACTED]xxxxxxxx"
    assert len(original) == len(scrubbed)
    assert original in payload
    with path.open("r+b") as artifact:
        artifact.seek(payload.index(original))
        artifact.write(scrubbed)
        artifact.flush()
        os.fsync(artifact.fileno())
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
    )
    assert original not in path.read_bytes()
    assert scrubbed in path.read_bytes()


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        pytest.param(_same_inode_rewrite, "artifact_hmac_mismatch", id="same-inode"),
        pytest.param(_replace_file, "artifact_identity_mismatch", id="replacement"),
        pytest.param(_substitute_symlink, "artifact_identity_mismatch", id="symlink"),
        pytest.param(
            _scrub_credential, "artifact_hmac_mismatch", id="credential-scrub"
        ),
    ],
)
async def test_r10a_end_observation_rejects_post_end_artifact_mutation(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation,
    expected_reason: str,
) -> None:
    """The worker caller persists exact invalid authority and aggregate-only rows."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - isolate the R10 mutation
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    capture = tmp_path / "capture"
    shutil.copytree(FIXTURE, capture)
    if mutation is _scrub_credential:
        [captured_details_path] = capture.glob("*/verifier/reward-details.json")
        captured_details = json.loads(captured_details_path.read_text())
        captured_details["quality"][0]["criteria"][0]["reasoning"] = (
            "sk-test-credential"
        )
        captured_details_path.write_text(json.dumps(captured_details))
    harbor_result = json.loads((capture / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((capture / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )

    destination = tmp_path / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    output_identity = output.stat()
    staged = stage_reference_run(
        capture=capture,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    [trial_result_path] = staged.output_dir.glob("*/result.json")
    artifact = trial_result_path.parent / "verifier/reward-details.json"
    assert artifact.is_file()
    mutation(artifact)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-terminal"
    job.output_dir = str(staged.output_dir)
    await session.flush()

    runner = LocalHarborRunner(tmp_path / "runner-work")
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(),
    )

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert outcome.ingested.quarantined == ()
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    )
    assert {
        "authority": {
            key: value
            for key, value in trial.harbor_payload.items()
            # Ingest stamps each record's Harbor commit; the rest is authority.
            if key.startswith("_ge_") and key != HARBOR_COMMIT_KEY
        },
        "criteria": [row.criterion_id for row in criteria],
        "rewards": {(row.dimension, row.value) for row in rewards},
    } == {
        "authority": {
            AUTHORITY_KEY: "invalid",
            AUTHORITY_REASON_KEY: expected_reason,
        },
        "criteria": [],
        "rewards": {("quality", 0.25), ("real_zero", 0.0)},
    }


@pytest.mark.parametrize(
    "drift", ["before_plan", "during_copy", "positive_usage", "unknown_usage"]
)
async def test_admin_host_typed_call_binding_covers_actual_attested_reader(
    tmp_path, monkeypatch, drift
):
    from types import SimpleNamespace

    import ge_api.services.cli_run_artifact_storage as snapshots
    from ge_api.services.cli_run_artifacts import _validate_completed_grade
    from ge_api.services.cli_run_import import (
        CliRunImportConflict,
        _validate_typed_call_source,
    )
    from ge_core.adapters.local_storage import LocalFileStorage

    capture = tmp_path / "capture"
    shutil.copytree(FIXTURE, capture)
    path = next(capture.glob("*/result.json"))
    result = json.loads(path.read_text())
    result["agent_result"] = {
        "n_input_tokens": 0,
        "n_output_tokens": 0,
        "n_cache_tokens": 0,
    }
    if drift == "positive_usage":
        result["agent_result"]["n_input_tokens"] = 1
    elif drift == "unknown_usage":
        result["agent_result"] = {}
    result["agent_execution"] = {"finished_at": result["finished_at"]}
    result["verifier_result"]["rewards"]["reward"] = 1.0
    path.write_text(json.dumps(result))
    agent = path.parent / "agent"
    agent.mkdir(exist_ok=True)
    (agent / "trajectory.json").write_text(
        '{"steps":[{"source":"agent","model_name":"model"}]}'
    )
    output = tmp_path / "reference/output"
    output.mkdir(parents=True)
    identity = output.stat()
    job = json.loads((capture / "result.json").read_text())
    platform = uuid4()
    staged = stage_reference_run(
        capture=capture,
        destination=output.parent,
        binding=ReferenceRunBinding(
            platform_job_id=platform,
            harbor_job_id=UUID(job["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    monkeypatch.setattr(
        harbor_evidence._RealOps, "provider_session_state", lambda *args: "absent"
    )
    candidate = _read_trial_results(
        staged.output_dir,
        expected_platform_job_id=platform,
        expected_harbor_job_id=UUID(job["id"]),
    ).candidates[0]
    assert candidate.evidence.authority == "host_attested"
    assert candidate.evidence.agent_model_calls == 1
    _validate_completed_grade(candidate)
    trial = candidate.result_path.parent
    artifact = SimpleNamespace(trial_candidate=candidate, source_trial_dir=trial)
    if drift in {"positive_usage", "unknown_usage"}:
        original_result = candidate.result_path.read_bytes()
        (trial / "agent/trajectory.json").unlink()
        assert _validate_typed_call_source(artifact) is None
        _validate_completed_grade(candidate)
        assert candidate.result_path.read_bytes() == original_result
        return
    expected_digest = _validate_typed_call_source(artifact)
    assert expected_digest == candidate.evidence.agent_model_calls_digest
    writes = []
    storage = LocalFileStorage(tmp_path / "objects")

    async def unexpected_write(*args, **kwargs):
        writes.append(args)
        raise AssertionError("no source drift may reach storage")

    monkeypatch.setattr(storage, "put_dir_layered", unexpected_write)
    if drift == "before_plan":
        (trial / "agent/trajectory.json").write_text('{"steps":[]}')
        with pytest.raises(
            CliRunImportConflict, match="typed model-call evidence changed"
        ):
            _validate_typed_call_source(artifact)
        # END attests verifier artifacts; it does not silently add ATIF trust.
        fresh = _read_trial_results(
            staged.output_dir,
            expected_platform_job_id=platform,
            expected_harbor_job_id=UUID(job["id"]),
        ).candidates[0]
        assert fresh.evidence.authority == "host_attested"
        assert fresh.evidence.agent_model_calls == 0
    else:
        original_copy = snapshots._copy_regular_tree

        def changing_copy(source, target, budget):
            original_copy(source, target, budget)
            (target / "agent/trajectory.json").write_text('{"steps":[]}')

        monkeypatch.setattr(snapshots, "_copy_regular_tree", changing_copy)
        with pytest.raises(
            ValueError, match="typed model-call evidence changed during copy"
        ):
            await snapshots.store_cli_trial_artifacts(
                storage,
                tmp_path / "cache",
                projected_job_id=uuid4(),
                trial_name=trial.name,
                source_job_dir=staged.output_dir,
                source_trial_dir=trial,
                expected_trajectory_digest=expected_digest,
            )
    assert writes == []
