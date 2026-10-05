"""Admitted skill directories survive staging and bind source topology."""

import pytest
from test_upstream_source_boundary import source_bundle

from ge_core.plugins.skill2env._upstream import bundle, generator


def test_staging_preserves_nested_empty_directories(tmp_path):
    """Planner and creator snapshots retain empty directories alongside file bytes."""
    source = source_bundle(tmp_path)
    (source.root / "output" / "reports").mkdir(parents=True)
    (source.root / "assets").mkdir()
    source = bundle.load_skill_bundle(source.root)
    target = tmp_path / "staged"
    generator._stage_bundle(source, target)
    assert (target / "output" / "reports").is_dir()
    assert list((target / "output" / "reports").iterdir()) == []
    assert (target / "assets").is_dir()
    assert (target / "reference.txt").read_text() == "admitted content"


@pytest.mark.parametrize("change", ["add", "rename", "remove"])
def test_source_digest_binds_empty_directory_topology(tmp_path, change):
    """Changing empty-directory paths changes the admitted bundle identity."""
    source = source_bundle(tmp_path)
    empty = source.root / "output"
    empty.mkdir()
    admitted = bundle.load_skill_bundle(source.root)
    if change == "add":
        (source.root / "assets").mkdir()
    elif change == "rename":
        empty.rename(source.root / "reports")
    else:
        empty.rmdir()
    assert bundle.load_skill_bundle(source.root).digest != admitted.digest


@pytest.mark.parametrize("replacement", ["internal_link", "external_link", "file"])
def test_staging_refuses_replaced_admitted_empty_directory(tmp_path, replacement):
    """Neither a link nor a file can replace an admitted directory during staging."""
    source = source_bundle(tmp_path)
    empty = source.root / "output"
    empty.mkdir()
    source = bundle.load_skill_bundle(source.root)
    empty.rmdir()
    if replacement == "file":
        empty.write_text("changed type")
    else:
        target = (
            source.root / "other"
            if replacement == "internal_link"
            else tmp_path / "outside"
        )
        target.mkdir()
        empty.symlink_to(target, target_is_directory=True)
    with pytest.raises(
        generator.GeneratorError, match="directory.*changed|directory link"
    ):
        generator._stage_bundle(source, tmp_path / "staged")


def test_directory_inventory_is_bounded_before_staging(tmp_path, monkeypatch):
    """A directory-only source cannot bypass the existing source entry ceiling."""
    source = source_bundle(tmp_path)
    for index in range(3):
        (source.root / str(index)).mkdir()
    monkeypatch.setattr(bundle, "MAX_SOURCE_FILES", 2, raising=False)
    with pytest.raises(bundle.BundleError, match="directory.*limit"):
        bundle.load_skill_bundle(source.root)


def test_staging_does_not_import_unadmitted_directories(tmp_path):
    """Late directories remain outside the frozen planner and creator snapshot."""
    source = source_bundle(tmp_path)
    (source.root / "late").mkdir()
    target = tmp_path / "staged"
    generator._stage_bundle(source, target)
    assert not (target / "late").exists()
