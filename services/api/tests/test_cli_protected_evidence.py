"""Protected original retention and deterministic safe public projections."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services.cli_evidence_policy import PROJECTION_KEY, numeric_analysis_report
from ge_api.services.cli_run_artifact_storage import store_cli_trial_artifacts
from ge_api.services.cli_run_artifacts import _artifact_digest
from ge_api.services.cli_run_import import (
    CliRunImportConflict,
    _projection_candidate,
    _validate_projection_policy,
)
from ge_api.services.results import _TrialCandidate, _TrialEvidence
from ge_api.services.trial_artifacts import materialise_retained_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import (
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
)


def _private(root):
    path = root / "private-objects"
    path.mkdir(mode=0o700, exist_ok=True)
    return LocalFileStorage(path)


def _source(root):
    job = root / "source"
    trial = job / "trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "verifier").mkdir()
    payload = {
        "id": str(uuid4()),
        "task_name": "task",
        "trial_name": "trial",
        "verifier_result": {"rewards": {"reward": 0.286, "reference secret metric": 9}},
        "agent_info": {"name": "codex"},
    }
    (trial / "result.json").write_text(json.dumps(payload))
    (trial / "lock.json").write_text('{"task": {"digest": "sha256:abc"}}')
    (trial / "agent/trajectory.json").write_text('{"genuine": "agent steps"}')
    (trial / "agent/codex.txt").write_text("genuine agent transcript")
    for path in [
        "verifier/grades_detail.json",
        "verifier/reward-details.json",
        "verifier/judge_raw_response.txt",
        "analysis.json",
        "verifier/test-stdout.txt",
    ]:
        (trial / path).write_text("REFERENCE_DIAGNOSTICS")
    (job / "harbor.log").write_text("REFERENCE_DIAGNOSTICS")
    (job / "result.json").write_text(
        '{"id": "original-job", "private": "REFERENCE_DIAGNOSTICS"}'
    )
    return job, trial


@pytest.mark.parametrize("role", ["real_agent", "analysis"])
async def test_originals_private_public_projection_allowlisted(tmp_path, role):
    job, trial = _source(tmp_path)
    if role == "analysis":
        (trial / "analysis.json").unlink()  # Legacy report exists only at job root.
    originals = {
        path.relative_to(job): path.read_bytes()
        for path in job.rglob("*")
        if path.is_file()
    }
    storage = LocalFileStorage(tmp_path / "objects")
    report = {
        "summary": "REFERENCE_DIAGNOSTICS",
        "checks": {
            "task_specification": {
                "outcome": "pass",
                "explanation": "REFERENCE_DIAGNOSTICS",
            },
            "reward_hacking": {
                "outcome": "pass",
                "explanation": "REFERENCE_DIAGNOSTICS",
            },
            "REFERENCE_DIAGNOSTICS": {"outcome": "pass"},
        },
    }
    (job / "analysis.json").write_text(json.dumps({"results": [report]}))
    originals[Path("analysis.json")] = (job / "analysis.json").read_bytes()
    kwargs = dict(
        projected_job_id=uuid4(),
        trial_name="trial",
        source_job_dir=job,
        source_trial_dir=trial,
        evidence_policy="numeric-grading-v1",
        private_storage=_private(tmp_path),
        evidence_role=role,
        agent_name="codex",
        analysis_report=report,
        source_analysis_report_path=job / "analysis.json",
        expected_analysis_report_digest=digest_bytes(
            (job / "analysis.json").read_bytes()
        ),
        expected_trial_digest=_artifact_digest(
            trial / "result.json", trial / "lock.json"
        ),
        expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
    )
    report_path = job / "analysis.json"
    os.utime(report_path, ns=(0, report_path.stat().st_mtime_ns))
    stored = await store_cli_trial_artifacts(storage, tmp_path / "cache", **kwargs)
    assert stored.private_snapshot_digest != stored.snapshot_digest
    with pytest.raises(FileNotFoundError):
        await storage.get_prefix(stored.private_snapshot_digest, 32 * 1024 * 1024)
    with pytest.raises(FileNotFoundError):
        await storage.get_prefix(
            digest_bytes(b"REFERENCE_DIAGNOSTICS"), 32 * 1024 * 1024
        )
    entries = decode_layer_manifest(
        await _private(tmp_path).get_prefix(
            stored.private_snapshot_digest, 32 * 1024 * 1024
        )
    )

    async def requirements():
        return sum(entry.size or 0 for entry in entries), len(entries)

    private = await materialise_retained_bundle(
        _private(tmp_path),
        stored.private_snapshot_digest,
        tmp_path / "private-cache",
        requirements=requirements,
    )
    assert (
        private / "trial/verifier/grades_detail.json"
    ).read_text() == "REFERENCE_DIAGNOSTICS"
    assert (private / "source-job-result.json").read_bytes() == originals[
        next(path for path in originals if str(path) == "result.json")
    ]
    if role == "analysis":
        assert (private / "source-analysis-report.json").read_bytes() == originals[
            Path("analysis.json")
        ]
    public = stored.output_dir / "trial"
    assert all(
        b"REFERENCE_DIAGNOSTICS" not in path.read_bytes()
        for path in stored.output_dir.rglob("*")
        if path.is_file()
    )
    assert not (stored.output_dir / "harbor.log").exists()
    assert not (public / "lock.json").exists()
    assert (public / "agent/trajectory.json").exists() == (role == "real_agent")
    assert (public / "agent/codex.txt").exists() == (role == "real_agent")
    assert json.loads((public / "verifier/reward.json").read_text()) == {
        "reward": 0.286
    }
    assert "withheld" in (public / "verifier/reward-details.json").read_text()
    assert {
        path.relative_to(job): path.read_bytes()
        for path in job.rglob("*")
        if path.is_file()
    } == originals
    replay = await store_cli_trial_artifacts(storage, tmp_path / "cache", **kwargs)
    assert (replay.private_snapshot_digest, replay.snapshot_digest) == (
        stored.private_snapshot_digest,
        stored.snapshot_digest,
    )


@pytest.mark.parametrize("mutation", ["trial", "job"])
async def test_protected_copy_provenance_checked_before_cas(tmp_path, mutation):
    job, trial = _source(tmp_path)

    class NoWrite(LocalFileStorage):
        async def put_dir_layered(self, *args):
            raise AssertionError("changed source must fail before CAS")

    kwargs = dict(
        expected_trial_digest=_artifact_digest(
            trial / "result.json", trial / "lock.json"
        ),
        expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
    )
    path = trial / "result.json" if mutation == "trial" else job / "result.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="identity changed"):
        await store_cli_trial_artifacts(
            NoWrite(tmp_path / "objects"),
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name="trial",
            source_job_dir=job,
            source_trial_dir=trial,
            evidence_policy="numeric-grading-v1",
            private_storage=_private(tmp_path),
            evidence_role="real_agent",
            agent_name="codex",
            **kwargs,
        )


def test_analysis_db_candidate_and_report_remove_reference_diagnostics():
    result = {
        "id": str(uuid4()),
        "trial_name": "analysis",
        "verifier_result": {"rewards": {"reward": 1}},
        "agent_result": {"answer": "REFERENCE_DIAGNOSTICS"},
        "steps": [{"reference": "REFERENCE_DIAGNOSTICS"}],
    }
    candidate = _TrialCandidate(
        result=result,
        evidence=_TrialEvidence(
            reward_details={"reference": "REFERENCE_DIAGNOSTICS"},
            verifier_stdout="REFERENCE_DIAGNOSTICS",
            agent_final_message="REFERENCE_DIAGNOSTICS",
            agent_record={"reference": "REFERENCE_DIAGNOSTICS"},
        ),
    )
    projected = _projection_candidate(candidate, "numeric-grading-v1", "analysis")
    assert "REFERENCE_DIAGNOSTICS" not in json.dumps(projected.result)
    assert projected.evidence.agent_final_message is None
    assert projected.evidence.agent_record is None
    assert projected.evidence.verifier_stdout is None
    assert projected.evidence.reward_details == {}
    assert _projection_candidate(candidate, "full", "analysis") is candidate
    report = numeric_analysis_report(
        {
            "summary": "REFERENCE_DIAGNOSTICS",
            "checks": {
                "task_specification": {
                    "outcome": "pass",
                    "explanation": "REFERENCE_DIAGNOSTICS",
                },
                "reward_hacking": {
                    "outcome": "pass",
                    "explanation": "REFERENCE_DIAGNOSTICS",
                },
                "unknown key": {"outcome": "pass"},
            },
        }
    )
    assert report["checks"] == {
        "reward_hacking": {"outcome": "pass"},
        "task_specification": {"outcome": "pass"},
    }
    assert "REFERENCE_DIAGNOSTICS" not in json.dumps(report)


def test_policy_replay_fail_closed():
    legacy = SimpleNamespace(harbor_job_config={})
    _validate_projection_policy(legacy, "full", "real_agent")
    with pytest.raises(CliRunImportConflict):
        _validate_projection_policy(legacy, "numeric-grading-v1", "real_agent")
    protected = SimpleNamespace(
        harbor_job_config={
            PROJECTION_KEY: {
                "policy": "numeric-grading-v1",
                "role": "real_agent",
                "private_snapshot_digest": "sha256:private",
                "private_storage_scope": "sha256:scope",
                "public_snapshot_digest": "sha256:public",
            }
        }
    )
    _validate_projection_policy(protected, "numeric-grading-v1", "real_agent")
    legacy = SimpleNamespace(
        harbor_job_config={
            PROJECTION_KEY: {
                k: v
                for k, v in protected.harbor_job_config[PROJECTION_KEY].items()
                if k != "private_storage_scope"
            }
        }
    )
    _validate_projection_policy(legacy, "numeric-grading-v1", "real_agent")
    for policy, role in [("full", "real_agent"), ("numeric-grading-v1", "analysis")]:
        with pytest.raises(CliRunImportConflict):
            _validate_projection_policy(protected, policy, role)


@pytest.mark.parametrize("missing", ["reward_hacking", "task_specification"])
def test_protected_analysis_requires_both_supported_checks(missing):
    checks = {
        "reward_hacking": {"outcome": "pass"},
        "task_specification": {"outcome": "fail"},
    }
    del checks[missing]
    with pytest.raises(ValueError, match="required supported outcomes"):
        numeric_analysis_report({"checks": checks})


@pytest.mark.parametrize(
    "change", ["rich_bytes", "private_digest", "public_digest", "policy", "role"]
)
async def test_protected_replay_digest_drift_refused_before_all_uploads(
    tmp_path, change
):
    job, trial = _source(tmp_path)
    storage = LocalFileStorage(tmp_path / "objects")
    kwargs = dict(
        projected_job_id=uuid4(),
        trial_name="trial",
        source_job_dir=job,
        source_trial_dir=trial,
        evidence_policy="numeric-grading-v1",
        private_storage=_private(tmp_path),
        evidence_role="real_agent",
        agent_name="codex",
        expected_trial_digest=_artifact_digest(
            trial / "result.json", trial / "lock.json"
        ),
        expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
    )
    first = await store_cli_trial_artifacts(storage, tmp_path / "cache", **kwargs)
    expected = {
        "policy": "numeric-grading-v1",
        "role": "real_agent",
        "private_snapshot_digest": first.private_snapshot_digest,
        "private_storage_scope": first.private_storage_scope,
        "public_snapshot_digest": first.snapshot_digest,
    }
    if change == "rich_bytes":
        (trial / "verifier/grades_detail.json").write_text(
            "CHANGED_REFERENCE_DIAGNOSTICS"
        )
    elif change in {"private_digest", "public_digest"}:
        expected[
            "private_snapshot_digest"
            if change == "private_digest"
            else "public_snapshot_digest"
        ] = "sha256:" + "a" * 64
    else:
        expected[change] = "full" if change == "policy" else "analysis"

    class NoWrite(LocalFileStorage):
        writes = 0

        async def put_dir_layered(self, *args):
            self.writes += 1
            raise AssertionError("provenance drift must fail before CAS")

    sink = NoWrite(tmp_path / "objects")
    with pytest.raises(ValueError, match="provenance changed before upload"):
        await store_cli_trial_artifacts(
            sink, tmp_path / "cache", expected_projection=expected, **kwargs
        )
    assert sink.writes == 0


@pytest.mark.parametrize("outcome", ["unknown", "arbitrary", True])
def test_protected_analysis_rejects_unsupported_canonical_outcomes(outcome):
    with pytest.raises(ValueError, match="required supported outcomes"):
        numeric_analysis_report(
            {
                "checks": {
                    "reward_hacking": {"outcome": "pass"},
                    "task_specification": {"outcome": outcome},
                }
            }
        )


@pytest.mark.parametrize(
    "agent_info", [None, [], "codex", 1, {"name": "codex", "model_info": "invalid"}]
)
@pytest.mark.parametrize("role", ["real_agent", "analysis"])
def test_malformed_agent_metadata_normalized_without_changing_full_default(
    agent_info, role
):
    from ge_api.services.cli_run_import import _safe_job_config

    candidate = _TrialCandidate(
        result={
            "agent_info": agent_info,
            "verifier_result": {"rewards": {"reward": 1}},
        },
        evidence=_TrialEvidence(),
    )
    assert _projection_candidate(candidate, "full", role) is candidate
    projected = _projection_candidate(candidate, "numeric-grading-v1", role)
    assert projected.result["agent_info"] == (
        {"name": "codex", "model_info": {}}
        if isinstance(agent_info, dict)
        else {"model_info": {}}
    )
    assert _safe_job_config(candidate.result)["agents"][0]["name"] == (
        "codex" if isinstance(agent_info, dict) else "unknown"
    )


@pytest.mark.parametrize("name", ["codex.v1", "A" * 64, "a_b-c.1"])
async def test_protected_native_transcript_ascii_names_retained(tmp_path, name):
    job, trial = _source(tmp_path)
    (trial / "agent" / f"{name}.txt").write_text("genuine native transcript")
    stored = await store_cli_trial_artifacts(
        LocalFileStorage(tmp_path / "objects"),
        tmp_path / "cache",
        projected_job_id=uuid4(),
        trial_name="trial",
        source_job_dir=job,
        source_trial_dir=trial,
        evidence_policy="numeric-grading-v1",
        private_storage=_private(tmp_path),
        evidence_role="real_agent",
        agent_name=name,
        expected_trial_digest=_artifact_digest(
            trial / "result.json", trial / "lock.json"
        ),
        expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
    )
    assert (
        stored.output_dir / "trial/agent" / f"{name}.txt"
    ).read_text() == "genuine native transcript"


@pytest.mark.parametrize("name", ["../codex", ".", "..", "é", "a/b", "a" * 65, ""])
async def test_protected_transcript_unsafe_names_rejected_before_upload(tmp_path, name):
    job, trial = _source(tmp_path)

    class NoWrite(LocalFileStorage):
        async def put_tree(self, *args, **kwargs):
            pytest.fail("invalid transcript name reached CAS")

    with pytest.raises(ValueError, match="safe explicit agent name"):
        await store_cli_trial_artifacts(
            NoWrite(tmp_path / "objects"),
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name="trial",
            source_job_dir=job,
            source_trial_dir=trial,
            evidence_policy="numeric-grading-v1",
            private_storage=_private(tmp_path),
            evidence_role="real_agent",
            agent_name=name,
            expected_trial_digest=_artifact_digest(
                trial / "result.json", trial / "lock.json"
            ),
            expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
        )


@pytest.mark.parametrize("mutation", ["bytes", "symlink", "missing"])
async def test_legacy_raw_analysis_report_change_rejected_before_any_upload(
    tmp_path, mutation
):
    job, trial = _source(tmp_path)
    report = {
        "checks": {
            "reward_hacking": {"outcome": "pass"},
            "task_specification": {"outcome": "fail"},
        }
    }
    raw_path = job / "analysis.json"
    raw_path.write_text(
        json.dumps({"results": [report], "private": "REFERENCE_DIAGNOSTICS"})
    )
    digest = digest_bytes(raw_path.read_bytes())
    if mutation == "bytes":
        raw_path.write_text("{}")
    else:
        raw_path.unlink()
        if mutation == "symlink":
            raw_path.symlink_to(trial / "result.json")

    class NoWrite(LocalFileStorage):
        async def put_tree(self, *args, **kwargs):
            pytest.fail("changed source report reached CAS")

    with pytest.raises((ValueError, OSError)):
        await store_cli_trial_artifacts(
            NoWrite(tmp_path / "objects"),
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name="trial",
            source_job_dir=job,
            source_trial_dir=trial,
            evidence_policy="numeric-grading-v1",
            private_storage=_private(tmp_path),
            evidence_role="analysis",
            analysis_report=report,
            source_analysis_report_path=raw_path,
            expected_analysis_report_digest=digest,
            expected_trial_digest=_artifact_digest(
                trial / "result.json", trial / "lock.json"
            ),
            expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
        )


def test_service_policy_default_tracks_explicit_inventory_mode():
    from ge_api.services.cli_run_artifacts import DatasetRunInventory
    from ge_api.services.cli_run_import import _resolve_evidence_policy

    ordinary = DatasetRunInventory("example", "run", ())
    explicit = DatasetRunInventory(
        "example", "run", (), existing_publication_evidence=True
    )
    assert _resolve_evidence_policy(ordinary, None) == "full"
    assert _resolve_evidence_policy(explicit, None) == "full"
    assert _resolve_evidence_policy(explicit, "full") == "full"


async def test_explicit_service_inventory_requires_publication_before_queries():
    from ge_api.services.cli_run_artifacts import DatasetRunInventory
    from ge_api.services.cli_run_import import _plan

    inventory = DatasetRunInventory(
        "example", "run", (), existing_publication_evidence=True
    )
    with pytest.raises(CliRunImportConflict, match="pinned publication"):
        await _plan(object(), inventory, evidence_policy="full")


@pytest.mark.parametrize("reward", [{"score": 1}, {"mean_score": 1}])
def test_protected_grade_requires_platform_primary_reward(reward):
    from ge_api.services.cli_evidence_policy import numeric_rewards

    with pytest.raises(ValueError, match="primary reward"):
        numeric_rewards({"verifier_result": {"rewards": reward}})


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "same_instance",
        "same_root",
        "child_root",
        "parent_root",
        "public_permissions",
    ],
)
async def test_existing_storage_retains_originals_and_filtered_projection(
    tmp_path, change
):
    job, trial = _source(tmp_path)
    public = LocalFileStorage(tmp_path / "public")
    private = _private(tmp_path)
    if change == "missing":
        private = None
    elif change == "same_instance":
        private = public
    elif change == "same_root":
        private = LocalFileStorage(tmp_path / "public")
    elif change == "child_root":
        private = LocalFileStorage(tmp_path / "public/private")
    elif change == "parent_root":
        private = LocalFileStorage(tmp_path)
    else:
        (tmp_path / "private-objects").chmod(0o755)
    stored = await store_cli_trial_artifacts(
        public,
        tmp_path / "cache",
        projected_job_id=uuid4(),
        trial_name="trial",
        source_job_dir=job,
        source_trial_dir=trial,
        evidence_policy="numeric-grading-v1",
        private_storage=private,
        evidence_role="real_agent",
        agent_name="codex",
        expected_trial_digest=_artifact_digest(
            trial / "result.json", trial / "lock.json"
        ),
        expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
    )
    assert stored.private_snapshot_digest != stored.snapshot_digest
    assert (
        "REFERENCE_DIAGNOSTICS"
        not in (stored.output_dir / "trial/result.json").read_text()
    )
    assert (
        stored.output_dir / "trial/agent/codex.txt"
    ).read_text() == "genuine agent transcript"
    original_store = public if private is None else private
    entries = decode_layer_manifest(
        await original_store.get_prefix(stored.private_snapshot_digest, 32 * 1024**2)
    )

    async def requirements():
        return sum(entry.size or 0 for entry in entries), len(entries)

    original = await materialise_retained_bundle(
        original_store,
        stored.private_snapshot_digest,
        tmp_path / "original-cache",
        requirements=requirements,
    )
    assert (
        original / "trial/verifier/judge_raw_response.txt"
    ).read_text() == "REFERENCE_DIAGNOSTICS"


@pytest.mark.parametrize("change", ["oversize", "symlink", "fifo"])
async def test_source_job_json_bounded_regular_read_before_upload(
    tmp_path, monkeypatch, change
):
    import ge_api.services.cli_run_artifact_storage as module

    job, trial = _source(tmp_path)
    monkeypatch.setattr(module, "_MAX_LAYER_MANIFEST_BYTES", 1024)
    raw_path = job / "result.json"
    expected = digest_bytes(raw_path.read_bytes())
    if change == "oversize":
        raw_path.write_bytes(b"x" * 1025)
    else:
        raw_path.unlink()
        if change == "symlink":
            raw_path.symlink_to(trial / "result.json")
        else:
            os.mkfifo(raw_path)

    class NoWrite(LocalFileStorage):
        async def put_dir_layered(self, *args):
            pytest.fail("invalid source job reached CAS")

    with pytest.raises((ValueError, OSError)):
        await store_cli_trial_artifacts(
            NoWrite(tmp_path / "objects"),
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name="trial",
            source_job_dir=job,
            source_trial_dir=trial,
            evidence_policy="numeric-grading-v1",
            private_storage=_private(tmp_path),
            evidence_role="real_agent",
            agent_name="codex",
            expected_trial_digest=_artifact_digest(
                trial / "result.json", trial / "lock.json"
            ),
            expected_job_digest=expected,
        )


def test_gcs_existing_bucket_identity_without_network():
    from ge_api.services.cli_evidence_storage import private_storage_scope
    from ge_core.adapters.gcs_storage import GcsStorage

    public, private = object.__new__(GcsStorage), object.__new__(GcsStorage)
    public._bucket = SimpleNamespace(name="public-cas")
    private._bucket = SimpleNamespace(name="public-cas")
    assert private_storage_scope(public, private) == private_storage_scope(public, None)
    private._bucket = SimpleNamespace(name="operator-private")
    assert private_storage_scope(public, private).startswith("sha256:")


def test_private_evidence_configuration_missing_explicit_override_root(tmp_path):
    configured = {"backend": "local"}
    from ge_api.services.cli_evidence_storage import build_private_evidence_storage
    from ge_api.settings import ApiSettings
    from ge_core.config import Settings

    public = LocalFileStorage(tmp_path / "public")
    with pytest.raises(ValueError, match="explicit"):
        build_private_evidence_storage(
            Settings(),
            ApiSettings(protected_evidence_storage=configured, _env_file=None),
            public,
        )


def test_private_evidence_configured_owner_root_remains_separate(tmp_path):
    from ge_api.services.cli_evidence_storage import (
        build_private_evidence_storage,
        private_storage_scope,
    )
    from ge_api.settings import ApiSettings
    from ge_core.config import Settings

    public = LocalFileStorage(tmp_path / "public")
    api = ApiSettings(
        protected_evidence_storage={
            "backend": "local",
            "root": tmp_path / "operator-originals",
        },
        _env_file=None,
    )
    private = build_private_evidence_storage(Settings(), api, public)
    assert private_storage_scope(public, private).startswith("sha256:")
    assert (tmp_path / "operator-originals").stat().st_mode & 0o777 == 0o700


def test_retained_evidence_defaults_to_existing_storage(tmp_path):
    from ge_api.services.cli_evidence_storage import build_private_evidence_storage
    from ge_api.settings import ApiSettings
    from ge_core.config import Settings

    storage = LocalFileStorage(tmp_path / "objects")
    assert (
        build_private_evidence_storage(Settings(), ApiSettings(_env_file=None), storage)
        is storage
    )


async def test_pre_393_analysis_snapshot_replays_without_layout_migration(tmp_path):
    job, trial = _source(tmp_path)
    report = {
        "checks": {
            "reward_hacking": {"outcome": "pass"},
            "task_specification": {"outcome": "fail"},
        }
    }
    report_path = job / "report.json"
    report_path.write_text(json.dumps(report))
    storage, originals = LocalFileStorage(tmp_path / "objects"), _private(tmp_path)
    kwargs = dict(
        projected_job_id=uuid4(),
        trial_name="trial",
        source_job_dir=job,
        source_trial_dir=trial,
        evidence_policy="numeric-grading-v1",
        private_storage=originals,
        evidence_role="analysis",
        analysis_report=report,
        source_analysis_report_path=report_path,
        expected_analysis_report_digest=digest_bytes(report_path.read_bytes()),
        expected_trial_digest=_artifact_digest(
            trial / "result.json", trial / "lock.json"
        ),
        expected_job_digest=digest_bytes((job / "result.json").read_bytes()),
    )
    current = await store_cli_trial_artifacts(storage, tmp_path / "cache", **kwargs)
    entries = decode_layer_manifest(
        await originals.get_prefix(current.private_snapshot_digest, 32 * 1024**2)
    )
    # The actual pre-393 layout omitted this root report and the namespace field.
    legacy_digest = digest_bytes(
        encode_layer_manifest(
            [e for e in entries if e.path != "source-analysis-report.json"]
        )
    )
    expected = {
        "policy": "numeric-grading-v1",
        "role": "analysis",
        "private_snapshot_digest": legacy_digest,
        "public_snapshot_digest": current.snapshot_digest,
    }
    replay = await store_cli_trial_artifacts(
        storage, tmp_path / "cache", **kwargs, expected_projection=expected
    )
    assert replay.private_snapshot_digest == legacy_digest
    assert replay.snapshot_digest == current.snapshot_digest
