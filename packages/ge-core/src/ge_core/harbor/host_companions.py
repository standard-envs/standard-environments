"""Hosts an installer's host sends clients on to, which an allowlist must carry too."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

__all__ = ["COMPANIONS", "with_companions", "without_companions"]

#: Observed installer redirects and first-party downloads; each row names the
#: host an installer actually reaches, never a general wildcard.
COMPANIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "astral.sh": ("releases.astral.sh",),
        "download.pytorch.org": ("download-r2.pytorch.org",),
        "sh.rustup.rs": ("static.rust-lang.org",),
    }
)


def with_companions(hosts: Iterable[str]) -> tuple[str, ...]:
    """*hosts* in order, each followed by its companions, without duplicates."""
    out: dict[str, None] = {}
    for host in hosts:
        out[host] = None
        out.update(dict.fromkeys(COMPANIONS.get(host, ())))
    return tuple(out)


def without_companions(hosts: Iterable[str]) -> list[str]:
    """Remove companions only when their parent is also present."""
    ordered = list(hosts)
    present = set(ordered)
    added = {c for parent, row in COMPANIONS.items() if parent in present for c in row}
    return [host for host in ordered if host not in added]
