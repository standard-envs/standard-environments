"""An alert closes as already handled only with proof in code: a model's word never closes one."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from langchain_core.tools import BaseTool

from ..layout import TRIAGE
from .decision import TriageDecision
from .gate import AFTER_WINDOW, DECISION_FILE, GCP_ALERTS_FILE, LOCKED_COPIES_FILE, URL_CHECKS_FILE, policy_digest

PULL_TOOL = "pull_request_read"
_URL = re.compile(r"https?://[^\s<>\"')\]]+")
#: Goes at the top of the plan, which was written to justify changing nothing.
UNPROVEN = (
    "Triage judged this alert already handled, but there was no proof of that. Treat it as a live "
    "alert: investigate it and fix it, even where the plan below says no change is needed."
)


async def _pull(tools: Sequence[BaseTool], repo: str, number: int) -> dict[str, Any] | None:
    """Read pull request `number` through the GitHub tools; None when it cannot be read."""
    tool = next((item for item in tools if item.name == PULL_TOOL), None)
    if tool is None:
        return None
    owner, name = repo.split("/")
    args = {"method": "get", "owner": owner, "repo": name, "pullNumber": number}
    try:
        reply = await tool.ainvoke({"type": "tool_call", "name": PULL_TOOL, "id": PULL_TOOL, "args": args})
        content = reply.content if hasattr(reply, "content") else reply
        body: dict[str, Any] = json.loads(content[0]["text"] if isinstance(content, list) else content)
    except Exception:  # an unreadable pull request proves nothing
        return None
    return body


def _stands_alone(name: str, text: str, edge: str) -> bool:
    """Whether `name` is in `text` with no `edge` character touching it, so a longer name holding it does not count."""
    return re.search(rf"(?<![{edge}]){re.escape(name)}(?![{edge}])", text) is not None


def _scan_is_clean(out: Path, packages: Sequence[str], alert_text: str) -> bool:
    """Whether every package, each named in the alert itself, was scanned and no copy is vulnerable."""
    # Review (Greptile, 2026-11-09): this cannot check "every package in the alert" beyond these. All 6 recorded
    # Aikido emails name one package in one sentence, so a list naming it is the alert's whole list.
    path = out / LOCKED_COPIES_FILE
    text = alert_text.lower()
    if not packages or not path.exists() or not all(_stands_alone(name.lower(), text, r"\w@/-") for name in packages):
        return False
    # Review (CodeRabbit, 2026-11-09): no guard for a malformed file. Only `locked_copies` writes it, under a lock,
    # and triage is denied writes to this path; if it ever did fail, the run fails and nothing is closed.
    scans = json.loads(path.read_text())
    named = [scans.get(name) for name in packages]
    return all(rows is not None and not any(row["vulnerable"] for row in rows) for rows in named)


def _names_alert(body: dict[str, Any], ref: str) -> bool:
    """Whether a pull request's title, body or branch names this alert."""
    text = " ".join(str(body.get(key, "")) for key in ("title", "body"))
    head = body.get("head")
    branch = str(head.get("ref", "")) if isinstance(head, dict) else ""
    return _stands_alone(ref, f"{text} {branch}", r"\w")  # a hyphen may touch it: the bot's branch ends `-<ref>`


async def _pull_proves(decision: TriageDecision, tools: Sequence[BaseTool], repo: str, ref: str) -> bool:
    """Whether the named pull request names this alert and is open (a duplicate) or merged (already fixed)."""
    body = await _pull(tools, repo, decision.covered_by) if decision.covered_by else None
    if body is None or not _names_alert(body, ref):
        return False
    return body.get("state") == "open" if decision.verdict == "duplicate" else bool(body.get("merged"))


def _indexable(row: dict[str, Any]) -> bool:
    """A 200 page whose canonical is itself (or unset) and that no robots rule keeps out of the index."""
    rules = set(re.split(r"[\s,;:]+", f"{row.get('robots') or ''} {row.get('x_robots_tag') or ''}".lower()))
    kept_out = bool(rules & {"noindex", "none"})  # Google reads `none` as `noindex, nofollow`
    return row["status"] == 200 and row.get("canonical") in (None, row["url"]) and not kept_out


def _host(url: str) -> str:
    """A URL's host without a leading `www.`."""
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _holds(found: str, host: str) -> bool:
    """Whether `found` is `host` or carries it as whole labels: a subdomain, or a lookalike that extends it."""
    return found == host or found.endswith(f".{host}") or found.startswith(f"{host}.")


def _site_is_as_intended(out: Path, urls: Sequence[str], alert_text: str) -> bool:
    """Whether every URL, on a host the alert names, was checked live and is indexable or redirects or
    points its canonical to a checked URL that is, so the notice describes the site as designed."""
    path = out / URL_CHECKS_FILE
    # The From line names the sender's own domain, which is not the site the notice is about.
    text = "\n".join(line for line in alert_text.lower().splitlines() if not line.startswith("from:"))
    hosts = [_host(url) for url in urls]
    if not urls or not path.exists() or not all(host and _stands_alone(host, text, r"\w-") for host in hosts):
        return False
    named = {found.rstrip(".,;:") for found in _URL.findall(alert_text)}
    on_site = {found for found in named if any(_holds(_host(found), host) for host in hosts)}
    if not on_site <= set(urls):
        return False  # every page of the site the alert names must itself be among those checked
    checks = json.loads(path.read_text())
    rows = [checks.get(url) for url in urls]
    if any(row is None or row.get("googlebot_allowed") is not True for row in rows):
        return False  # a page Googlebot was not shown to read cannot show anything is as intended
    landing = {row["url"] for row in rows if row and _indexable(row)}
    return bool(landing) and all(row["url"] in landing or _points_to(row) in landing for row in rows if row)


def _points_to(row: dict[str, Any]) -> str | None:
    """Where a checked URL sends a crawler: its redirect target, else its canonical link."""
    return row.get("location") if row["status"] in (301, 302, 307, 308) else row.get("canonical")


def _alert_has_closed(out: Path, ref: str) -> bool:
    """Whether `gcp_alerts` listed the Google Cloud alert this email names as closed, and listed no
    later alert of the same policy: one that fired again is still live."""
    # Review (2026-11-13): no source check is needed. Only a Google Cloud email carries a ref of this
    # shape (live list that day: `.../alerts/0.oeyetg1ds01q`); Aikido ids are bare numbers and Search
    # Console has none. A broken file fails the run, as for the other evidence, and nothing is closed.
    path = out / GCP_ALERTS_FILE
    if not ref or not path.exists():
        return False
    rows: dict[str, dict[str, Any]] = json.loads(path.read_text())
    mine = next((row for name, row in rows.items() if name.rsplit("/", 1)[-1] == ref), None)
    if mine is None or mine.get("state") != "CLOSED":
        return False
    # 2026-11-13: all 84 alerts of 14 hours read CLOSED (log-based policies close themselves) and one
    # policy fired 40 times, so closed alone proves little; the principal chose this narrower rule.
    opened = datetime.fromisoformat(mine["opened"])
    policy = mine.get("policy", "")
    # A past-window row names its policy by digest and is a recurrence whatever its date.
    later = {row.get("policy_digest") for row in rows.values() if row.get("state") == AFTER_WINDOW}
    again = (row for row in rows.values() if row.get("state") != AFTER_WINDOW and row.get("policy") == policy)
    return policy_digest(policy) not in later and not any(
        datetime.fromisoformat(row["opened"]) > opened for row in again
    )


async def settle(
    decision: TriageDecision | None, out: Path, tools: Sequence[BaseTool], repo: str, ref: str, alert_text: str
) -> TriageDecision | None:
    """Return the decision to act on; an "already handled" verdict without proof becomes `real`."""
    if decision is None or decision.verdict == "real" or await _pull_proves(decision, tools, repo, ref):
        return decision
    site = not decision.packages and _site_is_as_intended(
        out, decision.urls, alert_text
    )  # a package alert needs its scan
    # Principal, 2026-11-12: a closed alert triage judged handled ends with no change (#1819 and #1820
    # were docs pull requests for two of them). Open, fired again, or never listed: treated as real.
    proved = _scan_is_clean(out, decision.packages, alert_text) or site or _alert_has_closed(out, ref)
    if decision.verdict == "already_fixed" and proved:
        kept = decision.model_copy(update={"covered_by": None})
        (out / DECISION_FILE).write_text(kept.model_dump_json(indent=1))
        return kept
    note = f"{decision.reason} (No proof it was already handled, so it is treated as real.)"
    changed = decision.model_copy(update={"verdict": "real", "reason": note})
    (out / DECISION_FILE).write_text(changed.model_dump_json(indent=1))
    report = out / TRIAGE
    if report.exists():
        plan = re.compile(r"^## Plan[ \t]*$", re.MULTILINE)
        report.write_text(plan.sub(lambda heading: f"{heading.group(0)}\n\n{UNPROVEN}", report.read_text(), count=1))
    return changed
