"""Retained Batch call proof uses the agent phase, never the grader ATIF."""

import hashlib
import importlib.util
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services import cli_run_artifact_storage as storage_module
from ge_api.services.cli_run_artifact_storage import store_cli_trial_artifacts
from ge_api.services.cli_run_artifacts import (
    _artifact_digest,
    _validate_completed_grade,
)
from ge_api.services.cli_run_import import (
    CliRunImportConflict,
    _admin_projection_candidate,
    _batch_pre_upload_validation,
    _validate_batch_call_sources,
    _validate_typed_call_source,
)
from ge_api.services.results import _read_trial_results
from ge_core.adapters.local_storage import LocalFileStorage


def _batch_artifact(tmp_path):
    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location("batch_fixture", fixture_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = module.Tree(tmp_path)
    source = next(tree.agent_out.glob("trial-*"))
    grader = next(tree.grader_out.glob("trial-*"))
    payload = json.loads((source / "result.json").read_text())
    payload.update(
        finished_at="2026-09-15T12:00:00Z",
        agent_result={"n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0},
        agent_execution={"finished_at": "2026-09-15T11:59:59Z"},
    )
    (source / "result.json").write_text(json.dumps(payload))
    payload = json.loads((grader / "result.json").read_text())
    payload["finished_at"] = "2026-09-15T12:00:00Z"
    (grader / "result.json").write_text(json.dumps(payload))
    trajectory = source / "agent/trajectory.json"
    trajectory.parent.mkdir()
    trajectory.write_text(
        json.dumps(
            {"steps": [{"source": "agent", "model_name": "google/gemini-flash"}]}
        )
    )
    # Deliberately different: this cannot replace the attested agent proof.
    (grader / "agent").mkdir()
    (grader / "agent/trajectory.json").write_text('{"steps":[]}')
    tree.write_handle()
    candidate = _read_trial_results(
        tree.grader_out, expected_platform_job_id=tree.job_id
    ).candidates[0]
    assert candidate.evidence.authority == "batch_attested"
    assert candidate.evidence.agent_model_calls == 1
    return (
        tree,
        trajectory,
        SimpleNamespace(trial_candidate=candidate, source_trial_dir=grader),
    )


def _mutate(tree, trajectory, mutation):
    if mutation == "deleted":
        trajectory.unlink()
    elif mutation == "changed":
        trajectory.write_text('{"steps":[]}')
    elif mutation == "phase":
        (tree.job_dir / "agent/unexpected.txt").write_text("changed phase")
    elif mutation == "handle":
        (tree.job_dir / "agent/unexpected.txt").write_text("changed phase")
        tree.write_handle()  # Rehashing an altered phase is not the original proof.


def test_unchanged_batch_uses_original_agent_phase(tmp_path):
    _, _, artifact = _batch_artifact(tmp_path)
    _validate_completed_grade(
        _admin_projection_candidate(
            artifact.trial_candidate, "numeric-grading-v1", "analysis"
        )
    )
    assert _validate_typed_call_source(artifact) is None
    _batch_pre_upload_validation(artifact)()


@pytest.mark.parametrize("mutation", ["deleted", "changed", "phase", "handle"])
def test_batch_source_drift_rejected_before_apply(tmp_path, mutation):
    tree, trajectory, artifact = _batch_artifact(tmp_path)
    _mutate(tree, trajectory, mutation)
    with pytest.raises(CliRunImportConflict, match="Batch model-call evidence changed"):
        _validate_typed_call_source(artifact)


@pytest.mark.parametrize("policy", ["full", "numeric-grading-v1"])
@pytest.mark.parametrize("mutation", ["deleted", "changed", "phase", "handle"])
async def test_batch_source_drift_during_copy_uploads_nothing(
    tmp_path, monkeypatch, policy, mutation
):
    tree, trajectory, artifact = _batch_artifact(tmp_path / "source")
    report = {
        "checks": {
            "reward_hacking": {"outcome": "pass"},
            "task_specification": {"outcome": "pass"},
        }
    }
    report_path = tmp_path / "analysis.json"
    report_path.write_text(json.dumps(report))
    public = LocalFileStorage(tmp_path / "public")
    private = LocalFileStorage(tmp_path / "private")
    uploads = []

    async def forbidden_upload(root):
        uploads.append(root)
        raise AssertionError("must refuse before any CAS write")

    monkeypatch.setattr(public, "put_dir_layered", forbidden_upload)
    monkeypatch.setattr(private, "put_dir_layered", forbidden_upload)
    original_copy = storage_module._copy_regular_tree

    def changed_copy(source, destination, budget):
        original_copy(source, destination, budget)
        if source == artifact.source_trial_dir:
            _mutate(tree, trajectory, mutation)

    monkeypatch.setattr(storage_module, "_copy_regular_tree", changed_copy)
    with pytest.raises(CliRunImportConflict, match="Batch model-call evidence changed"):
        await store_cli_trial_artifacts(
            public,
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name=artifact.source_trial_dir.name,
            source_job_dir=tree.grader_out,
            source_trial_dir=artifact.source_trial_dir,
            evidence_policy=policy,
            evidence_role="analysis",
            private_storage=private,
            analysis_report={
                "checks": {
                    "reward_hacking": {"outcome": "pass"},
                    "task_specification": {"outcome": "pass"},
                }
            },
            expected_trial_digest=_artifact_digest(
                artifact.source_trial_dir / "result.json",
                artifact.source_trial_dir / "lock.json",
            ),
            expected_job_digest="sha256:"
            + hashlib.sha256(
                (tree.grader_out / "result.json").read_bytes()
            ).hexdigest(),
            source_analysis_report_path=report_path,
            expected_analysis_report_digest="sha256:"
            + hashlib.sha256(report_path.read_bytes()).hexdigest(),
            before_upload=_batch_pre_upload_validation(artifact),
        )
    assert uploads == []


@pytest.mark.parametrize("usage, accepted", [(0, False), (1, True), (None, True)])
def test_zero_batch_calls_do_not_add_new_revalidation(tmp_path, usage, accepted):
    tree, trajectory, artifact = _batch_artifact(tmp_path)
    source_result = trajectory.parent.parent / "result.json"
    payload = json.loads(source_result.read_text())
    payload["agent_result"] = (
        {}
        if usage is None
        else {"n_input_tokens": usage, "n_cache_tokens": 0, "n_output_tokens": usage}
    )
    source_result.write_text(json.dumps(payload))
    trajectory.write_text('{"steps":[]}')
    tree.write_handle()
    candidate = _read_trial_results(
        tree.grader_out, expected_platform_job_id=tree.job_id
    ).candidates[0]
    assert candidate.evidence.authority == "batch_attested"
    assert candidate.evidence.agent_model_calls == 0
    artifact.trial_candidate = candidate
    projected = _admin_projection_candidate(candidate, "full", "analysis")
    if accepted:
        _validate_completed_grade(projected)
    else:
        with pytest.raises(ValueError, match="failed attempt"):
            _validate_completed_grade(projected)
    trajectory.unlink()
    assert _validate_typed_call_source(artifact) is None
    assert _batch_pre_upload_validation(artifact) is None


@pytest.mark.parametrize("usage, binds", [(0, True), (1, False), (None, False)])
def test_optional_batch_calls_bind_only_when_rescuing_usage(tmp_path, usage, binds):
    tree, trajectory, artifact = _batch_artifact(tmp_path)
    source_result = trajectory.parent.parent / "result.json"
    payload = json.loads(source_result.read_text())
    payload["agent_result"] = (
        {}
        if usage is None
        else {"n_input_tokens": usage, "n_cache_tokens": 0, "n_output_tokens": usage}
    )
    source_result.write_text(json.dumps(payload))
    tree.write_handle()
    artifact.trial_candidate = _read_trial_results(
        tree.grader_out, expected_platform_job_id=tree.job_id
    ).candidates[0]
    assert artifact.trial_candidate.evidence.authority == "batch_attested"
    _validate_completed_grade(
        _admin_projection_candidate(artifact.trial_candidate, "full", "analysis")
    )
    original_result = source_result.read_bytes()
    trajectory.unlink()
    if binds:
        with pytest.raises(
            CliRunImportConflict, match="Batch model-call evidence changed"
        ):
            _validate_typed_call_source(artifact)
        assert _batch_pre_upload_validation(artifact) is not None
    else:
        assert _validate_typed_call_source(artifact) is None
        assert _batch_pre_upload_validation(artifact) is None
    assert source_result.read_bytes() == original_result


@pytest.mark.parametrize("changed_file", ["result.json", "lock.json"])
async def test_full_batch_copied_lock_drift_refuses_before_upload(
    tmp_path, monkeypatch, changed_file
):
    tree, _, artifact = _batch_artifact(tmp_path / "source")
    store = LocalFileStorage(tmp_path / "public")
    writes = []

    async def forbidden(*args):
        writes.append(True)
        raise AssertionError("no CAS expected")

    monkeypatch.setattr(store, "put_dir_layered", forbidden)
    original = storage_module._copy_regular_tree

    def drift(source, destination, budget):
        original(source, destination, budget)
        if source == artifact.source_trial_dir:
            (destination / changed_file).write_text('{"changed":true}')

    monkeypatch.setattr(storage_module, "_copy_regular_tree", drift)
    with pytest.raises(ValueError, match="typed-call trial identity changed"):
        await store_cli_trial_artifacts(
            store,
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name=artifact.source_trial_dir.name,
            source_job_dir=tree.grader_out,
            source_trial_dir=artifact.source_trial_dir,
            expected_trial_digest=_artifact_digest(
                artifact.source_trial_dir / "result.json",
                artifact.source_trial_dir / "lock.json",
            ),
            before_upload=_batch_pre_upload_validation(artifact),
        )
    assert writes == []


def _shared_batch_artifacts(tmp_path):
    tree, trajectory, first = _batch_artifact(tmp_path)
    for _ in range(2):
        aid, gid = uuid4(), uuid4()
        source = tree.agent_out / ("trial-" + aid.hex[:8])
        grader = tree.grader_out / ("trial-" + gid.hex[:8])
        shutil.copytree(trajectory.parent.parent, source)
        shutil.copytree(first.source_trial_dir, grader)
        for directory, identity in [(source, aid), (grader, gid)]:
            payload = json.loads((directory / "result.json").read_text())
            payload["id"] = str(identity)
            (directory / "result.json").write_text(json.dumps(payload))
        lock = json.loads((grader / "lock.json").read_text())
        lock["source_trial"]["trial_id"] = str(aid)
        (grader / "lock.json").write_text(json.dumps(lock))
    tree.write_handle()
    candidates = _read_trial_results(tree.grader_out).candidates
    assert len(candidates) == 3
    assert all(c.evidence.authority == "batch_attested" for c in candidates)
    return tree, [
        SimpleNamespace(trial_candidate=c, source_trial_dir=c.result_path.parent)
        for c in candidates
    ]


def test_shared_batch_group_hashes_each_phase_once(tmp_path, monkeypatch):
    from ge_core.harbor import batch_evidence

    _, artifacts = _shared_batch_artifacts(tmp_path)
    original = batch_evidence.tree_digest
    calls = []

    def counted(root):
        calls.append(root)
        return original(root)

    monkeypatch.setattr(batch_evidence, "tree_digest", counted)
    _validate_batch_call_sources(artifacts)
    assert len(calls) == 2
    _validate_typed_call_source(artifacts[0])  # Scalar remains fresh outside grouping.
    assert len(calls) == 4


@pytest.mark.parametrize(
    "drift", ["selected_source", "cached_count", "cached_authority"]
)
def test_group_checks_every_selected_candidate(tmp_path, drift):
    from ge_core.harbor.batch_evidence import agent_phase_trial_dir

    _, artifacts = _shared_batch_artifacts(tmp_path)
    selected = artifacts[1]
    if drift == "selected_source":
        (
            agent_phase_trial_dir(selected.source_trial_dir) / "agent/trajectory.json"
        ).unlink()
    else:
        evidence = selected.trial_candidate.evidence
        selected.trial_candidate = replace(
            selected.trial_candidate,
            evidence=replace(
                evidence,
                **(
                    {"agent_model_calls": 2}
                    if drift == "cached_count"
                    else {"authority": "invalid"}
                ),
            ),
        )
    with pytest.raises(CliRunImportConflict, match="Batch model-call evidence changed"):
        _validate_batch_call_sources(artifacts)


def test_group_does_not_cache_across_uploads(tmp_path):
    from ge_core.harbor.batch_evidence import agent_phase_trial_dir

    _, artifacts = _shared_batch_artifacts(tmp_path)
    _validate_batch_call_sources(artifacts)
    _batch_pre_upload_validation(artifacts[0])()
    (
        agent_phase_trial_dir(artifacts[1].source_trial_dir) / "agent/trajectory.json"
    ).unlink()
    with pytest.raises(CliRunImportConflict, match="Batch model-call evidence changed"):
        _batch_pre_upload_validation(artifacts[1])()


def test_distinct_batch_phase_roots_are_not_grouped(tmp_path, monkeypatch):
    from ge_core.harbor import batch_evidence

    _, _, left = _batch_artifact(tmp_path / "left")
    _, _, right = _batch_artifact(tmp_path / "right")
    calls = []
    original = batch_evidence.tree_digest

    def counted(root):
        calls.append(root)
        return original(root)

    monkeypatch.setattr(batch_evidence, "tree_digest", counted)
    _validate_batch_call_sources((left, right))
    assert len(calls) == 4


def test_a_two_phase_tree_records_which_agent_trial_each_graded_trial_came_from(
    tmp_path,
):
    """445 (walk, 2026-09-18): the agent VM streams under its own trial's name and the
    ingested row is the grader's; the reader keeps the link for the stream."""
    from ge_api.services.results import _read_trial_results

    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location("batch_fixture", fixture_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = module.Tree(tmp_path)
    agent_trial = next(tree.agent_out.glob("trial-*"))
    graded_trial = next(tree.grader_out.glob("trial-*"))
    assert agent_trial.name != graded_trial.name

    batch = _read_trial_results(tree.grader_out, expected_platform_job_id=tree.job_id)

    assert [c.evidence.agent_trial_name for c in batch.candidates] == [agent_trial.name]


def test_a_batch_trials_version_report_comes_from_the_agent_phase(tmp_path):
    """Codex, PR 492: the grader trial's trajectory is not the agent CLI's."""
    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location("batch_fixture", fixture_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = module.Tree(tmp_path)
    source = next(tree.agent_out.glob("trial-*"))
    grader = next(tree.grader_out.glob("trial-*"))
    (source / "agent").mkdir()
    (source / "agent/trajectory.json").write_text(
        json.dumps({"agent": {"name": "claude-code", "version": "2.1.279"}})
    )
    (grader / "agent").mkdir()
    (grader / "agent/trajectory.json").write_text(
        json.dumps({"agent": {"name": "claude-code", "version": "9.9.9"}})
    )
    tree.write_handle()

    candidate = _read_trial_results(
        tree.grader_out, expected_platform_job_id=tree.job_id
    ).candidates[0]

    assert candidate.evidence.authority == "batch_attested"
    assert candidate.evidence.reported_agent_version == "2.1.279"


def test_an_undecodable_agent_trajectory_is_a_missing_report(tmp_path):
    """Codex, PR 492: invalid UTF-8 must not abort the batch's ingestion."""
    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location("batch_fixture", fixture_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = module.Tree(tmp_path)
    source = next(tree.agent_out.glob("trial-*"))
    (source / "agent").mkdir()
    (source / "agent/trajectory.json").write_bytes(
        b'{"agent": {"version": "\xff\xfe"}}'
    )
    tree.write_handle()

    candidate = _read_trial_results(
        tree.grader_out, expected_platform_job_id=tree.job_id
    ).candidates[0]

    assert candidate.evidence.reported_agent_version is None


def test_a_job_graded_in_place_ingests_its_agent_tree_as_attested(tmp_path):
    """A multi-step or shared-verifier job has no grader tree: its one agent phase
    ran and graded the trial, and ingest reads that tree as the result."""
    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location("batch_fixture", fixture_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = module.InPlaceTree(tmp_path)

    batch = _read_trial_results(tree.agent_out, expected_platform_job_id=tree.job_id)

    [candidate] = batch.candidates
    assert candidate.evidence.authority == "batch_attested"
    assert candidate.evidence.agent_trial_name is None
