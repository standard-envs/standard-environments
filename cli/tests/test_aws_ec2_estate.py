"""The AWS estate for the EC2 lane declares only free definitions (plan U4, KTD10)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "infra/aws-ec2"

#: Everything the lane may own in AWS: no network, NAT, storage, registry or profile.
ALLOWED = {
    "aws_default_vpc",
    "aws_security_group",
    "aws_vpc_security_group_ingress_rule",
    "aws_vpc_security_group_egress_rule",
    "aws_ec2_instance_metadata_defaults",
    "aws_iam_role",
    "aws_iam_role_policy",
}


def _declared(kind: str) -> set[str]:
    """Return the AWS types the module declares as `resource` or `data`."""
    found: set[str] = set()
    for path in MODULE.glob("*.tf"):
        found |= set(re.findall(rf'^{kind} "(aws_[a-z0-9_]+)"', path.read_text(), re.M))
    return found


def test_the_estate_declares_only_allowed_aws_resources() -> None:
    """Plan U4: a VPC, subnet, NAT, EIP, bucket, registry or profile is refused."""
    declared = _declared("resource")
    assert declared, "infra/aws-ec2 declares no AWS resources"
    assert declared <= ALLOWED, sorted(declared - ALLOWED)


def test_the_estate_keeps_state_in_the_gcs_backend() -> None:
    """No S3 state bucket comes back: the module's backend is the shared GCS one."""
    versions = (MODULE / "versions.tf").read_text()
    assert re.search(r'backend "gcs" \{\s*prefix\s*=\s*"aws-ec2"', versions)


def test_the_lane_tag_and_bounds_come_from_the_shared_file() -> None:
    """Codex PR 617: the tag, sizes and disk cap are stated once, in ec2_lane.json."""
    main = (MODULE / "main.tf").read_text()
    assert "packages/ge-core/src/ge_core/ec2_lane.json" in main
    assert "ge:managed" not in main and "m7i-flex" not in main
