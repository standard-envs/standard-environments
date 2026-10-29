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

#: Hosts a listed host sends clients on to: a redirect seen with
#: `curl -sIL --max-redirs 5` (#1264) or a download its own script or index names
#: (jobs 6d85aa64, a7485c25).
COMPANIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "astral.sh": ("releases.astral.sh",),
        # rustup-init downloads from static.rust-lang.org (403 behind sh.rustup.rs).
        "sh.rustup.rs": ("static.rust-lang.org",),
        # The cpu wheel index at download.pytorch.org links 1255 files on this host.
        "download.pytorch.org": ("download-r2.pytorch.org",),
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
    """*hosts* minus every companion, so lists from before and after a row compare."""
    added = {c for row in COMPANIONS.values() for c in row} | set(BUILD_PLATFORM_HOSTS)
    return [host for host in hosts if host not in added]
