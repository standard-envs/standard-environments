"""Private conversion contracts bound untrusted trees and revalidation authority."""

import os
from itertools import product
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_core.plugins.skill2env import contracts


@pytest.mark.parametrize("kind", ["root_link", "child_link", "fifo"])
def test_candidate_tree_refuses_links_and_special_files(tmp_path, kind):
    """Neither a root indirection nor a special descendant is a regular candidate."""
    root = tmp_path / "candidate"
    root.mkdir()
    if kind == "root_link":
        link = tmp_path / "link"
        link.symlink_to(root, target_is_directory=True)
        root = link
    elif kind == "child_link":
        (root / "link").symlink_to(tmp_path)
    else:
        os.mkfifo(root / "pipe")
    with pytest.raises(ValueError):
        contracts.validate_regular_tree(root)


@pytest.mark.parametrize("bound", ["MAX_CANDIDATE_FILES", "MAX_CANDIDATE_BYTES"])
def test_candidate_tree_refuses_count_and_byte_limits(tmp_path, monkeypatch, bound):
    """Configured limits stop traversal without accumulating the entire file tree."""
    (tmp_path / "first").write_text("too large")
    (tmp_path / "second").write_text("other")
    monkeypatch.setattr(contracts, bound, 1)
    with pytest.raises(ValueError, match="limit"):
        contracts.validate_regular_tree(tmp_path)


@pytest.mark.parametrize("present", list(product((False, True), repeat=3)))
def test_revalidation_authority_is_all_or_nothing(present):
    """Every partial combination fails while normal generation and exact pins pass."""
    source = contracts.SkillSource(
        source_kind="upload",
        skill_path="sample",
        name="sample",
        manifest_digest="sha256:" + "a" * 64,
        bundle_digest="sha256:" + "b" * 64,
        file_count=1,
        size_bytes=10,
    )
    values = {
        name: value if included else None
        for name, value, included in zip(
            (
                "revalidate_task_id",
                "revalidate_task_digest",
                "revalidate_archive_digest",
            ),
            (uuid4(), "sha256:" + "c" * 64, "sha256:" + "d" * 64),
            present,
            strict=True,
        )
    }
    if any(present) and not all(present):
        with pytest.raises(ValidationError, match="requires a task ID"):
            contracts.GenerationInput(
                job_id=uuid4(), owner_id="owner", source=source, **values
            )
    else:
        request = contracts.GenerationInput(
            job_id=uuid4(), owner_id="owner", source=source, **values
        )
        assert (request.revalidate_task_id is not None) is all(present)


def test_request_defaults_match_pinned_upstream():
    """Lightweight request defaults stay aligned with the packaged NVIDIA generator."""
    from ge_core.plugins.skill2env._upstream import generator

    assert contracts.DEFAULT_MODEL == generator.DEFAULT_MODEL
    assert contracts.DEFAULT_EFFORT == generator.DEFAULT_REASONING_EFFORT
