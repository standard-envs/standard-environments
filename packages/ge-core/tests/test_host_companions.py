"""Companion hosts: reviewed redirect targets an allowlist carries with their source."""

import pytest

from ge_core.harbor.host_companions import COMPANIONS, with_companions
from ge_core.harbor.source_network import build_network_policy


def test_companions_follow_their_host_once():
    """A companion sits right after its host and is not repeated."""
    hosts = with_companions(
        ["pypi.org", "astral.sh", "releases.astral.sh", "github.com"]
    )
    assert hosts == ("pypi.org", "astral.sh", "releases.astral.sh", "github.com")


@pytest.mark.parametrize("host", sorted(COMPANIONS))
def test_every_companion_is_a_valid_exact_build_host(host):
    """Rows obey the build allowlist's own hostname rule, so none can widen it."""
    policy = build_network_policy(
        {"mode": "allowlist", "allowed_hosts": [host, *COMPANIONS[host]]}
    )
    assert set(COMPANIONS[host]) <= set(policy.allowed_hosts)
