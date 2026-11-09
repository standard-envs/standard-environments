"""What was already done about an issue, read from the log of runs, so one issue is worked once."""

from __future__ import annotations

import logging
import re
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from ge_core.plugin_trigger import IssueRecord

from .github_app import READ, GithubApp
from .labels import NO_ACTION
from .secret_store import SecretStore
from .senders import Sender

logger = logging.getLogger(__name__)

GITHUB_APP_SECRET = "alert-triage-github-app"
SRC = Path(__file__).resolve().parents[1]
#: A failed run's issue waits this long: on 2026-11-09 two policies started 62 runs, every one failing.
RETRY_AFTER = timedelta(days=1)
PULL_NUMBER = re.compile(r"/pull/(\d+)")


def _target_repo() -> str:
    """The repository alert triage opens pull requests on, from the plugin's settings."""
    target = tomllib.loads((SRC / "config" / "settings.toml").read_text())["target"]
    return str(tomllib.loads((SRC / "graph" / "targets" / f"{target}.toml").read_text())["repo"])


class PullStates:
    """The state of a recorded pull request; the App is only read once one is asked about."""

    def __init__(self, secrets: SecretStore, transport: httpx.BaseTransport | None = None) -> None:
        """Keep the secret store; `transport` stands in for GitHub in tests."""
        self._secrets, self._transport, self._token = secrets, transport, ""

    def __call__(self, url: str) -> str:
        """Return `open`, `merged` or `closed`; `unknown` when GitHub cannot say, and the issue then waits."""
        found = PULL_NUMBER.search(url)
        if found is None:
            return "unknown"
        try:
            repo = _target_repo()
            if not self._token:
                app = GithubApp(self._secrets.read(GITHUB_APP_SECRET), transport=self._transport)
                try:
                    self._token = app.token(repo, READ)
                finally:
                    app.close()
            with httpx.Client(transport=self._transport, timeout=30.0) as http:
                reply = http.get(
                    f"https://api.github.com/repos/{repo}/pulls/{found.group(1)}",
                    headers={"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json"},
                )
            reply.raise_for_status()
        except Exception as error:  # the fix must not depend on this lookup
            logger.warning("pull request lookup failed: %s", type(error).__name__)
            return "unknown"
        body = reply.json()
        return "merged" if body.get("merged") else str(body["state"])


def no_run_reason(record: IssueRecord | None, sender: Sender, pull_state: PullStates, now: datetime) -> str | None:
    """Why this issue needs no new run, or None when it does: it is handled or it is not."""
    if record is None:
        return None
    if record.running:
        return "a run for this issue is in progress"
    outcome = record.outcome or {}
    url = outcome.get("pr_url")
    if url:
        state = pull_state(str(url))
        if state == "open" or (state == "merged" and sender.merged_is_handled):
            return f"its pull request is {state}: {url}"
        if state != "unknown":
            return None
    elif outcome.get("label") == NO_ACTION and sender.merged_is_handled:
        return "this issue was already handled"
    if record.ended_at is not None and now - record.ended_at < RETRY_AFTER:
        return "its last run ended less than a day ago"
    return None


def past_attempts(record: IssueRecord | None) -> str:
    """One line for triage on how the last attempt at this issue ended; empty if there was none."""
    if record is None or record.running:
        return ""
    outcome = record.outcome or {}
    ended = record.ended_at.date().isoformat() if record.ended_at else "unknown date"
    detail = outcome.get("pr_url") or outcome.get("why") or "the run failed before it reported"
    return f"An earlier run on this issue ended {ended} with {outcome.get('label', 'no result')}: {detail}"
