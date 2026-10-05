"""Review regressions preserve Docker platform flags and reject hardlinked tasks."""

import os

import pytest
from test_upstream_lifecycle import _bundle, _result, _task

from ge_core.plugins.skill2env import contracts
from ge_core.plugins.skill2env._upstream import axes, batch, buildaudit, task_config


@pytest.mark.parametrize("continued", [False, True])
def test_image_pinning_preserves_identical_platform_token(tmp_path, continued):
    """Pin only the FROM image even when its spelling also appears in the flag."""
    recipe = tmp_path / "Dockerfile"
    declaration = (
        "FROM --platform=linux/amd64 \\\n linux/amd64 AS base\n"
        if continued
        else "FROM --platform=linux/amd64 linux/amd64 AS base\n"
    )
    suffix = "RUN <<EOF\nFROM linux/amd64\nEOF\nFROM base AS final\n"
    recipe.write_text(declaration + suffix)
    pin = "sha256:" + "a" * 64
    buildaudit.pin_dockerfile_digests(recipe, {"linux/amd64": pin})
    assert recipe.read_text() == (
        "FROM --platform=linux/amd64 "
        + (" " if continued else "")
        + "linux/amd64@"
        + pin
        + " AS base\n"
        + ("\n" if continued else "")
        + suffix
    )
    assert buildaudit.external_base_images(recipe.read_text()) == ["linux/amd64@" + pin]


@pytest.mark.parametrize("outside", [False, True])
def test_candidate_tree_rejects_hardlinked_regular_files(tmp_path, outside):
    """Multi-link files are refused whether the other link is inside or outside."""
    root = tmp_path / "candidate"
    root.mkdir()
    payload = root / "payload"
    payload.write_text("seeded state")
    os.link(payload, (tmp_path if outside else root) / "alias")
    with pytest.raises(ValueError, match="hardlink"):
        contracts.validate_regular_tree(root)


@pytest.mark.parametrize("outside", [False, True])
def test_hardlinks_fail_config_admission_and_retained_task_validation(
    tmp_path, outside
):
    """Host config and resume validation reject trees whose copy changes topology."""
    bundle = _bundle(tmp_path / "source")
    result = _result(axes.sample_axes(bundle, 0))
    task = _task(tmp_path / "task", bundle, result)
    payload = task / "environment" / "seed"
    payload.write_text("original")
    os.link(payload, (tmp_path if outside else task / "environment") / "alias")
    original = (task / "task.toml").read_bytes()
    with pytest.raises(ValueError, match="hardlink"):
        task_config.write_authoritative_task_toml(
            task, task_name="replacement", bundle=bundle, creator_result=result
        )
    assert (task / "task.toml").read_bytes() == original
    assert not batch._valid_published_task(task)


def test_candidate_tree_accepts_separate_regular_files_with_equal_bytes(tmp_path):
    """Equal contents alone do not make independently owned files unsafe."""
    (tmp_path / "first").write_text("same content")
    (tmp_path / "second").write_text("same content")
    contracts.validate_regular_tree(tmp_path)
