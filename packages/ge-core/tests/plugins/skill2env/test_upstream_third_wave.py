"""Resume receipts, bounded reads and rollback cover the third review wave."""

import io
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_upstream_lifecycle import _batch_fixture, _result, _task
from test_upstream_source_boundary import source_bundle

from ge_core.plugins.skill2env._upstream import (
    axes,
    batch,
    buildaudit,
    bundle,
    cli,
    output,
    pipeline,
    validation,
)
from ge_core.plugins.skill2env._upstream.generator import CreationRun
from ge_core.plugins.skill2env._upstream.validation import PostCheckReport


def accepted_receipt(tmp_path):
    """Write a real task and the complete accepted attempt used by the manifest."""
    spec, runner = _batch_fixture(tmp_path)
    (spec.source / "SKILL.md").write_text("---\nname: sample\n---\nReview code.\n")
    source = bundle.load_skill_bundle(spec.source)
    task = _task(
        spec.output / "task_sample", source, _result(axes.sample_axes(source, 0))
    )
    attempt = dict(
        task_name=task.name,
        variant=0,
        status="retained",
        reason_code=None,
        path=str(task),
        digest=buildaudit.task_digest(task),
        axes=axes.sample_axes(source, 0).to_dict(),
    )
    summary = dict(
        status_counts={"retained": 1},
        retained_tasks=1,
        bundle_digest=source.digest,
        attempts=[attempt],
        acceptance_gate={"no_generation_failures": True, "passed": True},
    )
    runner._write_done_marker(spec, summary)
    return spec, runner, task, attempt


def test_markerless_task_never_certifies_acceptance(tmp_path, monkeypatch):
    """A structurally valid task without its receipt must rerun acceptance."""
    spec, runner, task, _ = accepted_receipt(tmp_path)
    (spec.output / batch.DONE_MARKER).unlink()
    runner.config = replace(runner.config, resume=True)
    calls = []
    monkeypatch.setattr(
        runner, "_run_skill", lambda spec: calls.append(spec) or batch._failed_summary()
    )
    result = runner.run()
    assert calls == [spec]
    assert not result["acceptance_gate"]["passed"]
    assert task.is_dir()


@pytest.mark.parametrize("change", ["edit", "add", "remove", "unbound"])
def test_resume_binds_current_source_inventory(tmp_path, change):
    """Source edits, additions, removals and old unbound receipts invalidate resume."""
    spec, _, _, _ = accepted_receipt(tmp_path)
    if change == "edit":
        (spec.source / "SKILL.md").write_text("changed")
    elif change == "add":
        (spec.source / "new.txt").write_text("new")
    elif change == "remove":
        (spec.source / "SKILL.md").unlink()
    else:
        path = spec.output / batch.DONE_MARKER
        data = json.loads(path.read_text())
        data.pop("bundle_digest", None)
        path.write_text(json.dumps(data))
    assert batch._load_finished_state(spec) is None


def test_resume_reconstructs_manifest_after_marker_only_crash(tmp_path, monkeypatch):
    """The marker recreates exact manifest entries after a final-write crash."""
    spec, runner, _, attempt = accepted_receipt(tmp_path)
    output.write_corpus_manifest(spec.output, [attempt])
    manifest = spec.output / "_corpus_manifest.json"
    original = json.loads(manifest.read_text())
    manifest.unlink()
    runner.config = replace(runner.config, resume=True)

    def no_creation(*args):
        """Successful resume must never call a creator."""
        raise AssertionError("creator invoked")

    monkeypatch.setattr(runner, "_run_skill", no_creation)
    result = runner.run()
    assert result["acceptance_gate"]["passed"]
    assert result["retained_tasks"] == 1 and result["generator_invocations"] == 0
    assert json.loads(manifest.read_text()) == original


@pytest.mark.parametrize(
    "prefix,token",
    [
        (b"\xff\x00", "digest"),
        (b"valid\xffmiddle", "path"),
        (b"x" * (65536 - 900), "long"),
    ],
    ids=["invalid-prefix", "invalid-middle", "long-token-boundary"],
)
def test_binary_privacy_scan_finds_token_across_chunks(tmp_path, prefix, token):
    """Invalid UTF-8 and long chunk-boundary provenance are still refused."""
    source = source_bundle(tmp_path)
    if token == "long":
        source = replace(source, source_path="/" + "a" * 1000)
    task = tmp_path / "task"
    task.mkdir()
    private = source.digest if token == "digest" else source.source_path
    (task / "asset.bin").write_bytes(
        prefix + private.upper().encode() + (b"" if token == "long" else b"\x00\xff")
    )
    errors = []
    validation.TaskPostChecker._check_privacy(task, "", source, errors)
    assert any("private source provenance" in error for error in errors)


def test_binary_privacy_benign_and_unreadable_control(tmp_path, monkeypatch):
    """Benign binary stays supported while a failed scan prevents acceptance."""
    source = source_bundle(tmp_path)
    task = tmp_path / "task"
    task.mkdir()
    asset = task / "asset.bin"
    asset.write_bytes(b"\xff\x00safe binary")
    errors = []
    validation.TaskPostChecker._check_privacy(task, "", source, errors)
    assert not errors
    original = Path.open

    def refuse(path, *args, **kwargs):
        """Model an unreadable public asset without changing other files."""
        if path == asset:
            raise OSError("unreadable asset")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse)
    validation.TaskPostChecker._check_privacy(task, "", source, errors)
    assert any("cannot scan" in error for error in errors)


@pytest.mark.parametrize(
    "text",
    [
        "---\nkey: " + "a" * 70000 + "\n---\n",
        "---\n" + "name: a\n" * 10000,
        " " * 70000 + "\n",
    ],
    ids=["long-line", "unterminated", "no-frontmatter"],
)
def test_frontmatter_reads_are_bounded_before_buffering(tmp_path, monkeypatch, text):
    """Metadata and first-line reads never request unbounded buffering."""
    path = tmp_path / "SKILL.md"
    path.write_text(text)
    original = bundle.os.fdopen

    class Guard:
        """Reject the old unbounded line iterator while forwarding bounded reads."""

        def __init__(self, handle):
            """Retain the ordinary descriptor-backed reader."""
            self.handle = handle

        def __enter__(self):
            """Expose the guarded descriptor during parsing."""
            return self

        def __exit__(self, *args):
            """Close the underlying source descriptor."""
            self.handle.close()

        def fileno(self):
            """Preserve the regular-file descriptor check."""
            return self.handle.fileno()

        def readline(self, size=-1):
            """Reject unbounded frontmatter line reads."""
            assert 0 < size <= 65537
            return self.handle.readline(size)

        def read(self, size=-1):
            """Reject unbounded frontmatter prefix reads."""
            assert 0 < size <= 65537
            return self.handle.read(size)

        def __iter__(self):
            """Reject iteration that can allocate arbitrarily long lines."""
            raise AssertionError("unbounded frontmatter iterator")

    monkeypatch.setattr(
        bundle.os, "fdopen", lambda *args, **kwargs: Guard(original(*args, **kwargs))
    )
    if text.startswith("---"):
        with pytest.raises(bundle.BundleError, match="frontmatter"):
            bundle._parse_frontmatter_file(path)
    else:
        assert bundle._parse_frontmatter_file(path) == {}


def test_large_assets_and_body_remain_supported(tmp_path):
    """Only metadata is capped; complete large documents and assets are inventoried."""
    root = tmp_path / "source"
    root.mkdir()
    (root / "SKILL.md").write_text(
        "---\nname: large\n"
        + "description: "
        + "x" * 1000
        + "\n---\n"
        + "body" * 100000
    )
    (root / "asset.bin").write_bytes(b"\x00" * 100000)
    source = bundle.load_skill_bundle(root)
    assert source.name == "large"
    assert sum(record.size for record in source.files) > 400000
    (root / "SKILL.md").write_text("body" * 100000)
    assert bundle.load_skill_bundle(root).description == ""


def test_classification_reads_only_needed_prefix(tmp_path, monkeypatch):
    """Axis sampling reads at most its 20,000-character source prefix."""
    source = source_bundle(tmp_path)
    original = Path.open

    class Guard(io.StringIO):
        """Reject full document reads but retain the standard text stream API."""

        def read(self, size=-1):
            """Enforce the documented classification sample size."""
            assert 0 <= size <= 20000
            return super().read(size)

    def guarded(path, *args, **kwargs):
        """Supply the selected entry with a bounded-read guard."""
        if path == source.root / source.entry_document:
            return Guard("review code " * 10000)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    assert "review code" in axes._bundle_text(source)


@pytest.mark.parametrize("fault", ["copy", "interrupt", "rename"])
def test_publication_failure_removes_staging(tmp_path, monkeypatch, fault):
    """Copy, rename and interruption failures cannot leave public staging bytes."""
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "data").write_text("private candidate")
    out = tmp_path / "out"
    if fault == "rename":

        def fail(*args):
            """Model failure after all staging bytes were copied."""
            raise OSError("rename failed")

        monkeypatch.setattr(Path, "rename", fail)
    else:

        def fail(source, staging, **kwargs):
            """Leave partial copy bytes before the modeled copy failure."""
            staging.mkdir()
            (staging / "partial").write_text("partial")
            raise KeyboardInterrupt if fault == "interrupt" else OSError("copy failed")

        monkeypatch.setattr(output.shutil, "copytree", fail)
    with pytest.raises(KeyboardInterrupt if fault == "interrupt" else OSError):
        output.publish_task(
            candidate=candidate, output_dir=out, task_name="task_sample"
        )
    assert list(out.iterdir()) == []
    assert (candidate / "data").read_text() == "private candidate"


def test_publication_preserves_existing_destination(tmp_path):
    """Refusing an existing destination leaves its original files intact."""
    out = tmp_path / "out"
    destination = out / "task_sample"
    destination.mkdir(parents=True)
    (destination / "original").write_text("keep")
    with pytest.raises(FileExistsError):
        output.publish_task(
            candidate=tmp_path / "missing", output_dir=out, task_name="task_sample"
        )
    assert (destination / "original").read_text() == "keep"


@pytest.mark.parametrize("fail_state", [True, False])
def test_creator_workspace_cleanup_includes_state_write(
    tmp_path, monkeypatch, fail_state
):
    """State-write failure and normal publication both release the creator tree."""
    source = source_bundle(tmp_path)
    result = _result(axes.sample_axes(source, 0))
    workspace = tmp_path / "workspace"
    task = _task(workspace / "candidate", source, result)
    runner = SimpleNamespace(
        create=lambda *args, **kwargs: CreationRun(
            workspace, task, result, "", "prompt"
        )
    )
    config = pipeline.PipelineConfig(
        source.root,
        tmp_path / "out",
        tmp_path / "state",
        "model",
        "low",
        "version",
        "image",
    )
    auditor = SimpleNamespace(
        audit=lambda task_dir, **kwargs: buildaudit.BuildAuditReport(
            status="accepted", task_digest=buildaudit.task_digest(task_dir)
        )
    )
    checker = SimpleNamespace(check=lambda *args, **kwargs: PostCheckReport(ok=True))
    if fail_state:

        def fail(*args, **kwargs):
            """Model disk failure while writing the private creator receipt."""
            raise OSError("state disk unavailable")

        monkeypatch.setattr(pipeline, "write_creator_state", fail)
        with pytest.raises(OSError):
            pipeline.SkillPipeline(
                config, runner, auditor=auditor, post_checker=checker
            )._run_variant(variant=0, bundle=source, task_name="task_sample")
    else:
        attempt = pipeline.SkillPipeline(
            config, runner, auditor=auditor, post_checker=checker
        )._run_variant(variant=0, bundle=source, task_name="task_sample")
        assert attempt["status"] == "retained"
        assert (config.output_dir / "task_sample/instruction.md").is_file()
    assert not workspace.exists()


@pytest.mark.parametrize(
    "location", ["source", "output", "state", "symlink", "symlink_alias", "hardlink"]
)
def test_cli_refuses_auth_inside_generation_trees(tmp_path, monkeypatch, location):
    """Credential paths and inventory aliases are refused before tracker writes."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text("review")
    out, state = tmp_path / "out", tmp_path / "state"
    external = tmp_path / "external-auth.json"
    external.write_text("{}")
    auth = {"source": source, "output": out, "state": state}.get(
        location, source
    ) / "auth.json"
    auth.parent.mkdir(exist_ok=True)
    if location in {"symlink", "symlink_alias"}:
        auth.symlink_to(external)
        if location == "symlink_alias":
            auth = external
    elif location == "hardlink":
        os.link(external, auth)
        auth = external
    else:
        auth.write_text("{}")
    calls = []
    monkeypatch.setattr(
        cli, "create_batch_tracker", lambda *args: calls.append("tracker") or None
    )
    monkeypatch.setattr(
        cli, "_make_runner", lambda *args: calls.append("runner") or None
    )
    args = cli.build_parser().parse_args(
        [
            "generate",
            "--input-root",
            str(source),
            "--out",
            str(out),
            "--run-dir",
            str(state),
            "--auth-json",
            str(auth),
        ]
    )
    with pytest.raises(SystemExit, match="auth|credential"):
        cli._run_generate(args)
    assert not calls
    assert not (state / "manifest.json").exists()


def test_cli_external_fake_auth_remains_supported(tmp_path, monkeypatch):
    """Ordinary external credentials reach the generator and normal cleanup."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text("review")
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    calls = []
    runner = SimpleNamespace(
        prepare=lambda: calls.append("prepare"),
        cancel_all=lambda: calls.append("cancel"),
        close=lambda: calls.append("close"),
    )
    monkeypatch.setattr(cli, "_make_runner", lambda *args: runner)
    monkeypatch.setattr(
        cli,
        "_run_batch_with_progress",
        lambda *args: {"retained_tasks": 1, "acceptance_gate": {"passed": True}},
    )
    args = cli.build_parser().parse_args(
        [
            "generate",
            "--input-root",
            str(source),
            "--out",
            str(tmp_path / "out"),
            "--run-dir",
            str(tmp_path / "run"),
            "--auth-json",
            str(auth),
        ]
    )
    cli._run_generate(args)
    assert calls == ["prepare", "cancel", "close"]


def test_frontmatter_limit_counts_utf8_bytes(tmp_path):
    """Metadata exceeding the byte cap is refused even with fewer text characters."""
    path = tmp_path / "SKILL.md"
    path.write_text("---\nname: " + "é" * 40000 + "\n---\n")
    with pytest.raises(bundle.BundleError, match="frontmatter"):
        bundle._parse_frontmatter_file(path)


def test_batch_marker_uses_pipeline_admitted_digest(tmp_path):
    """The normal batch path stores admission identity before a later source change."""
    spec, runner = _batch_fixture(tmp_path)
    admitted = bundle.load_skill_bundle(spec.source)
    calls = []

    def create(source, **kwargs):
        """Author one controlled candidate from the actual inventoried bundle."""
        calls.append(source.digest)
        result = _result(kwargs["axes"])
        workspace = tmp_path / "workspace"
        task = _task(workspace / "candidate", source, result)
        return CreationRun(workspace, task, result, "", "prompt")

    runner.runner = SimpleNamespace(
        model="model",
        reasoning_effort="low",
        codex_version="version",
        image="image",
        create=create,
    )
    runner.auditor = SimpleNamespace(
        audit=lambda task_dir, **kwargs: buildaudit.BuildAuditReport(
            status="accepted", task_digest=buildaudit.task_digest(task_dir)
        )
    )
    result = runner.run()
    assert result["acceptance_gate"]["passed"]
    assert calls == [admitted.digest]
    marker = json.loads((spec.output / batch.DONE_MARKER).read_text())
    assert marker["bundle_digest"] == admitted.digest
    assert batch._load_finished_state(spec) is not None
    (spec.source / "SKILL.md").write_text("changed after admission")
    assert batch._load_finished_state(spec) is None


def test_publication_preserves_broken_destination_link(tmp_path):
    """An existing dangling destination link is preserved rather than overwritten."""
    out = tmp_path / "out"
    out.mkdir()
    destination = out / "task_sample"
    destination.symlink_to("missing-owner-target")
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "data").write_text("candidate")
    with pytest.raises(FileExistsError):
        output.publish_task(
            candidate=candidate, output_dir=out, task_name=destination.name
        )
    assert destination.is_symlink()
    assert os.readlink(destination) == "missing-owner-target"
