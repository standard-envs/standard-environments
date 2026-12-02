"""Static authoring keeps declarations with context captured elsewhere."""

import json
from copy import deepcopy

import pytest
import sqlalchemy as sa
import test_repo_imports_api as repository_fixtures
from human_reviews_support import DESCRIPTOR

from ge_api.authoring_schemas import AuthoringCompileRequest
from ge_api.db.tables import RepoImportTask, Task
from ge_api.services.authoring import (
    compile_draft,
    create_or_resume_draft,
    create_or_resume_fork_draft,
    read_draft_file,
    seed_draft_gate_projection,
)
from ge_api.services.bundles import BundleError, parse_bundle
from ge_api.testing import write_bundle
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.ports.identity import Principal, Role

repo = repository_fixtures.repo




def test_static_bundle_review_deferral_preserves_strict_default(tmp_path) -> None:
    """Only an explicit static-authoring request defers repository enablement."""
    root = write_bundle(tmp_path)
    with (root / "task.toml").open("a") as target:
        target.write("\n[metadata.ge]\nhuman_review_enabled = true\n")
    assert parse_bundle(root, allow_unresolved_review_defaults=True).schema_valid
    with pytest.raises(BundleError, match="requires a human review descriptor"):
        parse_bundle(root)


@pytest.mark.parametrize(
    "declaration",
    [
        '[metadata.ge]\nhuman_review_enabled = "true"\n',
        "[metadata.human_review]\nversion = 88\n",
    ],
)
def test_static_bundle_review_deferral_still_rejects_invalid_inline_metadata(
    tmp_path, declaration
) -> None:
    """Static bundle checks still enforce recognized types and complete descriptors."""
    root = write_bundle(tmp_path)
    with (root / "task.toml").open("a") as target:
        target.write("\n" + declaration)
    with pytest.raises(BundleError, match="invalid human review declaration"):
        parse_bundle(root, allow_unresolved_review_defaults=True)
