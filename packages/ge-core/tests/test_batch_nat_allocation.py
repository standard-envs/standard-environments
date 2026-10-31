"""Batch VMs' Cloud NAT grows ports per VM instead of dropping agent connections."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _batch_nat() -> str:
    """Return the `google_compute_router_nat` block for the Batch subnets."""
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    block = re.search(
        r'resource "google_compute_router_nat" "nat" \{.*?\n\}', text, re.S
    )
    assert block is not None
    return block.group(0)


def test_the_batch_nat_allocates_ports_dynamically() -> None:
    """2026-10-01: the static 64-port default dropped ~3,300 api.anthropic.com
    connections a day from agent VMs (`allocation_status: DROPPED`)."""
    nat = _batch_nat()
    assert re.search(r"enable_dynamic_port_allocation\s*=\s*true", nat)
    assert re.search(r"enable_endpoint_independent_mapping\s*=\s*false", nat)
    low = re.search(r"min_ports_per_vm\s*=\s*(\d+)", nat)
    high = re.search(r"max_ports_per_vm\s*=\s*(\d+)", nat)
    assert low is not None and high is not None
    assert int(low.group(1)) >= 64
    assert int(high.group(1)) >= 4096


def test_a_vm_starts_with_ports_for_a_package_install() -> None:
    """2026-10-30: five `npm install` VMs lost 78,710 packets to the registry as
    OUT_OF_RESOURCES at 384 to 2,043 ports, because doubling from 64 lags a burst."""
    nat = _batch_nat()
    low = re.search(r"min_ports_per_vm\s*=\s*(\d+)", nat)
    high = re.search(r"max_ports_per_vm\s*=\s*(\d+)", nat)
    assert low is not None and high is not None
    assert int(low.group(1)) >= 4096
    assert int(high.group(1)) == 65536
