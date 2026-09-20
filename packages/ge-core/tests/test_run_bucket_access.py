"""454: a Batch VM's identity can never delete or overwrite a stored run tree."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TERRAFORM = sorted((ROOT / "infra/gcpbatch").glob("*.tf"))
#: The only roles the runner may hold outside `jobs/`: neither can delete or overwrite.
_NON_DELETING = {"roles/storage.objectViewer", "roles/storage.objectCreator"}
_RUNNER = "google_service_account.runner.email"


def _blocks(kind: str) -> list[str]:
    pattern = rf'resource "{kind}" "[^"]+" \{{.*?\n\}}'
    return [
        block
        for path in TERRAFORM
        for block in re.findall(pattern, path.read_text(), re.S)
    ]


def _write_table() -> dict[str, str]:
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    rows = re.findall(r'\w+\s*=\s*\{ role = "([^"]+)", prefix = "([^"]+)" \}', text)
    return {prefix: role for role, prefix in rows}


def test_the_runner_reaches_the_batch_bucket_through_member_grants_only() -> None:
    # A binding or policy resource is authoritative and would bypass the rules below.
    for kind in (
        "google_storage_bucket_iam_binding",
        "google_storage_bucket_iam_policy",
    ):
        assert not [b for b in _blocks(kind) if "google_storage_bucket.batch" in b]
    project = [b for b in _blocks("google_project_iam_member") if _RUNNER in b]
    assert not [b for b in project if "roles/storage" in b]


def test_an_unconditional_runner_grant_on_the_batch_bucket_cannot_delete() -> None:
    grants = [
        block
        for block in _blocks("google_storage_bucket_iam_member")
        if "google_storage_bucket.batch.name" in block and _RUNNER in block
    ]
    unconditional = [grant for grant in grants if "condition {" not in grant]
    assert len(grants) > len(unconditional) > 0
    for grant in unconditional:
        assert re.search(r'role\s*=\s*"([^"]+)"', grant).group(1) in _NON_DELETING  # type: ignore[union-attr]


def test_every_conditional_runner_grant_is_bound_to_its_tables_prefix() -> None:
    conditional = [
        block
        for block in _blocks("google_storage_bucket_iam_member")
        if "google_storage_bucket.batch.name" in block
        and _RUNNER in block
        and "condition {" in block
    ]
    assert conditional
    for grant in conditional:
        # The expression is built from the row's own prefix, so the table is the truth.
        assert "for_each = local.runner_batch_writes" in grant
        assert "role     = each.value.role" in grant
        assert "resource.name.startsWith(" in grant
        assert "${local.batch_objects}/${each.value.prefix}" in grant


def test_only_the_live_scratch_prefix_carries_a_role_that_can_delete() -> None:
    table = _write_table()
    assert table["sha256/"] == "roles/storage.objectCreator"
    assert {p for p, role in table.items() if role not in _NON_DELETING} == {"jobs/"}
