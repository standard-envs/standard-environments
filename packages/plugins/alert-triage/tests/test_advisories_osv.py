import json

import httpx
import pytest
from alert_triage.advisories import OSVClient, OSVError
from alert_triage.advisories.osv import _ranges, lowest_clear_version
from at_support import DATA

PROBES = DATA / "osv"
QUERY = json.loads((PROBES / "query-undici-7.30.0.json").read_text())


def _client(handler) -> OSVClient:
    """An OSV client whose calls go to `handler` instead of the network."""
    return OSVClient(base_url="https://o.test", transport=httpx.MockTransport(handler))


def test_it_reads_the_recorded_query():
    """It reads the recorded query."""
    found = _client(lambda request: httpx.Response(200, json=QUERY)).affecting("undici", "npm", "7.30.0")
    assert len(found) == 8
    assert found[0].aliases == ("CVE-2026-109383",)
    assert found[0].ranges == (("4.0.0", "6.29.1"), ("7.0.0", "7.30.1"), ("8.0.0", "8.12.2"))


def test_the_floor_clears_every_advisory_on_the_version():
    """The floor clears every advisory on the version."""
    found = _client(lambda request: httpx.Response(200, json=QUERY)).affecting("undici", "npm", "7.30.0")
    assert lowest_clear_version("7.30.0", found) == "7.30.1"


def test_an_advisory_with_no_fix_leaves_no_clear_version():
    # On ip 2.0.0, GHSA-78xj is fixed in 2.0.1 but GHSA-2p57 only has a last_affected.
    """An advisory with no fix leaves no clear version."""
    body = json.loads((PROBES / "query-ip-2.0.0.json").read_text())
    found = _client(lambda request: httpx.Response(200, json=body)).affecting("ip", "npm", "2.0.0")
    assert lowest_clear_version("2.0.0", found) is None


def test_it_follows_the_page_token_to_the_last_page():
    """It follows the page token to the last page."""
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each request body; send three advisories and a page token first, the rest after."""
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(200, json={"vulns": QUERY["vulns"][:3], "next_page_token": "P:recorded-shape"})
        return httpx.Response(200, json={"vulns": QUERY["vulns"][3:]})

    found = _client(handler).affecting("undici", "npm", "7.30.0")
    assert len(found) == 8
    assert "page_token" not in bodies[0]
    assert bodies[1]["page_token"] == "P:recorded-shape"


def test_a_refusal_carries_the_apis_message():
    """A refusal carries the apis message."""
    body = json.loads((PROBES / "vuln-missing.json").read_text())
    client = _client(lambda request: httpx.Response(404, json=body))
    with pytest.raises(OSVError, match="Vulnerability not found"):
        client.affecting("undici", "npm", "7.30.0")


def test_another_package_in_the_record_is_left_out():
    """Another package in the record is left out."""
    raw = {
        "affected": [
            {
                "package": {"name": "other"},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "1"}]}],
            },
            {
                "package": {"name": "undici"},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "7.0.0"}]}],
            },
        ]
    }
    assert _ranges(raw, "undici") == (("7.0.0", None),)
