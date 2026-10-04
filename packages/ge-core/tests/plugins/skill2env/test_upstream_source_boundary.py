"""Untrusted source staging and host configuration writes preserve file boundaries."""

import os
from pathlib import Path

import pytest

from ge_core.plugins.skill2env._upstream import bundle, generator, task_config
from ge_core.plugins.skill2env._upstream.models import CreatorResult


def source_bundle(tmp_path):
    """Inventory a complete private source without external inputs."""
    root = tmp_path / "source"
    root.mkdir()
    (root / "SKILL.md").write_text("---\nname: sample\n---\nReview a file.\n")
    (root / "reference.txt").write_text("admitted content")
    return bundle.load_skill_bundle(root)


@pytest.mark.parametrize("link", [False, True])
def test_staging_refuses_changed_bundle_bytes(tmp_path, link):
    """The staged source must match each originally inventoried file digest."""
    source = source_bundle(tmp_path)
    if link:
        (source.root / "linked.txt").symlink_to("reference.txt")
        source = bundle.load_skill_bundle(source.root)
    (source.root / "reference.txt").write_text("changed after admission")
    with pytest.raises(generator.GeneratorError, match="changed|digest"):
        generator._stage_bundle(source, tmp_path / "staged")


def test_staging_preserves_unchanged_internal_links(tmp_path):
    """An unchanged staged internal link resolves within the admitted snapshot."""
    source = source_bundle(tmp_path)
    (source.root / "linked.txt").symlink_to("reference.txt")
    source = bundle.load_skill_bundle(source.root)
    destination = tmp_path / "staged"
    generator._stage_bundle(source, destination)
    assert (destination / "linked.txt").is_symlink()
    assert (destination / "linked.txt").read_text() == "admitted content"


def test_bundle_refuses_fifo_before_open(tmp_path, monkeypatch):
    """A FIFO is refused by entry type before a blocking read can begin."""
    source = source_bundle(tmp_path)
    fifo = source.root / "fifo"
    os.mkfifo(fifo)
    opened = []
    original = Path.open

    def open_path(path, *args, **kwargs):
        """Fail immediately if ingestion tries to open the real FIFO."""
        if path == fifo:
            opened.append(path)
            raise OSError("a FIFO read would wait for a writer")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_path)
    with pytest.raises(bundle.BundleError):
        bundle.load_skill_bundle(source.root)
    assert opened == []


@pytest.mark.parametrize("fault", ["config_link", "root_link", "fifo", "hardlink"])
def test_task_config_writer_refuses_host_write_escape(tmp_path, fault):
    """Host task configuration never clobbers linked files or special trees."""
    source = source_bundle(tmp_path)
    task = tmp_path / "task"
    task.mkdir()
    outside = tmp_path / "outside.toml"
    outside.write_text("private host content")
    path = task / "task.toml"
    if fault == "config_link":
        path.symlink_to(outside)
    elif fault == "root_link":
        alias = tmp_path / "task-alias"
        alias.symlink_to(task, target_is_directory=True)
        task = alias
    elif fault == "fifo":
        os.mkfifo(task / "special")
    else:
        os.link(outside, path)
    with pytest.raises((ValueError, OSError)):
        task_config.write_authoritative_task_toml(
            task,
            task_name="sample",
            bundle=source,
            creator_result=CreatorResult(
                "created", None, None, "sample", [], [], "no-network", []
            ),
        )
    assert outside.read_text() == "private host content"
    if fault != "hardlink":
        assert not (tmp_path / "task/task.toml").is_file() or fault == "config_link"


def test_frontmatter_refuses_source_replaced_with_fifo(tmp_path, monkeypatch):
    """Metadata reads recheck file type if intake changes after inventory."""
    path = tmp_path / "SKILL.md"
    os.mkfifo(path)
    original = Path.open

    def open_path(candidate, *args, **kwargs):
        """Prevent an unfixed blocking FIFO open during the red test."""
        if candidate == path:
            raise AssertionError("metadata attempted a blocking FIFO read")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_path)
    with pytest.raises(bundle.BundleError, match="special source"):
        bundle._parse_frontmatter_file(path)


def test_task_config_writer_nonblocking_if_target_changes_after_tree_check(
    tmp_path, monkeypatch
):
    """A replaced config cannot block the host writer on a special descriptor."""
    source = source_bundle(tmp_path)
    task = tmp_path / "task"
    task.mkdir()
    original = os.open

    def open_descriptor(path, flags, *args, **kwargs):
        """Model a FIFO replacement without blocking an unfixed implementation."""
        if path == "task.toml":
            assert flags & os.O_NONBLOCK
            raise OSError("target replaced with FIFO")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(task_config.os, "open", open_descriptor)
    with pytest.raises(OSError, match="target replaced"):
        task_config.write_authoritative_task_toml(
            task,
            task_name="sample",
            bundle=source,
            creator_result=CreatorResult(
                "created", None, None, "sample", [], [], "no-network", []
            ),
        )
    assert not (task / "task.toml").exists()
