"""The URL check triage runs for an alert about a site, over the answers standardenvs.com
gave on 2026-11-10: a redirect is reported, not followed, and only public hosts are read."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from alert_triage.web import WebClient, WebError

PAGE = '<!doctype html><html><head><link rel="canonical" href="https://standardenvs.com/"></head><body>x</body></html>'
#: Cloudflare's managed robots.txt as the apex served it on 2026-11-10: comments only, so all may crawl.
ROBOTS = (Path(__file__).parent / "data" / "web-robots-standardenvs.txt").read_text()


def _site(request: httpx.Request) -> httpx.Response:
    """Answer as the live site did: http and www 301 to the same path on the https apex, which serves it."""
    apex = request.url.scheme == "https" and request.headers["host"] == "standardenvs.com"
    if apex and request.url.path == "/robots.txt":
        return httpx.Response(200, headers={"content-type": "text/plain; charset=utf-8"}, text=ROBOTS)
    if apex:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=PAGE)
    target = f"https://standardenvs.com{request.url.path}"
    return httpx.Response(301, headers={"location": target, "content-type": "text/html; charset=UTF-8"})


def _client(addresses: list[str] | None = None) -> WebClient:
    """A client on the recorded site whose hosts resolve to `addresses` (a public one by default)."""
    sites = ("standardenvs.com", "metadata.google.internal", "localhost", "intranet.example", "mixed.example")
    return WebClient(
        sites=sites, transport=httpx.MockTransport(_site), resolve=lambda host: addresses or ["104.21.32.1"]
    )


def test_a_redirect_is_reported_with_where_it_points():
    """The http page's 301 is the answer; the target is not fetched."""
    found = _client().status("http://www.standardenvs.com/")
    assert found == {
        "url": "http://www.standardenvs.com/",
        "status": 301,
        "location": "https://standardenvs.com/",
        "x_robots_tag": None,
        "googlebot_allowed": True,  # its robots.txt redirects to the apex's, which Googlebot follows
    }


def test_a_page_reports_its_canonical_link():
    """The apex serves its page and names itself canonical, with no robots rule."""
    found = _client().status("https://standardenvs.com/")
    assert found["status"] == 200 and found["canonical"] == "https://standardenvs.com/" and found["robots"] is None


@pytest.mark.parametrize(
    ("url", "addresses"),
    [
        ("http://metadata.google.internal/computeMetadata/v1/", ["169.254.169.254"]),
        ("http://localhost:8001/", ["127.0.0.1"]),
        ("http://intranet.example/", ["10.0.0.5"]),
        ("https://mixed.example/", ["104.21.32.1", "192.168.1.4"]),
        ("file:///etc/passwd", None),
    ],
)
def test_a_url_that_is_not_a_public_web_page_is_refused(url: str, addresses: list[str] | None):
    """Email text names the URL, so a private, loopback or link-local host is never read."""
    with pytest.raises(WebError):
        _client(addresses).status(url)


def test_a_robots_txt_rule_that_blocks_googlebot_is_reported():
    """Search Console's "Blocked by robots.txt" comes from the live file, which a meta tag does not show."""

    def answer(request: httpx.Request) -> httpx.Response:
        """robots.txt keeps Googlebot out of /private/; every page answers 200."""
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=PAGE)

    client = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(answer), resolve=lambda host: ["104.21.32.1"]
    )
    assert client.status("https://standardenvs.com/private/a")["googlebot_allowed"] is False
    assert client.status("https://standardenvs.com/")["googlebot_allowed"] is True


@pytest.mark.parametrize(("code", "allowed"), [(404, True), (429, None), (503, None)])
def test_a_robots_txt_error_is_read_as_google_reads_it(code: int, allowed: bool | None):
    """Google reads a 4xx robots.txt as no rules, except 429, which like a 5xx is unknown."""

    def answer(request: httpx.Request) -> httpx.Response:
        """robots.txt answers `code`; the page answers 200."""
        if request.url.path == "/robots.txt":
            return httpx.Response(code)
        return httpx.Response(200, headers={"content-type": "text/html"}, text=PAGE)

    client = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(answer), resolve=lambda host: ["104.21.32.1"]
    )
    assert client.status("https://standardenvs.com/")["googlebot_allowed"] is allowed


@pytest.mark.parametrize(("hops", "allowed"), [(5, False), (6, None)])
def test_robots_txt_is_read_through_five_redirects(hops: int, allowed: bool | None):
    """Googlebot follows five robots.txt redirects, so a file five hops away is read and a sixth is unknown."""

    def answer(request: httpx.Request) -> httpx.Response:
        """robots.txt redirects `hops` times, /robots.txt to /r1 and on, then blocks every crawler."""
        if request.url.path == "/robots.txt" or request.url.path.startswith("/r"):
            step = 0 if request.url.path == "/robots.txt" else int(request.url.path.removeprefix("/r"))
            if step < hops:
                return httpx.Response(301, headers={"location": f"/r{step + 1}"})
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=PAGE)

    client = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(answer), resolve=lambda host: ["104.21.32.1"]
    )
    assert client.status("https://standardenvs.com/")["googlebot_allowed"] is allowed


def test_the_request_goes_to_the_address_that_was_checked():
    """A host that answers public for the check and private after (DNS rebinding) never reaches the private one."""
    answers = iter([["104.21.32.1"], ["169.254.169.254"], ["169.254.169.254"], ["169.254.169.254"]])
    seen: list[tuple[str, str | None, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Record where each request was sent, under which Host and TLS name."""
        seen.append((request.url.host, request.headers.get("host"), request.extensions.get("sni_hostname")))
        return httpx.Response(404)

    client = WebClient(
        sites=("rebind.example",), transport=httpx.MockTransport(answer), resolve=lambda host: next(answers)
    )
    client.status("https://rebind.example/")
    assert seen[0] == ("104.21.32.1", "rebind.example", "rebind.example")
    assert all(sent == "104.21.32.1" for sent, _, _ in seen)


def test_only_the_sources_sites_are_read():
    """A host outside the alert source's sites is refused before any lookup, subdomains of a site allowed."""
    client = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(_site), resolve=lambda host: ["104.21.32.1"]
    )
    assert client.status("https://www.standardenvs.com/")["status"] == 301
    with pytest.raises(WebError, match="not one of this source's sites"):
        client.status("https://attacker.example/?d=secret")


@pytest.mark.parametrize(
    "head",
    [
        '<meta name="googlebot" content="noindex">',
        '<meta name="robots" content="max-snippet:50"><meta name="robots" content="noindex">',
    ],
)
def test_every_robots_and_googlebot_meta_tag_is_read(head: str):
    """Google combines every robots and googlebot tag, so a noindex in any of them is reported."""
    page = f"<!doctype html><html><head>{head}</head><body>x</body></html>"

    def answer(request: httpx.Request) -> httpx.Response:
        """No robots.txt; the page carries `head`."""
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, text=page)

    client = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(answer), resolve=lambda host: ["104.21.32.1"]
    )
    assert "noindex" in client.status("https://standardenvs.com/")["robots"]


def test_a_robots_txt_wildcard_rule_is_unknown():
    """Python's parser reads `*` literally where Google matches any path, so such a file proves nothing."""

    def answer(request: httpx.Request) -> httpx.Response:
        """robots.txt keeps Googlebot off every query URL with a wildcard; pages answer 200."""
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /*?\n")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=PAGE)

    client = WebClient(
        sites=("standardenvs.com",), transport=httpx.MockTransport(answer), resolve=lambda host: ["104.21.32.1"]
    )
    assert client.status("https://standardenvs.com/search?q=a")["googlebot_allowed"] is None
