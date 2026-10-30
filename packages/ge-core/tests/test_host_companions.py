"""Companion hosts: reviewed redirect targets an allowlist carries with their source."""

import pytest

from ge_core.harbor.host_companions import (
    COMPANIONS,
    with_companions,
    with_platform_hosts,
    without_companions,
)
from ge_core.harbor.source_network import build_network_policy


def test_companions_follow_their_host_once():
    """A companion sits right after its host and is not repeated."""
    hosts = with_companions(
        ["pypi.org", "astral.sh", "releases.astral.sh", "github.com"]
    )
    assert hosts == ("pypi.org", "astral.sh", "releases.astral.sh", "github.com")


def test_rustup_installer_carries_its_distribution_host():
    """The Rust installer fetches its binary and toolchain from the static host."""
    assert with_companions(["sh.rustup.rs"]) == (
        "sh.rustup.rs",
        "static.rust-lang.org",
        "index.crates.io",
        "static.crates.io",
    )
    assert "static.rust-lang.org" not in with_companions(["github.com"])


def test_rustup_carries_the_cargo_registry_hosts():
    """Job 83ae9856: `cargo build` got 403 on index.crates.io after a rustup install."""
    hosts = with_companions(["sh.rustup.rs", "github.com"])
    assert {"index.crates.io", "static.crates.io"} <= set(hosts)
    assert "index.crates.io" not in with_companions(["github.com"])


def test_nodesource_carries_the_node_header_host():
    """Job 422cf04d: node-gyp's header tarball on nodejs.org was 403."""
    assert with_companions(["deb.nodesource.com"]) == (
        "deb.nodesource.com",
        "nodejs.org",
    )
    assert "nodejs.org" not in with_companions(["github.com"])


def test_pytorch_index_carries_its_wheel_host():
    """The PyTorch CPU index names wheels on its own distribution host."""
    assert with_companions(["download.pytorch.org"]) == (
        "download.pytorch.org",
        "download-r2.pytorch.org",
    )
    assert "download-r2.pytorch.org" not in with_companions(["github.com"])


@pytest.mark.parametrize(
    ("parent", "companion"),
    [
        (parent, companion)
        for parent, values in COMPANIONS.items()
        for companion in values
    ],
)
def test_only_attached_companions_are_removed(parent, companion):
    """A standalone host survives; a parent and its companion compare as the parent."""
    assert without_companions(iter([companion, "example.com", companion])) == [
        companion,
        "example.com",
        companion,
    ]
    assert without_companions(iter([companion, "example.com", parent])) == [
        "example.com",
        parent,
    ]


@pytest.mark.parametrize("host", sorted(COMPANIONS))
def test_every_companion_is_a_valid_exact_build_host(host):
    """Rows obey the build allowlist's own hostname rule, so none can widen it."""
    policy = build_network_policy(
        {"mode": "allowlist", "allowed_hosts": [host, *COMPANIONS[host]]}
    )
    assert set(COMPANIONS[host]) <= set(policy.allowed_hosts)


def test_a_platform_build_host_in_a_setup_list_is_kept():
    """Build-only hosts never join setup lists, so an explicit one is the user's own."""
    assert without_companions(["dl.google.com", "example.com"]) == [
        "dl.google.com",
        "example.com",
    ]


def test_a_platform_host_brings_its_companions() -> None:
    """Codex, PR 1298: a build reaches NodeSource without listing it, so node-gyp's
    `nodejs.org` must follow from the platform list too."""
    assert "nodejs.org" in with_platform_hosts(["github.com"])
