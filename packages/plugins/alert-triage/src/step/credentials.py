"""The step's secrets, read from Secret Manager as the job's own account when they are needed."""

from ge_core.plugin_step import StepContext

from ..graph.alert_triage.redact import remember
from ..intake.secret_store import SLACK_TOKEN_SECRET, SecretStore

GITHUB_APP_SECRET = "alert-triage-github-app"

__all__ = ["GITHUB_APP_SECRET", "SLACK_TOKEN_SECRET", "read_secret"]


def read_secret(ctx: StepContext, name: str) -> str:
    """Read the latest version of secret `name` and remember its value so output masks it."""
    with SecretStore(ctx.project, token=ctx.token) as secrets:
        value = secrets.read(name)
    remember(value)
    return value
