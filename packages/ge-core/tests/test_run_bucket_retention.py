"""453: the buckets that hold finished runs never delete them."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
# Every Terraform file that declares a bucket a lane ships run folders into.
RUN_BUCKETS = ("infra/gcpbatch/main.tf", "infra/awsbatch/region/main.tf")


@pytest.mark.parametrize("path", RUN_BUCKETS)
def test_a_run_bucket_has_no_rule_that_deletes_objects(path: str) -> None:
    text = (ROOT / path).read_text()
    # GCS: a lifecycle_rule whose action is Delete. S3: an expiration block.
    deletes = re.findall(r'type\s*=\s*"Delete"', text) + re.findall(
        r"\b(?:noncurrent_version_)?expiration\s*\{", text
    )
    assert deletes == [], f"{path} deletes objects from a bucket that is the run record"


def test_the_gcp_run_bucket_keeps_a_deleted_object_recoverable_for_90_days() -> None:
    """454: whatever deletes or overwrites an object, it stays restorable."""
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    bucket = re.search(
        r'resource "google_storage_bucket" "batch" \{.*?\n\}', text, re.S
    )
    assert bucket is not None
    window = re.search(
        r"soft_delete_policy\s*\{\s*retention_duration_seconds\s*=\s*(\d+)",
        bucket.group(0),
    )
    assert window is not None, "the batch bucket declares no soft-delete window"
    assert int(window.group(1)) == 90 * 24 * 60 * 60
