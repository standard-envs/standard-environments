"""Changed-source regeneration and static ADD inventory preserve accepted bytes."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_upstream_lifecycle import _result, _task
from test_upstream_third_wave import accepted_receipt

from ge_core.plugins.skill2env._upstream import batch, buildaudit, output
from ge_core.plugins.skill2env._upstream.generator import CreationRun


@pytest.mark.parametrize("reference", ["$SRC", "${SRC}", '"$SRC"'])
def test_variable_add_sources_refuse_before_image_resolution(reference):
    """ADD variables cannot hide an unbound remote download from host inventory."""
    dockerfile = "FROM scratch\nENV SRC=https://example.com/mutable.tar\n"
    with pytest.raises(buildaudit.BuildAuditError, match="ADD"):
        buildaudit.external_base_images(dockerfile + f"ADD {reference} /payload\n")


def test_local_add_and_heredoc_text_remain_supported():
    """Static local ADD and noninstruction heredoc contents remain accepted."""
    assert (
        buildaudit.external_base_images(
            "FROM scratch\nADD local.tar /payload\nRUN <<EOF\nADD $SRC /text\nEOF\n"
        )
        == []
    )


def test_changed_source_regenerates_with_a_fresh_published_task(tmp_path):
    """The real batch and pipeline publish a fresh name beside an accepted version."""
    spec, runner, old_task, old_attempt = accepted_receipt(tmp_path)
    old_bytes = buildaudit.task_digest(old_task)
    output.write_corpus_manifest(spec.output, [old_attempt])
    (spec.source / "SKILL.md").write_text(
        "---\nname: sample\n---\nReview changed code.\n"
    )
    assert batch._load_finished_state(spec) is None
    created = []

    def create(source, *, task_name, axes, **kwargs):
        """Write a candidate while retaining the real pipeline's generated name."""
        created.append(task_name)
        workspace = tmp_path / "creator" / task_name
        result = _result(axes)
        task = _task(workspace / "task", source, result)
        (task / "environment/Dockerfile").write_text("FROM python:3.12-slim\n")
        return CreationRun(workspace, task, result, "", "")

    def audit(task, *, audit_dir):
        """Return an acceptance boundary fixture bound to the real candidate bytes."""
        return buildaudit.BuildAuditReport(
            status="accepted", task_digest=buildaudit.task_digest(task)
        )

    runner.runner = SimpleNamespace(
        model="model",
        reasoning_effort="low",
        codex_version="version",
        image="image",
        create=create,
    )
    runner.auditor = SimpleNamespace(audit=audit)
    runner.config = replace(runner.config, resume=True)
    result = runner.run()
    assert result["acceptance_gate"]["passed"]
    assert result["retained_tasks"] == 1 and len(created) == 1
    assert created[0] != old_task.name
    assert (spec.output / created[0]).is_dir()
    assert buildaudit.task_digest(old_task) == old_bytes
    receipt = batch._load_finished_state(spec)
    assert receipt is not None and receipt["attempts"][0]["path"] == created[0]
    manifest = json.loads((spec.output / "_corpus_manifest.json").read_text())
    assert {entry["task_name"] for entry in manifest["attempts"]} == {
        old_task.name,
        created[0],
    }
