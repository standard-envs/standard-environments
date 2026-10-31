"""Focused retained review artifact, passive display or lifecycle contracts."""

import json
import logging
import shutil
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pytest
from human_review_artifact_fixtures import bundle, descriptor, digest, resolved

from ge_api.services import human_review_artifacts as review
from ge_api.services.run_outputs import JobOutputReference, load_stored_tree
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.adapters.local_storage import LocalFileStorage


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("multistep", [False, True])
async def test_complete_native_mapping_local_and_stored(tmp_path, shipped, multistep):
    """Single-step, ordered multi-step and CLI-style CAS trees share the same
    resolver."""
    trial = tmp_path / "job/trial"
    steps = ["round-z", "round-a"] if multistep else None
    if multistep:
        bundle(trial, boundary="steps/round-z", revised="<p>Earlier</p>")
    output = bundle(
        trial,
        boundary="steps/round-a" if multistep else "",
        revised="<p>" + "x" * 100_000 + "Complete final tail</p>",
    )
    source = resolved(trial, steps)
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
        source = ResolvedTrialArtifacts(
            source.trial_id,
            PurePosixPath("trial"),
            PurePosixPath("."),
            "codex",
            tree=tree,
        )
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert "Complete final tail" in prepared.documents["revised"]
    assert "Earlier" not in prepared.documents["revised"]
    assert prepared.boundary == ("steps/round-a" if multistep else ".")
    assert prepared.files["after.htm"].raw_sha256 == digest(
        (output / "after.htm").read_bytes()
    )
    assert prepared.document_sha256["redline"] == digest(
        prepared.documents["redline"].encode()
    )
    assert "-Before" in prepared.documents["redline"]
    assert prepared.model_dump(mode="json")["boundary_evidence"]["result_sha256"]


def test_invalid_final_boundary_never_falls_back(tmp_path):
    """An earlier accepted state cannot replace a later authoritative invalid
    completion."""
    trial = tmp_path / "trial"
    bundle(trial, boundary="steps/z", marker="sealed")
    bundle(trial, boundary="steps/a", marker="invalid_handoff")
    source = resolved(trial, ["z", "a"])
    with pytest.raises(
        review.ReviewArtifactError, match="accepted completion"
    ) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_completion"


@pytest.mark.parametrize(
    "step_results",
    [[], "bad", [{"step_name": "a"}], [{"step_name": "../a", "agent_result": {}}]],
)
def test_ambiguous_or_unexecuted_boundary_refuses(tmp_path, step_results):
    """Malformed native order and a failed setup never reuse stale cumulative
    artifacts."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    (trial / "result.json").write_text(
        json.dumps({"finished_at": "sealed", "step_results": step_results})
    )
    with pytest.raises(review.ReviewArtifactError):
        review.prepare_review_artifacts(source, descriptor())


@pytest.mark.parametrize(
    "mutation", ["changed", "missing_hash", "duplicate_json", "bad_baseline"]
)
def test_provenance_is_verified_against_full_raw_bytes(tmp_path, mutation):
    """A displayed output needs exact raw hash evidence, never an agent label alone."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    provenance = json.loads((output / "proof.json").read_text())
    if mutation == "changed":
        (output / "after.htm").write_text("<p>tampered final tail</p>")
    elif mutation == "missing_hash":
        del provenance["output_sha256"]["edits.json"]
    elif mutation == "bad_baseline":
        provenance["baseline_sha256"] = "0" * 64
    else:
        (output / "proof.json").write_text('{"version":1,"version":1}')
    if mutation not in {"changed", "duplicate_json"}:
        (output / "proof.json").write_text(json.dumps(provenance))
    with pytest.raises(review.ReviewArtifactError):
        review.prepare_review_artifacts(source, descriptor())


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
@pytest.mark.parametrize(
    "record",
    ["edits.json", "proof.json", "finished.json", "result.json", "manifest.json"],
)
def test_nonfinite_json_is_rejected_before_prepared_evidence(tmp_path, number, record):
    """Every authoritative JSON record rejects nested non-finite values before CAS."""
    trial = tmp_path / "trial"
    output = bundle(
        trial,
        extras={"edits.json": ('{"nested":[{"value":' + number + "}]}").encode()}
        if record == "edits.json"
        else None,
    )
    source = resolved(trial)
    if record != "edits.json":
        target = (
            trial / "result.json"
            if record == "result.json"
            else trial / "artifacts/manifest.json"
            if record == "manifest.json"
            else output / record
        )
        value = json.loads(target.read_bytes())
        member = value[0] if isinstance(value, list) else value
        member["nonfinite"] = {"nested": [0]}
        target.write_text(
            json.dumps(value).replace('"nested": [0]', '"nested": [' + number + "]")
        )
        if record == "finished.json":
            provenance_path = output / "proof.json"
            provenance = json.loads(provenance_path.read_bytes())
            provenance["output_sha256"][record] = digest(target.read_bytes())
            provenance_path.write_text(json.dumps(provenance))
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_json"


def test_symlink_and_resource_limits_are_explicit(tmp_path, monkeypatch):
    """Unsafe files and excessive content fail without returning a clipped review."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    target = tmp_path / "secret"
    target.write_text("secret")
    (output / "after.htm").unlink()
    (output / "after.htm").symlink_to(target)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "missing_artifacts"
    (output / "after.htm").unlink()
    bundle(trial, revised="<p>" + "x" * 1000 + "</p>")
    monkeypatch.setattr(review, "MAX_FILE_BYTES", 800)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


def test_mapping_rejects_collision_failed_or_missing_records(tmp_path):
    """Container-to-retention mapping is evidence, never an assumed prefix
    transformation."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    path = trial / "artifacts/manifest.json"
    record = json.loads(path.read_text())[0]
    for records in (
        [],
        [{**record, "status": "failed"}],
        [record, {**record, "destination": "artifacts/other"}],
    ):
        path.write_text(json.dumps(records))
        with pytest.raises(review.ReviewArtifactError) as error:
            review.prepare_review_artifacts(source, descriptor())
        assert error.value.code == "invalid_mapping"


@pytest.mark.parametrize("corrupt", [False, True])
async def test_storage_outage_and_digest_corruption_are_distinct(
    tmp_path, monkeypatch, corrupt
):
    """Storage outages can wait while immutable evidence corruption remains invalid."""
    trial = tmp_path / "job/native"
    bundle(trial)
    source = resolved(trial)
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(trial.parent)
    tree = await load_stored_tree(JobOutputReference(None, storage, stored.digest))
    source = ResolvedTrialArtifacts(
        source.trial_id,
        PurePosixPath("native"),
        PurePosixPath("."),
        "oracle",
        tree=tree,
    )

    def unavailable(*args, **kwargs):
        """Simulate an object read failure without changing the retained manifest."""
        if corrupt:
            raise review._CorruptStoredFile("digest mismatch")
        raise review.LaneOutputUnavailable("storage offline")

    monkeypatch.setattr(storage, "open_reader", unavailable)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == (
        "invalid_evidence" if corrupt else "unavailable_artifacts"
    )


@pytest.mark.parametrize("multistep", [False, True])
@pytest.mark.parametrize("shipped", [False, True])
async def test_saved_native_result_and_current_harbor_collection_writer(
    tmp_path, multistep, shipped
):
    """Saved native order and Harbor-written manifests drive local and CLI CAS reads."""
    from harbor.models.trial.artifact_manifest import ArtifactManifestEntry
    from harbor.models.trial.config import ArtifactConfig
    from harbor.trial.artifact_handler import ArtifactHandler, artifact_host_path

    fixtures = Path(__file__).parents[2] / "worker/tests/data"
    relative = (
        "harbor_multi_step_v1/two_step/task-two_step__EXZHfJC/result.json"
        if multistep
        else "harbor_topology_v1/shared_verifier/"
        "task-shared_verifier__QDrZaYB/result.json"
    )
    native_result = fixtures / relative
    result = json.loads(native_result.read_bytes())
    units = (
        ["steps/" + step["step_name"] for step in result["step_results"]]
        if multistep
        else [""]
    )
    trial = tmp_path / "job/native"
    for index, unit in enumerate(units):
        bundle(
            trial,
            boundary=unit,
            retained_base="logs/artifacts",
            revised=f"<p>Boundary {index}</p>",
        )
        artifact_dir = trial / unit / "artifacts"
        (artifact_dir / "manifest.json").unlink()
        artifact = ArtifactConfig(source="/logs/artifacts")
        host = artifact_host_path(artifact_dir, artifact)
        handler = ArtifactHandler(
            artifacts=[artifact], logger=logging.getLogger(__name__)
        )
        handler._write_manifest(
            artifact_dir,
            [
                ArtifactManifestEntry(
                    source=artifact.source,
                    destination="artifacts/"
                    + host.relative_to(artifact_dir).as_posix(),
                    type="directory",
                    status="ok",
                    exclude=[],
                )
            ],
        )
    shutil.copyfile(native_result, trial / "result.json")
    source = ResolvedTrialArtifacts(uuid4(), trial, trial.parent, "oracle")
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        stored = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, stored.digest))
        source = ResolvedTrialArtifacts(
            source.trial_id,
            PurePosixPath("native"),
            PurePosixPath("."),
            "oracle",
            tree=tree,
        )
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.boundary == (units[-1] or ".")
    assert f"Boundary {len(units) - 1}" in prepared.documents["revised"]
    assert prepared.boundary_evidence["result_sha256"] == digest(
        native_result.read_bytes()
    )


def test_missing_required_member_preflights_before_bulk_reads(tmp_path, monkeypatch):
    """An omitted final required file cannot cause repeated large candidate reads."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    (output / "finished.json").unlink()
    original_read = review._read
    reads = []

    def counted_read(tree, path):
        """Record content reads separately from required-entry metadata inspection."""
        reads.append(path.as_posix())
        return original_read(tree, path)

    monkeypatch.setattr(review, "_read", counted_read)
    with pytest.raises(review.ReviewArtifactError, match="unavailable"):
        review.prepare_review_artifacts(source, descriptor())
    assert reads == ["result.json", "artifacts/manifest.json"]


def test_cohort_budget_counts_failed_and_repeated_candidate_inputs(
    tmp_path, monkeypatch
):
    """One admitted cohort cannot multiply the per-candidate byte cap by its targets."""
    from ge_api.services import human_review_execution as execution

    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    candidate_bytes = sum(
        path.stat().st_size for path in trial.rglob("*") if path.is_file()
    )
    monkeypatch.setattr(execution, "MAX_COHORT_BYTES", candidate_bytes * 2 - 1)
    budget = execution.PreparationBudget()
    token = execution.preparation_budget.set(budget)
    try:
        review.prepare_review_artifacts(source, descriptor())
        assert budget.remaining == candidate_bytes - 1
        with pytest.raises(review.ReviewArtifactError, match="cohort exceeds"):
            review.prepare_review_artifacts(source, descriptor())
        assert 0 <= budget.remaining < candidate_bytes - 1
    finally:
        execution.preparation_budget.reset(token)


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_TOTAL_BYTES"])
def test_required_preflight_uses_current_artifact_limits(tmp_path, monkeypatch, limit):
    """Runtime artifact caps reject metadata before required file reads."""
    trial = tmp_path / "trial"
    output = bundle(trial, revised="<p>" + "x" * 1000 + "</p>")
    source = resolved(trial)
    if limit == "MAX_FILE_BYTES":
        cap = (output / "after.htm").stat().st_size - 1
    else:
        cap = sum(path.stat().st_size for path in output.iterdir()) - 1
    monkeypatch.setattr(review, limit, cap)
    original = review._read
    reads = []

    def read(tree, path):
        """Distinguish initial authority reads from preflighted candidate content."""
        reads.append(path.as_posix())
        return original(tree, path)

    monkeypatch.setattr(review, "_read", read)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"
    assert reads == ["result.json", "artifacts/manifest.json"]


@pytest.mark.parametrize("shipped", [False, True])
async def test_preparation_phases_preserve_complete_payload(tmp_path, shipped):
    """Local and CAS phases preserve full documents and every proof hash."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    original = b"<p>Before</p>"
    revised = b"<p>After</p>"
    raw_files = {path.name: path.read_bytes() for path in output.iterdir()}
    raw_result = (trial / "result.json").read_bytes()
    raw_manifest = (trial / "artifacts/manifest.json").read_bytes()
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        stored = await storage.put_dir_layered(trial)
        tree = await load_stored_tree(JobOutputReference(None, storage, stored.digest))
        source = ResolvedTrialArtifacts(
            source.trial_id,
            PurePosixPath("."),
            PurePosixPath("."),
            "codex",
            tree=tree,
        )
    prefix = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="'
        + review.CSP.replace("'", "&#x27;")
        + '"><meta name="referrer" content="no-referrer"></head><body>'
    )
    documents = {
        "original": prefix + original.decode() + "</body></html>",
        "revised": prefix + revised.decode() + "</body></html>",
        "redline": prefix
        + "<pre>--- Original\n+++ Revised\n@@ -1 +1 @@\n-Before\n+After</pre>"
        + "</body></html>",
    }
    expected_files = {
        name: {
            "raw_sha256": digest(payload),
            "scrubbed_sha256": digest(
                json.dumps(json.loads(payload), ensure_ascii=False).encode()
                if name.endswith(".json")
                else payload
            ),
            "display_sha256": digest(documents[kind].encode())
            if (kind := {"before.htm": "original", "after.htm": "revised"}.get(name))
            else None,
            "raw_bytes": len(payload),
        }
        for name, payload in raw_files.items()
    }
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.model_dump(mode="json") == {
        "policy_version": review.POLICY_VERSION,
        "scrub_version": review.scrub_policy_version(),
        "scrub_context": None,
        "boundary": ".",
        "boundary_evidence": {
            "result_sha256": digest(raw_result),
            "manifest_sha256": digest(raw_manifest),
        },
        "baseline_sha256": digest(original),
        "documents": documents,
        "document_sha256": {
            name: digest(document.encode()) for name, document in documents.items()
        },
        "changes": {"explanation": "why"},
        "provenance": json.loads(raw_files["proof.json"]),
        "completion": {"state": "sealed"},
        "files": expected_files,
        "notices": [
            "Source and task labels in authored provenance are claims; "
            "host execution identity is authoritative."
        ],
    }


@pytest.mark.parametrize("record", ["edits.json", "proof.json", "finished.json"])
@pytest.mark.parametrize(
    "encoding",
    [
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-32",
        "utf-32-le",
        "utf-32-be",
    ],
)
def test_structured_json_evidence_accepts_authority_encodings(
    tmp_path, record, encoding
):
    """Structured artifacts retain shared UTF-16/32 decoding and raw hashes."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    target = output / record
    payload = json.dumps(json.loads(target.read_bytes())).encode(encoding)
    target.write_bytes(payload)
    if record != "proof.json":
        proof_path = output / "proof.json"
        proof = json.loads(proof_path.read_bytes())
        proof["output_sha256"][record] = digest(payload)
        proof_path.write_bytes(json.dumps(proof).encode())

    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.files[record].raw_sha256 == digest(payload)
    assert prepared.files[record].raw_bytes == len(payload)
    if record == "edits.json":
        assert prepared.changes == {"explanation": "why"}
    elif record == "proof.json":
        assert prepared.provenance["task_id"] == "generic/task"
    else:
        assert prepared.completion == {"state": "sealed"}
