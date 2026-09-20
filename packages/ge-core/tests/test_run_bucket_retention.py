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
