"""The executor's GitHub login, as a person's session has one: `gh` signed in with the
card's OAuth token, and git asking `gh` for it, so the session pushes, opens its PR and
works review threads itself. Commits carry the signed-in account's own name."""

from __future__ import annotations

import httpx

API = "https://api.github.com/user"


def identity(http: httpx.Client, token: str) -> tuple[str, str, str]:
    """The token's account: its login, display name and GitHub noreply address."""
    response = http.get(
        API,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
    )
    response.raise_for_status()
    user = response.json()
    login = str(user["login"])
    return login, str(user.get("name") or login), f"{user['id']}+{login}@users.noreply.github.com"


def _quoted(value: str) -> str:
    """A git-config value in double quotes, so `;`, `#` and quotes in a GitHub name stay part of it."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# Reviewed 2026-11-11 (PR 1773): the principal chose this. The actor works its PR as their own session
# does, so its HOME holds their `gh` login (plan's rules box: `repo` scope, no `workflow`, private repos,
# nothing merges without them); a target-scoped broker was weighed and not asked for.
def login_files(token: str, login: str, name: str, email: str) -> dict[str, str]:
    """HOME files that sign `gh` in and point git's credential helper at it."""
    hosts = f"github.com:\n    oauth_token: {token}\n    user: {login}\n    git_protocol: https\n"
    gitconfig = (
        '[credential "https://github.com"]\n'
        "    helper =\n"
        "    helper = !gh auth git-credential\n"
        "[user]\n"
        f"    name = {_quoted(name)}\n"
        f"    email = {_quoted(email)}\n"
    )
    return {".config/gh/hosts.yml": hosts, ".gitconfig": gitconfig}
