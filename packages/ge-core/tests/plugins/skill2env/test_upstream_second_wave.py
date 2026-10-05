"""Follow-up regression tests exercise standalone upstream trust boundaries."""

import io
import json
import os
import traceback
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_upstream_lifecycle import _batch_fixture, _bundle, _result, _task
from test_upstream_source_boundary import source_bundle

from ge_core.plugins.skill2env._upstream import (
    batch,
    buildaudit,
    cli,
    generator,
    pipeline,
    submit,
    tracker,
    validation,
)
from ge_core.plugins.skill2env._upstream.axes import sample_axes
from ge_core.plugins.skill2env._upstream.bundle import load_skill_bundle
from ge_core.plugins.skill2env._upstream.models import GenerationRecord


@pytest.mark.parametrize("status", ["failed", "infra_failed"])
def test_terminal_intake_failure_prevents_acceptance(status):
    """An empty failed record cannot disappear behind another retained task."""
    good = GenerationRecord(
        "a", "local", ".", "retained", "done", attempts=[{"status": "retained"}]
    )
    bad = GenerationRecord("b", "local", ".", status, "intake")
    assert not pipeline.summarize_records([good, bad], requested=2)["acceptance_gate"][
        "passed"
    ]


@pytest.mark.parametrize("legacy", [False, True])
def test_partial_resume_preserves_failed_gate(tmp_path, monkeypatch, legacy):
    """Partial accepted bytes resume without concealing the original failure."""
    spec, runner = _batch_fixture(tmp_path)
    bundle = _bundle(spec.source)
    task = _task(spec.output / "task_sample", bundle, _result(sample_axes(bundle, 0)))
    runner._write_done_marker(
        spec,
        {
            "bundle_digest": load_skill_bundle(spec.source).digest,
            "status_counts": {"retained_partial": 1},
            "retained_tasks": 1,
            "attempts": [
                {
                    "task_name": task.name,
                    "variant": 0,
                    "axes": {},
                    "status": "retained",
                    "path": str(task),
                    "digest": buildaudit.task_digest(task),
                }
            ],
            "acceptance_gate": {"no_generation_failures": False, "passed": False},
        },
    )
    marker = spec.output / batch.DONE_MARKER
    if legacy:
        payload = json.loads(marker.read_text())
        payload.pop("acceptance_gate", None)
        marker.write_text(json.dumps(payload))
    finished = batch._load_finished_state(spec)
    assert finished is not None
    summary = batch._resumed_summary(finished)
    assert summary["retained_tasks"] == 1
    assert summary["generator_invocations"] == 0
    assert not summary["acceptance_gate"]["passed"]
    runner.config = replace(runner.config, resume=True)
    calls = []
    monkeypatch.setattr(runner, "_run_skill", lambda *args: calls.append(True))
    resumed = runner.run()
    assert resumed["generator_invocations"] == 0
    assert not resumed["acceptance_gate"]["passed"]
    assert calls == []
    assert task.is_dir()


@pytest.mark.parametrize("fault", ["changed", "oserror"])
def test_creator_setup_failure_removes_allocated_workspace(
    tmp_path, monkeypatch, fault
):
    """Staging failures leave no workspace and never invoke a creator."""
    source = source_bundle(tmp_path)
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="immutable",
        container_args=("--network", "container:fake-enforced"),
    )
    allocated = tmp_path / "allocated"
    allocated.mkdir()
    monkeypatch.setattr(generator, "_new_workspace", lambda *args: allocated)
    if fault == "changed":
        (source.root / "reference.txt").write_text("changed")
    else:

        def fail(*args):
            """Model a disk failure after workspace allocation."""
            raise OSError("disk unavailable")

        monkeypatch.setattr(generator, "_stage_bundle", fail)
    with pytest.raises((generator.GeneratorError, OSError)):
        runner._create_once(
            source,
            task_name="task_sample",
            variant_index=0,
            state_dir=tmp_path,
            axes=sample_axes(source, 0),
        )
    assert not allocated.exists()


@pytest.mark.parametrize("reward", [0.999999999, {"axis": 0.999999999}])
def test_oracle_requires_exact_credit(reward):
    """Almost-full rewards do not authorize a task."""
    assert not validation.reward_passes(reward)
    assert validation.reward_passes({"axis": 1.0})


@pytest.mark.parametrize("absolute", [False, True])
def test_task_links_must_survive_relocation(tmp_path, absolute):
    """Relative internal links remain supported while absolute links refuse."""
    source = _bundle(tmp_path)
    task = _task(tmp_path / "task_sample", source, _result(sample_axes(source, 0)))
    target = task / "environment" / "data.txt"
    target.write_text("data")
    (target.parent / "link.txt").symlink_to(target if absolute else "data.txt")
    errors = []
    validation.TaskPostChecker._check_structure(task, errors)
    assert bool(errors) == absolute


@pytest.mark.parametrize("damage", ["changed", "escape", "missing_digest", "unchanged"])
def test_prior_manifest_rechecks_original_accepted_digest(tmp_path, damage):
    """Only unchanged accepted tasks inside the corpus survive manifest merge."""
    output = tmp_path / "out"
    output.mkdir()
    source = _bundle(tmp_path)
    task = _task(output / "task_sample", source, _result(sample_axes(source, 0)))
    entry = {
        "task_name": "task_sample",
        "path": "task_sample",
        "status": "retained",
        "digest": buildaudit.task_digest(task),
    }
    if damage == "changed":
        (task / "instruction.md").write_text("different accepted bytes")
    elif damage == "escape":
        entry["path"] = str(task)
    elif damage == "missing_digest":
        entry.pop("digest")
    (output / "_corpus_manifest.json").write_text(json.dumps({"attempts": [entry]}))
    assert len(batch._merge_prior_manifest(output, [])) == (
        1 if damage == "unchanged" else 0
    )


def test_tracker_never_replaces_existing_nonempty_directory(tmp_path):
    """Unowned receipts and jobs are preserved before any run-state write."""
    root = tmp_path / "existing"
    root.mkdir()
    (root / "manifest.json").write_text("original")
    (root / "jobs").mkdir()
    (root / "jobs" / "private").write_text("preserve")
    with pytest.raises(ValueError):
        tracker.RunTracker.create(root, run_id="new", kind="batch", config={}, jobs=[])
    assert (root / "manifest.json").read_text() == "original"
    assert (root / "jobs" / "private").read_text() == "preserve"


@pytest.mark.parametrize("run", [None, "inside", "output"])
def test_cli_refuses_overlapping_paths_before_discovery(tmp_path, monkeypatch, run):
    """Default or explicit overlap cannot create run state within inputs."""
    monkeypatch.chdir(tmp_path)
    output = tmp_path.parent / (tmp_path.name + "-output")
    run_dir = None if run is None else tmp_path / "state" if run == "inside" else output
    args = cli.build_parser().parse_args(
        [
            "generate",
            "--input-root",
            ".",
            "--out",
            str(output),
            *([] if run_dir is None else ["--run-dir", str(run_dir)]),
        ]
    )
    called = []
    monkeypatch.setattr(cli, "discover_skills", lambda *args: called.append(True) or [])
    with pytest.raises(SystemExit, match="overlap|outside"):
        cli._run_generate(args)
    assert called == []
    assert list(tmp_path.iterdir()) == []
    assert not output.exists()


@pytest.mark.parametrize("fault", ["symlink", "hardlink", "rootlink", "fifo", "race"])
def test_submit_rewrite_preserves_host_files(tmp_path, monkeypatch, fault):
    """Descriptor-bound rewrites reject links, special files and replacement."""
    source = _bundle(tmp_path)
    outside = (
        _task(tmp_path / "outside", source, _result(sample_axes(source, 0)))
        / "task.toml"
    )
    original = outside.read_bytes()
    task = tmp_path / "task"
    task.mkdir()
    config = task / "task.toml"
    if fault == "symlink":
        config.symlink_to(outside)
    elif fault == "hardlink":
        os.link(outside, config)
    elif fault == "rootlink":
        config.write_bytes(original)
        alias = tmp_path / "alias"
        alias.symlink_to(task, target_is_directory=True)
        task = alias
    elif fault == "fifo":
        os.mkfifo(config)
        original_read = Path.read_text

        def refuse_fifo(path, *args, **kwargs):
            """Prevent an unfixed blocking FIFO read from hanging the regression."""
            if path == config:
                raise AssertionError("attempted blocking FIFO read")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", refuse_fifo)
    else:
        config.write_bytes(original)
        original_open = os.open

        def replace(path, flags, *args, **kwargs):
            """Replace the configuration just before its descriptor is opened."""
            if path == "task.toml":
                config.unlink()
                config.symlink_to(outside)
            return original_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", replace)
        original_read = Path.read_text

        def replace_read(path, *args, **kwargs):
            """Exercise the equivalent replacement before an unfixed path read."""
            if path == config:
                config.unlink()
                config.symlink_to(outside)
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", replace_read)
    with pytest.raises(submit.SubmitError):
        submit.rewrite_task_org(task, "new-org")
    assert outside.read_bytes() == original


def test_submit_discovery_refuses_linked_configuration(tmp_path):
    """Direct discovery refuses a linked task configuration before auth."""
    task = tmp_path / "task"
    task.mkdir()
    outside = tmp_path / "outside.toml"
    outside.write_text("host bytes")
    (task / "task.toml").symlink_to(outside)
    with pytest.raises(submit.SubmitError):
        submit.discover_task_dirs([task])


@pytest.mark.parametrize(
    "recipe",
    [
        "# syntax=docker/dockerfile:1\nFROM scratch\n",
        "FROM scratch\nADD https://example.com/mutable.tar /data\n",
    ],
)
def test_build_inventory_refuses_unreviewed_external_sources(recipe):
    """Unaudited frontends and remote ADD fail before registry or Harbor calls."""
    with pytest.raises(buildaudit.BuildAuditError):
        buildaudit.external_base_images(recipe)
    assert (
        buildaudit.external_base_images(
            "FROM scratch\nADD local.tar /data\nRUN <<EOF\n"
            "ADD https://example.com/text /data\nEOF\n"
        )
        == []
    )


def test_native_diagnostics_redact_supplied_opaque_credentials(tmp_path, monkeypatch):
    """Opaque login values are masked in logs and surfaced execution errors."""
    access = "fake-access-Z4xyV8mQ9rT6kP2s"
    refresh = "fake-refresh-B7ghJ3nL5wR8uC4d"
    auth = tmp_path / "auth.json"
    auth.write_text(
        json.dumps({"tokens": {"access_token": access, "refresh_token": refresh}})
    )
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="immutable",
        container_args=("--network", "container:fake-enforced"),
    )
    stdout = (
        json.dumps(
            {"type": "error", "message": f"HTTP 429 ordinary diagnostic {access}"}
        )
        + "\n"
    )
    stderr = f"ordinary failure {refresh}\n"

    class Process:
        """Supply fake native output without Docker or inference."""

        def __init__(self, *args, **kwargs):
            """Expose the ordinary native CLI stream contract."""
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(stdout)
            self.stderr = io.StringIO(stderr)

        def wait(self, **kwargs):
            """Return a native failed execution."""
            return 1

    monkeypatch.setattr(generator.subprocess, "Popen", Process)
    log = tmp_path / "transcript.jsonl"
    with pytest.raises(generator.GeneratorError) as caught:
        runner._execute_codex(
            workspace=tmp_path,
            prompt="test",
            transcript_path=log,
            output_path=tmp_path / "result",
            timeout=1,
            state_dir=tmp_path,
            phase="creator",
            variant_index=0,
        )
    diagnostic = (
        log.read_text()
        + "".join(traceback.format_exception(caught.value))
        + caught.value.retry_output
    )
    assert access not in diagnostic and refresh not in diagnostic
    assert "ordinary diagnostic" in diagnostic
    assert generator.retryable_codex_error(caught.value)


def test_successful_creator_workspace_remains_until_consumer_cleanup(
    tmp_path, monkeypatch
):
    """Successful creator output remains available to the normal pipeline."""
    source = source_bundle(tmp_path)
    axes = sample_axes(source, 0)
    result = _result(axes)
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="immutable",
        container_args=("--network", "container:fake-enforced"),
    )

    def create(**kwargs):
        """Write a production-shaped creator result without inference."""
        (kwargs["workspace"] / "creator-result.json").write_text(
            json.dumps(result.to_dict())
        )
        return "ordinary transcript"

    monkeypatch.setattr(runner, "_run_codex", create)
    created = runner._create_once(
        source, task_name="task_sample", variant_index=0, state_dir=tmp_path, axes=axes
    )
    assert created.workspace.is_dir()
    assert created.task_dir.is_dir()
    assert (
        created.workspace / "source" / "reference.txt"
    ).read_text() == "admitted content"
    assert created.transcript == "ordinary transcript"


def test_submit_valid_rewrite_preserves_task_contract(tmp_path):
    """The descriptor guard still permits an ordinary owned task update."""
    source = _bundle(tmp_path)
    task = _task(tmp_path / "task_sample", source, _result(sample_axes(source, 0)))
    assert submit.rewrite_task_org(task, "my-org") == "my-org/task_sample"
    config = submit.validate_harbor_task_toml((task / "task.toml").read_text())
    assert config.task.name == "my-org/task_sample"
    assert submit.rewrite_task_org(task, "my-org") == "my-org/task_sample"


@pytest.mark.parametrize(
    "recipe",
    [
        "# syntax=docker/dockerfile:1\nFROM scratch\n",
        "FROM scratch\nADD https://example.com/mutable.tar /data\n",
    ],
)
def test_audit_external_sources_refuse_before_resolution_or_trial(
    tmp_path, monkeypatch, recipe
):
    """The actual standalone audit refuses external dependencies before calls."""
    source = _bundle(tmp_path)
    task = _task(tmp_path / "task_sample", source, _result(sample_axes(source, 0)))
    (task / "environment" / "Dockerfile").write_text(
        recipe.replace("FROM scratch", "FROM python:3.13-slim")
    )
    calls = []
    auditor = buildaudit.BuildAuditor(
        trial_runner=SimpleNamespace(run=lambda *args, **kwargs: calls.append("trial"))
    )
    monkeypatch.setattr(
        auditor, "_resolve_bases", lambda *args: calls.append("registry") or {}
    )
    report = auditor.audit(task, audit_dir=tmp_path / "audit")
    assert report.status == "rejected"
    assert report.reason_code == "base_image_policy"
    assert calls == []


def test_native_redaction_covers_durable_stderr_and_launch_errors(
    tmp_path, monkeypatch
):
    """Supplied credentials cannot appear in durable errors or launch failures."""
    secret = "fake-refresh-B7ghJ3nL5wR8uC4d"
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"tokens": {"refresh_token": secret}}))
    durable_stdout = tmp_path / "durable-stdout"
    durable_stderr = tmp_path / "durable-stderr"
    fake_tracker = SimpleNamespace(
        cancelled=False,
        job_id_for=lambda *args: "owned",
        log_paths=lambda *args: (durable_stdout, durable_stderr),
    )
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="immutable",
        container_args=("--network", "container:fake-enforced"),
        tracker=fake_tracker,
    )

    class Process:
        """Return failed native output with a fake opaque secret."""

        def __init__(self, *args, **kwargs):
            """Expose fake streams for the actual durable drain."""
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("ordinary output\n")
            self.stderr = io.StringIO(f"ordinary diagnostic {secret}\n")

        def wait(self, **kwargs):
            """Fail the mocked native process."""
            return 1

    monkeypatch.setattr(generator.subprocess, "Popen", Process)
    arguments = dict(
        workspace=tmp_path,
        prompt="test",
        transcript_path=tmp_path / "transcript",
        output_path=tmp_path / "result",
        timeout=1,
        state_dir=tmp_path,
        phase="creator",
        variant_index=0,
    )
    with pytest.raises(generator.GeneratorError) as caught:
        runner._execute_codex(**arguments)
    assert secret not in durable_stderr.read_text() + durable_stdout.read_text() + str(
        caught.value
    )
    assert "ordinary diagnostic" in durable_stderr.read_text()

    def fail(*args, **kwargs):
        """Fail native process creation with a fake credential in its error."""
        raise OSError(f"launch failed {secret}")

    monkeypatch.setattr(generator.subprocess, "Popen", fail)
    with pytest.raises(generator.GeneratorError) as caught:
        runner._execute_codex(**arguments)
    assert (
        secret
        not in "".join(traceback.format_exception(caught.value))
        + caught.value.retry_output
    )


def test_submit_discovery_preserves_root_link_guard(tmp_path):
    """Direct submit discovery refuses a linked root before resolving it."""
    source = _bundle(tmp_path)
    task = _task(tmp_path / "task_sample", source, _result(sample_axes(source, 0)))
    alias = tmp_path / "alias"
    alias.symlink_to(task, target_is_directory=True)
    with pytest.raises(submit.SubmitError):
        submit.discover_task_dirs([alias])
    assert submit.discover_task_dirs([task]) == [task]
