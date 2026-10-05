"""Retained Skill2Env tasks keep the same immutable build policy as their audit."""

import shutil
import tomllib

import pytest
from test_upstream_lifecycle import _bundle, _result, _task

from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.source_approval import approved_source_images
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.plugins.skill2env._upstream import axes, buildaudit


@pytest.mark.parametrize(
    "reference", ["python:3.12-slim", "docker.io/library/python@sha256:" + "a" * 64]
)
@pytest.mark.parametrize("copy_external", [False, True])
def test_retained_task_selects_ge_source_builder_with_exact_approvals(
    tmp_path, reference, copy_external
):
    """A copied published task selects both role recipes and preserves exact pins."""
    bundle = _bundle(tmp_path / "source")
    task = _task(tmp_path / "candidate", bundle, _result(axes.sample_axes(bundle, 0)))
    for role in ("environment", "tests"):
        (task / role / "Dockerfile").write_text(
            f"FROM {reference}\nRUN true\n"
            + (f"COPY --from={reference} /seed /copy\n" if copy_external else "")
        )
    digest = "sha256:" + "a" * 64
    pins = {reference: digest}
    for role in ("environment", "tests"):
        buildaudit.pin_dockerfile_digests(task / role / "Dockerfile", pins)
    buildaudit.record_task_base_image_pins(task / "task.toml", pins)
    shutil.copytree(task, tmp_path / "retained")
    retained = tmp_path / "retained"
    sources = inspect_image_sources(retained)
    assert sources is not None
    assert {recipe.role for recipe in sources.recipes} == {"environment", "tests"}
    approvals = approved_source_images(retained, sources)
    assert set(approvals) == set(sources.base_images)
    assert set(approvals.values()) == {"docker.io/library/python@" + digest}
    assert read_build_network_policy(retained).mode == "none"
    assert (
        tomllib.loads((retained / "task.toml").read_text())["metadata"][
            "base_image_pins"
        ]
        == pins
    )


def test_scratch_only_task_has_explicit_empty_approval_table(tmp_path):
    """Tasks without external bases still opt into ordinary GE recipe handling."""
    bundle = _bundle(tmp_path / "source")
    task = _task(tmp_path / "candidate", bundle, _result(axes.sample_axes(bundle, 0)))
    for role in ("environment", "tests"):
        (task / role / "Dockerfile").write_text("FROM scratch\n")
    buildaudit.record_task_base_image_pins(task / "task.toml", {})
    sources = inspect_image_sources(task)
    assert sources is not None
    assert approved_source_images(task, sources) == {}
