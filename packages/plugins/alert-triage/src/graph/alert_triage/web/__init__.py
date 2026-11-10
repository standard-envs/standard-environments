"""One public web page's answer, read for an alert about a site: status, redirect target,
and the canonical link and robots rules a search engine reads. Never a page body."""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

_CANONICAL = re.compile(r"""<link\b[^>]*\brel=["']?canonical["']?[^>]*>""", re.I)
_ROBOTS = re.compile(r"""<meta\b[^>]*\bname=["']?(?:robots|googlebot)["']?[^>]*>""", re.I)
#: A robots.txt path rule with a wildcard, which RobotFileParser reads literally and Google does not.
_WILDCARD = re.compile(r"^\s*(?:dis)?allow\s*:[^#\n]*[*$]", re.I | re.M)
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
    """Reads public pages of the alert source's sites only: any other host, or one that resolves to a
    private, loopback or link-local address (the metadata server among them), is refused."""

    def __init__(
        self,
        *,
        sites: Sequence[str],
        transport: httpx.BaseTransport | None = None,
        resolve: Callable[[str], list[str]] | None = None,
    ) -> None:
        """Bind the hosts it may read (each site and its subdomains), the transport and the resolver."""
        self._sites = tuple(site.lower() for site in sites)
        self._http = httpx.Client(transport=transport, timeout=20.0, follow_redirects=False)
        self._resolve = resolve or (lambda host: [str(info[4][0]) for info in socket.getaddrinfo(host, None)])

    def _get(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        """GET an http(s) URL whose host's every address is public, connecting to the address
        checked (with the original Host and TLS name) so a second lookup cannot rebind it."""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise WebError(f"only http and https URLs are read, not {url!r}")
        if not any(parts.hostname == site or parts.hostname.endswith(f".{site}") for site in self._sites):
            raise WebError(f"{parts.hostname} is not one of this source's sites (Settings › Plugins)")
        try:
            addresses = self._resolve(parts.hostname)
        except OSError as error:
            raise WebError(f"{parts.hostname} does not resolve: {error}") from error
        if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
            raise WebError(f"{parts.hostname} is not a public host")
        address = addresses[0] if ipaddress.ip_address(addresses[0]).version == 4 else f"[{addresses[0]}]"
        port = f":{parts.port}" if parts.port else ""
        pinned = parts._replace(netloc=f"{address}{port}").geturl()
        sent = {**(headers or {}), "Host": f"{parts.hostname}{port}"}
        tls = {"sni_hostname": parts.hostname} if parts.scheme == "https" else {}
        return self._http.get(pinned, headers=sent, extensions=tls)

    def _googlebot_allowed(self, url: str) -> bool | None:
        """What the host's live robots.txt says for Googlebot, following its redirects as Googlebot does
        (five hops, public hosts only): no file (4xx but 429) allows all, and any other non-200 is unknown."""
        parts = urlsplit(url)
        where = f"{parts.scheme}://{parts.netloc}/robots.txt"
        try:
            for _ in range(6):  # the first request plus five redirects
                answer = self._get(where)
                if answer.status_code not in (301, 302, 307, 308) or "location" not in answer.headers:
                    break
                where = urljoin(where, answer.headers["location"])
        except (httpx.HTTPError, WebError):
            return None
        if 400 <= answer.status_code < 500 and answer.status_code != 429:  # Google reads 429 as a 5xx
            return True
        if answer.status_code != 200:
            return None
        if _WILDCARD.search(answer.text):
            return None  # Google matches `*` and `$` and this parser does not, so say nothing
        rules = RobotFileParser()
        rules.parse(answer.text.splitlines())
        return rules.can_fetch("Googlebot", url)

    def status(self, url: str) -> dict[str, Any]:
        """The page's status and, without following it, where a redirect points; for HTML,
        the canonical link and robots rules from the page and its headers."""
        try:
            response = self._get(url, headers={"User-Agent": "alert-triage-url-check"})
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
            # Google combines every robots and googlebot tag, so a noindex in any one of them counts.
            rules = [hit.group(1) for tag in _ROBOTS.finditer(html) if (hit := _CONTENT.search(tag.group(0)))]
            found["robots"] = ", ".join(rules) or None
        return found
