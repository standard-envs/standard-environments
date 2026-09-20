"""454: a Batch VM's identity can never delete or overwrite a stored run tree."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MAIN_TF = ROOT / "infra/gcpbatch/main.tf"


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


def test_every_runner_grant_on_the_batch_bucket_is_scoped_to_a_prefix() -> None:
    grants = _runner_grants_on_the_batch_bucket(MAIN_TF.read_text())
    assert grants, "the runner has no grant on the batch bucket at all"
    assert all("condition {" in grant for grant in grants)


def test_the_stored_trees_prefix_never_carries_a_role_that_can_delete() -> None:
    text = MAIN_TF.read_text()
    rows = dict(
        re.findall(r'(\w+)\s*=\s*\{ role = "([^"]+)", prefix = "sha256/" \}', text)
    )
    # objectViewer reads, objectCreator creates; neither holds storage.objects.delete.
    assert rows == {
        "trees_read": "roles/storage.objectViewer",
        "trees_create": "roles/storage.objectCreator",
    }
