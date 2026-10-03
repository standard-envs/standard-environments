"""infra/temporal/provision.sh: what the Temporal VM's provisioning must keep true."""

from __future__ import annotations

from pathlib import Path

PROVISION = Path(__file__).resolve().parents[3] / "infra" / "temporal" / "provision.sh"


def test_tailscale_never_takes_over_the_vms_dns() -> None:
    """On 2026-10-03 a live migration wedged tailscaled, whose MagicDNS was the VM's
    only resolver, so the Cloud SQL proxy could not resolve sqladmin.googleapis.com."""
    script = PROVISION.read_text()

    joined = "--hostname ge-temporal --accept-dns=false"
    assert f'"${{bin}}/tailscale" up --authkey "${{key}}" {joined}' in script
    # An already-joined VM is corrected too, since `up` runs only on first join.
    assert '"${bin}/tailscale" set --accept-dns=false' in script
