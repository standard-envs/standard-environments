"""One public web page's answer, read for an alert about a site: status, redirect target,
and the canonical link and robots rules a search engine reads. Never a page body."""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

_CANONICAL = re.compile(r"""<link\b[^>]*\brel=["']?canonical["']?[^>]*>""", re.I)
_ROBOTS = re.compile(r"""<meta\b[^>]*\bname=["']?robots["']?[^>]*>""", re.I)
_HREF = re.compile(r"""\bhref=["']([^"'>]+)""", re.I)
_CONTENT = re.compile(r"""\bcontent=["']([^"'>]+)""", re.I)


class WebError(ValueError):
    """A URL the tool will not fetch, or a page that did not answer."""


def _attribute(tag: re.Pattern[str], value: re.Pattern[str], html: str) -> str | None:
    """The first matching tag's attribute value, if any."""
    found = tag.search(html)
    picked = value.search(found.group(0)) if found else None
    return picked.group(1) if picked else None


class WebClient:
    """Reads public pages only: a host that resolves to a private, loopback or link-local
    address (the metadata server among them) is refused, since URLs come from email text."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        resolve: Callable[[str], list[str]] | None = None,
    ) -> None:
        """Bind the HTTP transport and the resolver the address check uses."""
        self._http = httpx.Client(transport=transport, timeout=20.0, follow_redirects=False)
        self._resolve = resolve or (lambda host: [str(info[4][0]) for info in socket.getaddrinfo(host, None)])

    def _public(self, url: str) -> None:
        """Refuse anything but http(s) to a host whose every address is public."""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise WebError(f"only http and https URLs are read, not {url!r}")
        try:
            addresses = self._resolve(parts.hostname)
        except OSError as error:
            raise WebError(f"{parts.hostname} does not resolve: {error}") from error
        # httpx resolves again, so a host rebinding between the two lookups is not pinned: the
        # URLs come from DMARC-verified Google and Aikido mail, and the metadata server refuses a
        # request without its Metadata-Flavor header, which this client never sends.
        if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
            raise WebError(f"{parts.hostname} is not a public host")

    def _googlebot_allowed(self, url: str) -> bool | None:
        """What the host's live robots.txt says for Googlebot: no file (4xx) allows all, and
        any other answer that is not a 200 is unknown."""
        parts = urlsplit(url)
        try:
            answer = self._http.get(f"{parts.scheme}://{parts.netloc}/robots.txt")
        except httpx.HTTPError:
            return None
        if 400 <= answer.status_code < 500:
            return True
        if answer.status_code != 200:
            return None
        rules = RobotFileParser()
        rules.parse(answer.text.splitlines())
        return rules.can_fetch("Googlebot", url)

    def status(self, url: str) -> dict[str, Any]:
        """The page's status and, without following it, where a redirect points; for HTML,
        the canonical link and robots rules from the page and its headers."""
        self._public(url)
        try:
            response = self._http.get(url, headers={"User-Agent": "alert-triage-url-check"})
        except httpx.HTTPError as error:
            raise WebError(f"{url} did not answer: {type(error).__name__}") from error
        location = response.headers.get("location")
        found: dict[str, Any] = {
            "url": url,
            "status": response.status_code,
            "location": urljoin(url, location) if location else None,
            "x_robots_tag": response.headers.get("x-robots-tag"),
            "googlebot_allowed": self._googlebot_allowed(url),
        }
        if "html" in response.headers.get("content-type", "") and response.status_code == 200:
            # No size cap: no page this reads has measured too large, and caps need a measured
            # reason (the principal's rule); the pages are the sites alert mail is about.
            html = response.text
            canonical = _attribute(_CANONICAL, _HREF, html)
            found["canonical"] = urljoin(url, canonical) if canonical else None
            found["robots"] = _attribute(_ROBOTS, _CONTENT, html)
        return found
