"""The URL check triage runs for an alert about a site, over the answers standardenvs.com
gave on 2026-11-10: a redirect is reported, not followed, and only public hosts are read."""

from __future__ import annotations

import httpx
import pytest
from alert_triage.web import WebClient, WebError

PAGE = '<!doctype html><html><head><link rel="canonical" href="https://standardenvs.com/"></head><body>x</body></html>'


def _site(request: httpx.Request) -> httpx.Response:
    """Answer as the live site did: http and www 301 to the https apex, which serves the page."""
    if str(request.url) == "https://standardenvs.com/":
        return httpx.Response(200, headers={"content-type": "text/html"}, text=PAGE)
    return httpx.Response(
        301, headers={"location": "https://standardenvs.com/", "content-type": "text/html; charset=UTF-8"}
    )


def _client(addresses: list[str] | None = None) -> WebClient:
    """A client on the recorded site whose hosts resolve to `addresses` (a public one by default)."""
    return WebClient(transport=httpx.MockTransport(_site), resolve=lambda host: addresses or ["104.21.32.1"])


def test_a_redirect_is_reported_with_where_it_points():
    """The http page's 301 is the answer; the target is not fetched."""
    found = _client().status("http://www.standardenvs.com/")
    assert found == {
        "url": "http://www.standardenvs.com/",
        "status": 301,
        "location": "https://standardenvs.com/",
        "x_robots_tag": None,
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
