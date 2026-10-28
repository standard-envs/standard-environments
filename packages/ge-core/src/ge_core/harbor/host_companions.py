"""Hosts an installer's host sends clients on to, which an allowlist must carry too."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

__all__ = ["COMPANIONS", "with_companions", "without_companions"]

#: Redirects seen with `curl -sIL --max-redirs 5`; add a row only after seeing one.
#: Probe: .notes/scratch/2026-10-28-egress-install/companion-probe.txt.
COMPANIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"astral.sh": ("releases.astral.sh",)}
)


def with_companions(hosts: Iterable[str]) -> tuple[str, ...]:
    """*hosts* in order, each followed by its companions, without duplicates."""
    out: dict[str, None] = {}
    for host in hosts:
        out[host] = None
        out.update(dict.fromkeys(COMPANIONS.get(host, ())))
    return tuple(out)


def without_companions(hosts: Iterable[str]) -> list[str]:
    """*hosts* minus every companion, so lists from before and after a row compare."""
    added = {c for row in COMPANIONS.values() for c in row}
    return [host for host in hosts if host not in added]
