"""An "already handled" verdict stands only with proof in code; otherwise the alert goes on to a fix."""

from __future__ import annotations

import asyncio
import json

import pytest
from alert_triage.triage.decision import TriageDecision
from alert_triage.triage.proof import settle
from langchain_core.tools import StructuredTool

REF = "52083655"
ALERT_TEXT = "A new critical open-source issue was detected in undici that affects general-environments."
BASE = {"severity": "high", "level": "L0", "signals": ["package absent"], "affected": [], "reason": "It is handled."}


def pull_tool(body: dict | None):
    """The GitHub server's pull request read tool, answering with *body* as it does: text content."""

    def read(method: str, owner: str, repo: str, pullNumber: int) -> str:  # noqa: N803
        """Return the recorded pull request, or fail as the server does for an unknown one."""
        if body is None:
            raise ValueError("not found")
        return json.dumps(body)

    return StructuredTool.from_function(read, name="pull_request_read", description="read a pull request")


def decide(tmp_path, tool_body: dict | None, alert: str = ALERT_TEXT, ref: str = REF, **fields) -> TriageDecision:
    """Settle a decision over a run folder and a GitHub tool answering *tool_body*."""
    decision = TriageDecision(**{**BASE, "packages": [], **fields})
    (tmp_path / "decision.json").write_text(decision.model_dump_json())
    settled = asyncio.run(settle(decision, tmp_path, [pull_tool(tool_body)], "o/r", ref, alert))
    assert settled is not None
    return settled


def test_a_real_verdict_is_left_alone(tmp_path) -> None:
    """Nothing needs proving when the alert goes on to a fix."""
    assert decide(tmp_path, None, verdict="real").verdict == "real"


def test_a_duplicate_with_no_pull_request_named_is_treated_as_real(tmp_path) -> None:
    """The model's word alone never closes an alert, and the file the closing step reads says so."""
    settled = decide(tmp_path, None, verdict="duplicate")
    assert settled.verdict == "real" and json.loads((tmp_path / "decision.json").read_text())["verdict"] == "real"


def test_a_duplicate_stands_on_an_open_pull_request_naming_this_alert(tmp_path) -> None:
    """Open, and about this alert, is the proof."""
    body = {"state": "open", "title": "Fix", "body": f"Aikido issue {REF}", "head": {"ref": "x"}}
    assert decide(tmp_path, body, verdict="duplicate", covered_by=7).verdict == "duplicate"


@pytest.mark.parametrize(
    "body",
    [
        {"state": "closed", "title": REF, "body": "", "head": {"ref": "x"}},
        {"state": "open", "title": "Other", "body": "", "head": {"ref": "x"}},
    ],
)
def test_a_duplicate_on_a_closed_or_unrelated_pull_request_is_treated_as_real(tmp_path, body) -> None:
    """Naming any pull request is not proof: it must be open and about this alert."""
    assert decide(tmp_path, body, verdict="duplicate", covered_by=7).verdict == "real"


def test_a_larger_number_containing_the_alert_id_is_not_this_alert(tmp_path) -> None:
    """Aikido ids are bare numbers, so one inside a longer number names some other thing."""
    body = {"state": "open", "title": f"Bump build 1{REF}0", "body": "", "head": {"ref": "x"}}
    assert decide(tmp_path, body, verdict="duplicate", covered_by=7).verdict == "real"


def test_the_bots_own_branch_names_this_alert(tmp_path) -> None:
    """`branch_name` puts the id after a hyphen, and that must still count as naming it."""
    body = {"state": "open", "title": "Fix", "body": "", "head": {"ref": f"alert-triage/aikido-{REF}"}}
    assert decide(tmp_path, body, verdict="duplicate", covered_by=7).verdict == "duplicate"


def test_already_fixed_stands_on_a_merged_pull_request_naming_this_alert(tmp_path) -> None:
    """Merged, and about this alert, is the proof."""
    body = {"merged": True, "title": f"Fix Aikido {REF}", "body": "", "head": {"ref": "x"}}
    assert decide(tmp_path, body, verdict="already_fixed", covered_by=7).verdict == "already_fixed"


def test_already_fixed_on_an_unrelated_merged_pull_request_is_treated_as_real(tmp_path) -> None:
    """Any merged number proves nothing: it must be about this alert, or the scan must be clean."""
    body = {"merged": True, "title": "Unrelated", "body": "", "head": {"ref": "x"}}
    assert decide(tmp_path, body, verdict="already_fixed", covered_by=7).verdict == "real"


def test_already_fixed_on_an_unmerged_pull_request_is_treated_as_real(tmp_path) -> None:
    """An unmerged change has fixed nothing."""
    body = {"merged": False, "title": REF, "body": "", "head": {"ref": "x"}}
    assert decide(tmp_path, body, verdict="already_fixed", covered_by=7).verdict == "real"


def scan(tmp_path, rows: dict) -> None:
    """Write the locked-copies evidence the scan tool leaves."""
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "locked-copies.json").write_text(json.dumps(rows))


def test_already_fixed_stands_on_a_full_scan_with_no_vulnerable_copy(tmp_path) -> None:
    """The package the alert names was scanned and no copy of it is vulnerable."""
    scan(tmp_path, {"undici": [{"path": "a", "version": "1", "vulnerable": False}]})
    assert decide(tmp_path, None, verdict="already_fixed", packages=["undici"]).verdict == "already_fixed"


@pytest.mark.parametrize(
    ("package", "named"),
    [("request", "requests"), ("lodash", "lodash-es"), ("next", "@next/swc"), ("swc", "@next/swc")],
)
def test_a_clean_scan_of_a_shorter_name_proves_nothing(tmp_path, package, named) -> None:
    """`request` has no copies to find, and that says nothing about the `requests` the alert is about."""
    scan(tmp_path, {package: []})
    alert = f"A new critical open-source issue was detected in {named} that affects general-environments."
    assert decide(tmp_path, None, alert, verdict="already_fixed", packages=[package]).verdict == "real"


def test_a_scoped_package_named_in_full_is_named(tmp_path) -> None:
    """Refusing a part of a scoped name must not refuse the whole of it."""
    scan(tmp_path, {"@next/swc": []})
    alert = "A new critical open-source issue was detected in @next/swc that affects general-environments."
    assert decide(tmp_path, None, alert, verdict="already_fixed", packages=["@next/swc"]).verdict == "already_fixed"


def test_a_display_name_still_names_its_package(tmp_path) -> None:
    """Aikido wrote `Next.js` for the npm package `next` on 2026-09-29."""
    scan(tmp_path, {"next": []})
    alert = "A new critical open-source issue was detected in Next.js that affects general-environments."
    assert decide(tmp_path, None, alert, verdict="already_fixed", packages=["next"]).verdict == "already_fixed"


def test_a_clean_scan_of_a_package_the_alert_does_not_name_proves_nothing(tmp_path) -> None:
    """Scanning some other name, by mistake or steered by the alert's text, must not close the alert."""
    scan(tmp_path, {"lodash": []})
    assert decide(tmp_path, None, verdict="already_fixed", packages=["lodash"]).verdict == "real"


def test_already_fixed_with_a_vulnerable_copy_left_is_treated_as_real(tmp_path) -> None:
    """One vulnerable copy is the alert still standing."""
    scan(tmp_path, {"undici": [{"path": "a", "version": "1", "vulnerable": True}]})
    assert decide(tmp_path, None, verdict="already_fixed", packages=["undici"]).verdict == "real"


def test_already_fixed_with_a_package_not_scanned_is_treated_as_real(tmp_path) -> None:
    """A scan that skipped the named package proves nothing about it."""
    scan(tmp_path, {})
    assert decide(tmp_path, None, verdict="already_fixed", packages=["undici"]).verdict == "real"


def test_already_fixed_naming_no_package_and_no_pull_request_is_treated_as_real(tmp_path) -> None:
    """An empty package list used to pass the scan by default."""
    scan(tmp_path, {})
    assert decide(tmp_path, None, verdict="already_fixed").verdict == "real"


def test_a_clean_scan_does_not_keep_a_pull_request_that_proved_nothing(tmp_path) -> None:
    """The log follows a recorded pull request, so one the scan had to overrule must not be recorded."""
    scan(tmp_path, {"undici": []})
    body = {"merged": False, "title": "Unrelated", "body": "", "head": {"ref": "x"}}
    settled = decide(tmp_path, body, verdict="already_fixed", packages=["undici"], covered_by=7)
    assert (settled.verdict, settled.covered_by) == ("already_fixed", None)
    assert json.loads((tmp_path / "decision.json").read_text())["covered_by"] is None


SITE_ALERT = "New reasons prevent pages from being indexed on site standardenvs.com: Page with redirect."


def checked(tmp_path, *answers: dict) -> None:
    """Record `url_status` answers as the tool writes them: each URL to its answer."""
    (tmp_path / "evidence").mkdir(exist_ok=True)
    (tmp_path / "evidence" / "url-checks.json").write_text(json.dumps({a["url"]: a for a in answers}))


def answer(url: str, status: int, location: str | None = None, canonical: str | None = None, robots=None) -> dict:
    """One `WebClient.status` answer, with the keys it returns for an HTML page."""
    found = {"url": url, "status": status, "location": location, "x_robots_tag": None, "googlebot_allowed": True}
    return {**found, "canonical": canonical, "robots": robots} if status == 200 else found


HOME = "https://standardenvs.com/"
REDIRECTS = [answer("http://standardenvs.com/", 301, HOME), answer("https://www.standardenvs.com/", 301, HOME)]


def test_already_fixed_stands_when_every_checked_url_lands_on_an_indexable_page(tmp_path) -> None:
    """The redirects Search Console reports end at the https home page, which is indexable and its own canonical."""
    checked(tmp_path, *REDIRECTS, answer(HOME, 200, canonical=HOME))
    urls = [a["url"] for a in REDIRECTS] + [HOME]
    assert decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=urls).verdict == "already_fixed"


@pytest.mark.parametrize(
    "home",
    [
        answer(HOME, 404),
        answer(HOME, 200, canonical=HOME, robots="noindex"),
        {**answer(HOME, 200, canonical=HOME), "googlebot_allowed": False},
        answer(HOME, 301, "https://x.test/"),
    ],
)
def test_a_redirect_to_a_page_that_cannot_be_indexed_is_real(tmp_path, home) -> None:
    """A landing page that is missing, noindex, or itself redirects unchecked is a problem to fix."""
    checked(tmp_path, *REDIRECTS, home)
    urls = [a["url"] for a in REDIRECTS] + [HOME]
    assert decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=urls).verdict == "real"


def test_a_url_not_checked_or_on_a_host_the_alert_does_not_name_proves_nothing(tmp_path) -> None:
    """Only live answers about the alert's own site count."""
    checked(tmp_path, answer("https://other.test/", 200, canonical="https://other.test/"))
    other = decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=["https://other.test/"])
    unchecked = decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=[HOME])
    assert (other.verdict, unchecked.verdict) == ("real", "real")


def test_a_landing_page_whose_robots_txt_did_not_answer_proves_nothing(tmp_path) -> None:
    """An unknown robots.txt result (a timeout or a 503) is not a page Googlebot was shown to read."""
    checked(tmp_path, {**answer(HOME, 200, canonical=HOME), "googlebot_allowed": None})
    assert decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=[HOME]).verdict == "real"


def test_a_blocked_page_with_a_good_canonical_proves_nothing(tmp_path) -> None:
    """Googlebot cannot read a blocked page's canonical tag, so pointing elsewhere does not excuse it."""
    blocked = {**answer("https://standardenvs.com/b", 200, canonical=HOME), "googlebot_allowed": False}
    checked(tmp_path, answer(HOME, 200, canonical=HOME), blocked)
    urls = [HOME, blocked["url"]]
    assert decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=urls).verdict == "real"


def test_checked_pages_never_close_a_package_alert(tmp_path) -> None:
    """A dependency alert is proved by its scan alone; a vulnerable copy stays a real alert whatever pages say."""
    scan(tmp_path, {"undici": [{"path": "a", "version": "1", "vulnerable": True}]})
    alert = f"{ALERT_TEXT} See standardenvs.com."
    checked(tmp_path, answer(HOME, 200, canonical=HOME))
    settled = decide(tmp_path, None, alert, verdict="already_fixed", packages=["undici"], urls=[HOME])
    assert settled.verdict == "real"


def test_the_senders_own_domain_is_not_the_site(tmp_path) -> None:
    """The From line names google.com; a healthy google.com page says nothing about the site the notice is about."""
    google = "https://google.com/"
    checked(tmp_path, answer(google, 200, canonical=google))
    alert = "From: sc-noreply@google.com\nSubject: New reasons on site standardenvs.com\n\nPage with redirect."
    assert decide(tmp_path, None, alert, verdict="already_fixed", urls=[google]).verdict == "real"


def test_a_robots_none_directive_is_noindex(tmp_path) -> None:
    """Google reads `none` as `noindex, nofollow`."""
    checked(tmp_path, answer(HOME, 200, canonical=HOME, robots="none"))
    assert decide(tmp_path, None, SITE_ALERT, verdict="already_fixed", urls=[HOME]).verdict == "real"


@pytest.mark.parametrize("other", ["https://standardenvs.com.evil/x", "https://docs.standardenvs.com/old"])
def test_a_url_on_a_host_holding_the_site_name_must_be_checked_too(tmp_path, other: str) -> None:
    """A lookalike or a subdomain the notice names is not proved by the checked home page."""
    alert = f"{SITE_ALERT} Example: {other}"
    checked(tmp_path, answer(HOME, 200, canonical=HOME))
    assert decide(tmp_path, None, alert, verdict="already_fixed", urls=[HOME]).verdict == "real"


def test_every_site_url_the_alert_names_must_be_checked(tmp_path) -> None:
    """A healthy home page says nothing about the broken example page the notice names."""
    alert = f"{SITE_ALERT} Example: https://standardenvs.com/docs/old"
    checked(tmp_path, answer(HOME, 200, canonical=HOME))
    assert decide(tmp_path, None, alert, verdict="already_fixed", urls=[HOME]).verdict == "real"


#: A Google Cloud incident id as the email's link carries it, and the alert name Monitoring gives it.
INCIDENT = "0.oeyetg1ds01q"
INCIDENT_NAME = f"projects/general-envs-poc-20260824/alerts/{INCIDENT}"
GCP_ALERT = "[ALERT - No severity] GE bill line jumped for Cloud Run Job. Nothing is broken."


BILL_POLICY = "projects/general-envs-poc-20260824/alertPolicies/1"
OPENED = "2026-11-13T00:33:15+00:00"


def listed(tmp_path, later: dict[str, str] | None = None, **states: str) -> None:
    """Write the alerts the `gcp_alerts` tool leaves, by name; `later` maps a policy to when it fired again."""
    (tmp_path / "evidence").mkdir(exist_ok=True)
    rows = {name: {"state": state, "opened": OPENED, "policy": BILL_POLICY} for name, state in states.items()}
    for index, (policy, opened) in enumerate((later or {}).items()):
        name = f"projects/general-envs-poc-20260824/alerts/0.later{index}"
        rows[name] = {"state": "CLOSED", "opened": opened, "policy": policy}
    (tmp_path / "evidence" / "gcp-alerts.json").write_text(json.dumps(rows))


def test_already_fixed_stands_on_a_google_cloud_alert_that_has_closed(tmp_path) -> None:
    """2026-11-12: a closed alert triage judged already handled opened a docs pull request (#1819, #1820)."""
    listed(tmp_path, **{INCIDENT_NAME: "CLOSED"})
    settled = decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed", covered_by=1729)
    assert (settled.verdict, settled.covered_by) == ("already_fixed", None)


def test_already_fixed_on_an_alert_still_open_is_treated_as_real(tmp_path) -> None:
    """An alert that is still firing is not handled, whatever triage concluded."""
    listed(tmp_path, **{INCIDENT_NAME: "OPEN"})
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed").verdict == "real"


def test_another_alert_having_closed_proves_nothing_about_this_one(tmp_path) -> None:
    """The closed alert must be the one the email names, not one whose id merely ends the same."""
    listed(tmp_path, **{f"projects/general-envs-poc-20260824/alerts/9{INCIDENT}": "CLOSED"})
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed").verdict == "real"


def test_a_closed_alert_whose_policy_fired_again_is_treated_as_real(tmp_path) -> None:
    """2026-11-13: all 84 alerts of 14 hours read CLOSED, and one policy fired 40 times; closed alone is no proof."""
    listed(tmp_path, {BILL_POLICY: "2026-11-13T06:32:58+00:00"}, **{INCIDENT_NAME: "CLOSED"})
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed").verdict == "real"


def test_another_policy_firing_later_says_nothing_about_this_alert(tmp_path) -> None:
    """Only the same policy firing again shows the cause is still live."""
    other = "projects/general-envs-poc-20260824/alertPolicies/2"
    listed(tmp_path, {other: "2026-11-13T06:32:58+00:00"}, **{INCIDENT_NAME: "CLOSED"})
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed").verdict == "already_fixed"


def test_the_same_policy_having_fired_earlier_does_not_count_as_again(tmp_path) -> None:
    """An earlier alert of the policy is history the triage reads, not a sign it is firing now."""
    listed(tmp_path, {BILL_POLICY: "2026-11-12T20:00:00+00:00"}, **{INCIDENT_NAME: "CLOSED"})
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed").verdict == "already_fixed"


def test_a_closed_alert_does_not_make_a_duplicate(tmp_path) -> None:
    """A duplicate needs its open pull request; the alert's own state says nothing about one."""
    listed(tmp_path, **{INCIDENT_NAME: "CLOSED"})
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="duplicate").verdict == "real"


def test_already_fixed_on_an_alert_that_was_never_listed_is_treated_as_real(tmp_path) -> None:
    """No `gcp_alerts` call, no state in code, so no proof."""
    assert decide(tmp_path, None, GCP_ALERT, INCIDENT, verdict="already_fixed").verdict == "real"
