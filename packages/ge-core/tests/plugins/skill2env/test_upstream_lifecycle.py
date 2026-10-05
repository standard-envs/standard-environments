"""Completion receipts and lifecycle cleanup preserve accepted task authority."""

import json
import os
import shutil
from types import SimpleNamespace

import pytest

from ge_core.plugins.skill2env._upstream import batch, cli, pipeline
from ge_core.plugins.skill2env._upstream import bundle as source_bundle_module
from ge_core.plugins.skill2env._upstream.axes import sample_axes
from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditReport, task_digest
from ge_core.plugins.skill2env._upstream.generator import CreationRun, GeneratorError
from ge_core.plugins.skill2env._upstream.models import CreatorResult, SkillBundle
from ge_core.plugins.skill2env._upstream.task_config import (
    write_authoritative_task_toml,
)
from ge_core.plugins.skill2env._upstream.validation import (
    REQUIRED_FILES,
    PostCheckReport,
)


def _bundle(root):
    """Build the bundled metadata supplied to the real task config writer."""
    return SkillBundle(
        id="sample",
        provider="local",
        source_path=str(root),
        root=root,
        entry_document="SKILL.md",
        name="sample",
        description="Repair a file",
        license="MIT",
        files=[],
        digest="a" * 64,
    )


def _result(axes):
    """Use creator fields that satisfy the authoritative task config contract."""
    return CreatorResult(
        status="created",
        skip_reason_code=None,
        skip_reason=None,
        description="Repair the seeded file",
        required_tools=["python"],
        expected_artifacts=["/workspace/result.txt"],
        network_mode="no-network",
        allowed_hosts=[],
        realized_axes={
            "archetype": axes.primary,
            "primary_verifier_pattern": axes.primary_verifier_pattern,
        },
    )


def _task(root, bundle, result):
    """Write a published task tree with the host-authored Harbor config."""
    root.mkdir(parents=True)
    for relative in REQUIRED_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "FROM python:3.12-slim\n"
            if relative.endswith("/Dockerfile")
            else "#!/bin/sh\nexit 0\n"
            if relative.endswith(".sh")
            else "fixture\n"
        )
    write_authoritative_task_toml(
        root,
        task_name=root.name,
        bundle=bundle,
        creator_result=result,
    )
    return root


def _batch_fixture(tmp_path):
    """Create production batch paths and its real durable run tracker."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text("# Sample\n")
    spec = batch.SkillSpec("sample", source, tmp_path / "out", tmp_path / "state", ".")
    config = batch.BatchConfig(
        source, spec.output, tmp_path / "run", "model", "low", "version", "image"
    )
    tracker = batch.create_batch_tracker(config, [spec])
    return spec, batch.BatchRunner(config, [spec], SimpleNamespace(), tracker)


@pytest.mark.parametrize(
    "damage", ["deleted", "instruction", "config", "missing_file", "fifo"]
)
def test_resume_rejects_missing_or_modified_accepted_task(tmp_path, damage):
    """A retained marker cannot certify missing files or changed accepted bytes."""
    spec, runner = _batch_fixture(tmp_path)
    bundle = _bundle(spec.source)
    task = _task(spec.output / "task_sample", bundle, _result(sample_axes(bundle, 0)))
    runner._write_done_marker(
        spec,
        {
            "bundle_digest": source_bundle_module.load_skill_bundle(spec.source).digest,
            "status_counts": {"retained": 1},
            "retained_tasks": 1,
            "attempts": [
                {
                    "task_name": task.name,
                    "variant": 0,
                    "axes": {},
                    "status": "retained",
                    "path": str(task),
                    "digest": task_digest(task),
                }
            ],
        },
    )
    assert batch._load_finished_state(spec)["retained_tasks"] == 1
    if damage == "deleted":
        shutil.rmtree(task)
    elif damage == "fifo":
        os.mkfifo(task / "special")
    elif damage == "missing_file":
        (task / "tests/test.sh").unlink()
    else:
        (
            task / ("instruction.md" if damage == "instruction" else "task.toml")
        ).write_text("corrupted")
    assert batch._load_finished_state(spec) is None


@pytest.mark.parametrize("status,retained", [("retained_partial", 1), ("skipped", 0)])
def test_resume_preserves_partial_and_skipped_completion(tmp_path, status, retained):
    """Intentional partial completion and zero-task skips remain resumable."""
    spec, runner = _batch_fixture(tmp_path)
    attempts = []
    if retained:
        bundle = _bundle(spec.source)
        task = _task(
            spec.output / "task_sample", bundle, _result(sample_axes(bundle, 0))
        )
        attempts.append(
            {
                "task_name": task.name,
                "variant": 0,
                "axes": {},
                "status": "retained",
                "path": str(task),
                "digest": task_digest(task),
            }
        )
    runner._write_done_marker(
        spec,
        {
            "bundle_digest": source_bundle_module.load_skill_bundle(spec.source).digest,
            "status_counts": {status: 1},
            "retained_tasks": retained,
            "attempts": attempts,
        },
    )
    finished = batch._load_finished_state(spec)
    assert finished["status"] == status
    assert finished["retained_tasks"] == retained


@pytest.mark.parametrize("receipt_path", ["../outside", "/outside", "task_link"])
def test_resume_refuses_receipt_paths_outside_output(tmp_path, receipt_path):
    """A recorded receipt cannot redirect resume validation beyond the corpus."""
    spec, _ = _batch_fixture(tmp_path)
    bundle = _bundle(spec.source)
    outside = _task(tmp_path / "outside", bundle, _result(sample_axes(bundle, 0)))
    spec.output.mkdir()
    (spec.output / "task_link").symlink_to(outside, target_is_directory=True)
    (spec.output / batch.DONE_MARKER).write_text(
        json.dumps(
            {
                "status": "retained",
                "retained_tasks": 1,
                "attempts": [{"path": receipt_path, "digest": task_digest(outside)}],
            }
        )
    )
    assert batch._load_finished_state(spec) is None


def test_invalid_marker_cannot_fall_back_to_legacy_task_detection(tmp_path):
    """An invalid known receipt must not be replaced by filesystem guesswork."""
    spec, _ = _batch_fixture(tmp_path)
    bundle = _bundle(spec.source)
    _task(spec.output / "task_sample", bundle, _result(sample_axes(bundle, 0)))
    (spec.output / batch.DONE_MARKER).write_text("invalid JSON")
    assert batch._load_finished_state(spec) is None


def test_count_only_marker_cannot_certify_accepted_task_bytes(tmp_path):
    """A legacy count-only receipt cannot prove that the accepted tree is intact."""
    spec, _ = _batch_fixture(tmp_path)
    bundle = _bundle(spec.source)
    _task(spec.output / "task_sample", bundle, _result(sample_axes(bundle, 0)))
    (spec.output / batch.DONE_MARKER).write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "status": "retained",
                "retained_tasks": 1,
            }
        )
    )
    assert batch._load_finished_state(spec) is None


@pytest.mark.parametrize("corrupt", [False, True])
def test_legacy_resume_requires_actual_task_structure(tmp_path, corrupt):
    """Pre-marker output cannot prove host acceptance even with complete files."""
    spec, _ = _batch_fixture(tmp_path)
    bundle = _bundle(spec.source)
    task = _task(spec.output / "task_sample", bundle, _result(sample_axes(bundle, 0)))
    if corrupt:
        (task / "task.toml").write_text("invalid TOML")
        assert batch._load_finished_state(spec) is None
    else:
        assert batch._load_finished_state(spec) is None


@pytest.mark.parametrize(
    "outcome",
    ["success", "setup_error", "setup_interrupt", "batch_interrupt", "batch_error"],
)
def test_generate_always_cancels_then_closes_runner(tmp_path, monkeypatch, outcome):
    """Runner-owned private state is removed after setup or stopped batch work."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text("# Sample\n")
    calls = []
    private = tmp_path / "native-home"
    private.mkdir()

    class Runner:
        """Track cleanup using a real private directory and explicit stop order."""

        def prepare(self):
            """Raise the requested setup failure after private state exists."""
            if outcome == "setup_error":
                raise GeneratorError("setup_failed", "fixture setup failure")
            if outcome == "setup_interrupt":
                raise KeyboardInterrupt

        def cancel_all(self):
            """Record cancellation before private state is removed."""
            calls.append("cancel")
            assert private.is_dir()

        def close(self):
            """Remove runner-owned native state in the expected final order."""
            calls.append("close")
            shutil.rmtree(private)

    def run_batch(*args):
        """Simulate a fully stopped worker pool before returning or raising."""
        calls.append("workers_stopped")
        if outcome == "batch_interrupt":
            raise KeyboardInterrupt
        if outcome == "batch_error":
            raise RuntimeError("batch failed")
        return {"retained_tasks": 1, "acceptance_gate": {"passed": True}}

    monkeypatch.setattr(cli, "_make_runner", lambda *args: Runner())
    monkeypatch.setattr(cli, "_run_batch_with_progress", run_batch)
    args = cli.build_parser().parse_args(
        [
            "generate",
            "--input-root",
            str(source),
            "--out",
            str(tmp_path / "out"),
            "--run-dir",
            str(tmp_path / "run"),
        ]
    )
    if outcome == "success":
        cli._run_generate(args)
    else:
        with pytest.raises(RuntimeError if outcome == "batch_error" else SystemExit):
            cli._run_generate(args)
    assert calls == (
        ["workers_stopped"]
        if outcome.startswith("batch") or outcome == "success"
        else []
    ) + ["cancel", "close"]
    assert not private.exists()
    if outcome.startswith("setup"):
        status = json.loads((tmp_path / "run/status.json").read_text())
        assert status["status"] == (
            "cancelled" if outcome == "setup_interrupt" else "failed"
        )


@pytest.mark.parametrize(
    "cancel_at", ["static", "audit", "publishing_status", "publication_copy"]
)
def test_cancelled_variant_never_starts_acceptance_or_publishes(
    tmp_path, monkeypatch, cancel_at
):
    """Cancellation during checks cannot retain task bytes or start new acceptance."""
    spec, batch_runner = _batch_fixture(tmp_path)
    tracker = batch_runner.tracker
    bundle = _bundle(spec.source)
    axes = sample_axes(bundle, 0)
    result = _result(axes)
    workspace = tmp_path / "workspace"
    task = _task(workspace / "candidate", bundle, result)
    calls = []

    class Checker:
        """Cancel while the host static checker is executing."""

        def check(self, *args, **kwargs):
            """Return a successful static receipt after optional cancellation."""
            if cancel_at == "static":
                tracker.cancel_nonterminal("fixture cancellation")
            return PostCheckReport(ok=True)

    class Auditor:
        """Exercise cancellation in the host acceptance boundary."""

        def audit(self, task_dir, **kwargs):
            """Return a real task digest after optional mid-audit cancellation."""
            calls.append("audit")
            if cancel_at == "audit":
                tracker.cancel_nonterminal("fixture cancellation")
            return BuildAuditReport(
                status="accepted", task_digest=task_digest(task_dir)
            )

    def on_status(payload):
        """Cancel from the real tracker observer just before task publication."""
        if cancel_at == "publishing_status" and any(
            job["stage"] == "publishing" for job in payload["jobs"].values()
        ):
            tracker.cancel_nonterminal("fixture cancellation")

    tracker.on_status = on_status
    original_publish = pipeline.publish_task

    def publish(*args, **kwargs):
        """Cancel during the actual publication copy before retention is recorded."""
        published = original_publish(*args, **kwargs)
        if cancel_at == "publication_copy":
            tracker.cancel_nonterminal("fixture cancellation")
        return published

    monkeypatch.setattr(pipeline, "publish_task", publish)
    monkeypatch.setattr(pipeline, "sample_axes", lambda *args, **kwargs: axes)
    runner = SimpleNamespace(
        create=lambda *args, **kwargs: CreationRun(
            workspace, task, result, "", "prompt"
        )
    )
    config = pipeline.PipelineConfig(
        spec.source, spec.output, spec.state, "model", "low", "version", "image"
    )
    instance = pipeline.SkillPipeline(
        config, runner, auditor=Auditor(), post_checker=Checker(), tracker=tracker
    )
    with pytest.raises(GeneratorError, match="interrupted") as caught:
        instance._run_variant(variant=0, bundle=bundle, task_name="task_sample")
    assert caught.value.code == "cancelled"
    assert calls == ([] if cancel_at == "static" else ["audit"])
    assert not (spec.output / "task_sample").exists()
    assert not workspace.exists()
    assert tracker.job_status("sample:creator:000") == "cancelled"
