"""The GitHub REST calls the poster (github.py) and the history reader (history.py) both make, kept
here so neither module imports the other. Standard library only."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable

API = "https://api.github.com"
BOT = "github-actions[bot]"  # who posts; only its own markers count as already posted


def _request(method: str, url: str, token: str, body: dict | None = None):
    """One GitHub REST call; returns the parsed JSON response."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-review",
    })  # fmt: skip
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def _pages(request: Callable, url: str, token: str, limit: int = 50) -> list[dict]:
    """Every item of a paged GitHub list, up to `limit` pages of 100."""
    items: list[dict] = []
    for page in range(1, limit + 1):
        batch = request("GET", f"{url}?per_page=100&page={page}", token)
        items += batch
        if len(batch) < 100:
            break
    return items
