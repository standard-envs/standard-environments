"""What was already done about an issue, read from the log of runs, so one issue is worked once."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any, cast

import httpx

from ge_core.plugin_trigger import IssueRecord

from .github_app import READ, GithubApp
from .labels import NO_ACTION
from .secret_store import SecretStore
from .senders import Sender

logger = logging.getLogger(__name__)

GITHUB_APP_SECRET = "alert-triage-github-app"
#: A failed run's issue waits this long: on 2026-11-09 two policies started 62 runs, every one failing.
RETRY_AFTER = timedelta(days=1)
#: A recorded URL names its own repository, which may be an earlier target than today's.
PULL_URL = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


class PullStates:
    """The state of a recorded pull request; the App is only read once one is asked about."""

    def __init__(self, secrets: SecretStore, transport: httpx.BaseTransport | None = None) -> None:
        """Keep the secret store; `transport` stands in for GitHub in tests."""
        self._secrets, self._transport = secrets, transport
        self._tokens: dict[str, str] = {}

    def __call__(self, url: str) -> str:
        """Return `open`, `merged` or `closed`; `unknown` when GitHub cannot say, and the issue then waits."""
        body = self._pull(url)
        if body is None:
            return "unknown"
        return "merged" if body.get("merged") else str(body["state"])

    def head(self, url: str) -> str | None:
        """The pull request's head branch; None when GitHub cannot say."""
        body = self._pull(url)
        return str(body["head"]["ref"]) if body is not None else None

    def _pull(self, url: str) -> dict[str, Any] | None:
        """GitHub's record of the pull request at `url`, read with the App; None when it cannot be read."""
        found = PULL_URL.search(url)
        if found is None:
            return None
        repo, number = found.groups()
        try:
            if repo not in self._tokens:
                app = GithubApp(self._secrets.read(GITHUB_APP_SECRET), transport=self._transport)
                try:
                    self._tokens[repo] = app.token(repo, READ)
                finally:
                    app.close()
            with httpx.Client(transport=self._transport, timeout=30.0) as http:
                reply = http.get(
                    f"https://api.github.com/repos/{repo}/pulls/{number}",
                    headers={"Authorization": f"Bearer {self._tokens[repo]}", "Accept": "application/vnd.github+json"},
                )
            reply.raise_for_status()
        except Exception as error:  # the fix must not depend on this lookup
            logger.warning("pull request lookup failed: %s", type(error).__name__)
            return None
        return cast(dict[str, Any], reply.json())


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
    elif outcome.get("label") == NO_ACTION and sender.merged_is_handled and outcome.get("handled", True):
        # An outcome the model chose (`handled: false`) is no proof; only the retry window holds it.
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
