"""454: a Batch VM's identity can never delete or overwrite a stored run tree."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MAIN_TF = ROOT / "infra/gcpbatch/main.tf"
#: Roles that hold `storage.objects.delete`, which is also what an overwrite needs.
_CAN_DELETE = ("objectAdmin", "objectUser", "storage.admin", "legacyObjectOwner")


def _runner_grants_on_the_batch_bucket(text: str) -> list[str]:
    blocks = re.findall(
        r'resource "google_storage_bucket_iam_member" "[^"]+" \{.*?\n\}', text, re.S
    )
    return [
        block
        for block in blocks
        if "google_storage_bucket.batch.name" in block
        and "google_service_account.runner.email" in block
    ]


def test_the_only_unconditional_runner_grant_is_read_only() -> None:
    grants = _runner_grants_on_the_batch_bucket(MAIN_TF.read_text())
    unconditional = [grant for grant in grants if "condition {" not in grant]
    assert len(grants) > len(unconditional) > 0
    assert all('"roles/storage.objectViewer"' in grant for grant in unconditional)


def test_a_role_that_can_delete_is_never_granted_on_the_stored_trees() -> None:
    text = MAIN_TF.read_text()
    rows = re.findall(r'(\w+)\s*=\s*\{ role = "([^"]+)", prefix = "([^"]+)" \}', text)
    assert rows, "the runner's write grants are no longer a prefix table"
    by_prefix = {prefix: role for _name, role, prefix in rows}
    assert by_prefix["sha256/"] == "roles/storage.objectCreator"
    deleters = {p for p, role in by_prefix.items() if role.endswith(_CAN_DELETE)}
    assert deleters == {"jobs/"}
