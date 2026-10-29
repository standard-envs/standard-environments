"""Hosts an installer's host sends clients on to, which an allowlist must carry too."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

__all__ = [
    "BUILD_PLATFORM_HOSTS",
    "COMPANIONS",
    "with_companions",
    "with_platform_hosts",
    "without_companions",
]

#: Observed installer redirects and first-party downloads; each row names the
#: host an installer actually reaches, never a general wildcard.
COMPANIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "astral.sh": ("releases.astral.sh",),
        "download.pytorch.org": ("download-r2.pytorch.org",),
        "sh.rustup.rs": ("static.rust-lang.org",),
    }
)
#: Reached by source builds whatever the task lists, never by agent setup: 403 in job
#: a41886a8 (Chrome's apt repository, NodeSource's). The grpc host is inferred from
#: npm metadata for 8fbe2428's ECONNRESET and is confirmed by re-running that job.
BUILD_PLATFORM_HOSTS: tuple[str, ...] = (
    "dl.google.com",
    "deb.nodesource.com",
    "node-precompiled-binaries.grpc.io",
)


def with_companions(hosts: Iterable[str]) -> tuple[str, ...]:
    """*hosts* in order, each followed by its companions, without duplicates."""
    out: dict[str, None] = {}
    for host in hosts:
        out[host] = None
        out.update(dict.fromkeys(COMPANIONS.get(host, ())))
    return tuple(out)


def with_platform_hosts(hosts: Iterable[str]) -> tuple[str, ...]:
    """*hosts* with their companions, then the hosts every source build may reach."""
    return tuple(dict.fromkeys([*with_companions(hosts), *BUILD_PLATFORM_HOSTS]))


def without_companions(hosts: Iterable[str]) -> list[str]:
    """Remove companions only when their parent is also present, and the platform build
    hosts every list carries, so lists from before and after a row compare."""
    ordered = list(hosts)
    present = set(ordered)
    added = {c for parent, row in COMPANIONS.items() if parent in present for c in row}
    added |= set(BUILD_PLATFORM_HOSTS)
    return [host for host in ordered if host not in added]
