"""Thin OSV.dev reader built against recorded live responses."""

import re
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://api.osv.dev"


class OSVError(RuntimeError):
    """OSV.dev refused a request; the message is the API's own."""


@dataclass(frozen=True)
class Advisory:
    """One advisory against a package: its IDs, severity and the version ranges it covers."""

    id: str
    aliases: tuple[str, ...]
    summary: str
    severity: str | None
    published: str
    ranges: tuple[tuple[str | None, str | None], ...]


def _ranges(raw: dict[str, Any], package: str) -> tuple[tuple[str | None, str | None], ...]:
    """Pair each `introduced` with the `fixed` that closes it, for this package only."""
    pairs: list[tuple[str | None, str | None]] = []
    for affected in raw.get("affected", []):
        if affected["package"]["name"] != package:
            continue
        for version_range in affected.get("ranges", []):
            if version_range["type"] == "GIT":
                continue
            opened = None
            for event in version_range["events"]:
                if "introduced" in event:
                    if opened is not None:
                        pairs.append((opened, None))
                    opened = event["introduced"]
                elif "fixed" in event:
                    pairs.append((opened, event["fixed"]))
                    opened = None
            if opened is not None:
                pairs.append((opened, None))
    return tuple(pairs)


def _advisory(raw: dict[str, Any], package: str) -> Advisory:
    """Build an Advisory from one OSV record."""
    return Advisory(
        id=raw["id"],
        aliases=tuple(raw.get("aliases", [])),
        summary=raw.get("summary", ""),
        severity=raw.get("database_specific", {}).get("severity"),
        published=raw.get("published", ""),
        ranges=_ranges(raw, package),
    )


def _numbers(version: str) -> tuple[int, ...]:
    """Reduce a version to its numbers, which is enough to order releases of one line."""
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def lowest_clear_version(version: str, advisories: list[Advisory]) -> str | None:
    """Pick the highest `fixed` among the ranges holding `version`; None if any has no fix."""
    holding = [
        fixed
        for advisory in advisories
        for introduced, fixed in advisory.ranges
        if _numbers(introduced or "0") <= _numbers(version) and (fixed is None or _numbers(version) < _numbers(fixed))
    ]
    known = [fixed for fixed in holding if fixed is not None]
    return max(known, key=_numbers) if known and len(known) == len(holding) else None


class OSVClient:
    """Read OSV.dev, which needs no key; the base URL points at a fake in evals."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Connect to `base_url`; `transport` replaces the network in tests."""
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=30.0)

    def close(self) -> None:
        """Release the connection pool."""
        self._http.close()

    def affecting(self, package: str, ecosystem: str, version: str) -> list[Advisory]:
        """List every advisory that affects one version of a package, across all pages."""
        body: dict[str, Any] = {
            "package": {"name": package, "ecosystem": ecosystem},
            "version": version,
        }
        found: list[Advisory] = []
        while True:
            response = self._http.post("/v1/query", json=body)
            if response.status_code != 200:
                raise OSVError(response.json().get("message", response.text))
            page = response.json()
            found.extend(_advisory(raw, package) for raw in page.get("vulns", []))
            if not page.get("next_page_token"):
                return found
            body["page_token"] = page["next_page_token"]
