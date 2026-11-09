"""The App for the trusted steps: every token it mints is remembered, so output masks it."""

from collections.abc import Mapping

from ..graph.alert_triage.redact import remember
from ..intake import github_app
from ..intake.github_app import DEFAULT_BASE_URL, READ, WRITE, GithubAppError

__all__ = ["DEFAULT_BASE_URL", "READ", "WRITE", "GithubApp", "GithubAppError"]


class GithubApp(github_app.GithubApp):
    """One App installation whose tokens are masked wherever a step prints."""

    def token(self, repo: str, permissions: Mapping[str, str]) -> str:
        """Mint a token for `repo` with only `permissions`, and remember it."""
        value = super().token(repo, permissions)
        remember(value)
        return value
