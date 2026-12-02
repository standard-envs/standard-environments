"""Import defaults and new refinement groups preserve previous evidence."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import test_repo_imports_api as repository_fixtures
from human_reviews_support import DESCRIPTOR

from ge_api.db.tables import (
    CustomBenchmark,
    RepoImport,
    RepoImportTask,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.run_groups import RunGroupAttemptSlot
from ge_api.services.bundles import BundleError, parse_bundle
from ge_api.services.human_review_bindings import (
    executed_review_snapshot,
    launch_review_bindings,
    review_binding,
)
from ge_api.services.repo_imports import link_benchmark, make_current
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

repo = repository_fixtures.repo


def _import(role: str, commit: str) -> RepoImport:
    """Make an immutable import context without requiring repository credentials."""
    return RepoImport(
        import_id=uuid4(),
        source_id=uuid4(),
        commit_sha=commit * 40,
        manifest_path="se.toml",
        manifest_digest="sha256:" + commit * 64,
        review_settings={
            "version": 1,
            "renderer": "html_revision",
            "machine_result_role": role,
            "defaults": DESCRIPTOR,
        },
    )


def test_manifest_only_changes_and_new_iterations_preserve_previous_snapshot() -> None:
    """The same task bytes may have distinct captured contexts without old mutation."""
    digest = "sha256:" + "c" * 64
    first = review_binding({}, digest, _import("execution_integrity", "a"))
    original = deepcopy(first.snapshot)
    second = review_binding({}, digest, _import("task_score", "b"))
    assert first.snapshot is not None and second.snapshot is not None
    assert first.snapshot["digest"] != second.snapshot["digest"]
    assert first.snapshot["source_commit"] != second.snapshot["source_commit"]
    revised = executed_review_snapshot(second.snapshot, "sha256:" + "d" * 64)
    assert revised is not None and revised["executed_task_digest"] != digest
    assert second.snapshot["executed_task_digest"] == digest
    assert first.snapshot == original
    assert first.machine_result_role == "execution_integrity"


def test_task_override_and_optout_preserve_independent_machine_role() -> None:
    """Review presence does not infer integrity, and opt-out keeps the explicit role."""
    owned = review_binding(
        {"metadata": {"human_review": DESCRIPTOR}}, "sha256:" + "c" * 64
    )
    assert owned.snapshot is not None and owned.machine_result_role == "task_score"
    disabled = review_binding(
        {"metadata": {"ge": {"human_review_enabled": False}}},
        "sha256:" + "c" * 64,
        _import("execution_integrity", "a"),
    )
    assert disabled.snapshot is None
    assert disabled.machine_result_role == "execution_integrity"


def test_bundle_ingest_refuses_bad_recognized_review_metadata(tmp_path) -> None:
    """Direct upload cannot bypass the shared declaration validation seam."""
    write_bundle(tmp_path)
    with (tmp_path / "task.toml").open("a") as target:
        target.write("\n[metadata.human_review]\nversion = 88\n")
    with pytest.raises(BundleError, match="invalid human review declaration"):
        parse_bundle(tmp_path)


@pytest.mark.parametrize("enabled", ["true", '"true"', "1"])
def test_standalone_bundle_rejects_descriptorless_enablement(tmp_path, enabled) -> None:
    """Repository defaults cannot relax standalone validation or recognized types."""
    write_bundle(tmp_path)
    with (tmp_path / "task.toml").open("a") as target:
        target.write(f"\n[metadata.ge]\nhuman_review_enabled = {enabled}\n")
    with pytest.raises(BundleError, match="invalid human review declaration"):
        parse_bundle(tmp_path)


async def test_explicit_enablement_outside_its_import_launches_unreviewed(
    tmp_path,
) -> None:
    """A task relying on repository defaults has none to inherit outside its import."""
    write_bundle(tmp_path)
    with (tmp_path / "task.toml").open("a") as target:
        target.write("\n[metadata.ge]\nhuman_review_enabled = true\n")
    metadata = parse_bundle(tmp_path, allow_unresolved_review_defaults=True)
    task = SimpleNamespace(
        task_id=uuid4(),
        digest="sha256:" + "a" * 64,
        review_metadata=metadata.review_metadata,
    )
    bindings = await launch_review_bindings(None, None, [task])
    assert bindings[task.task_id].snapshot is None








