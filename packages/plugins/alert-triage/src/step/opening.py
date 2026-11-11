"""What runs before the roles: the target cloned read-only, the read credentials, and the opening message."""

from __future__ import annotations

import json
from typing import Any

import httpx

from ge_core.plugin_step import RoleFiles, StepContext

from ..graph.alert_triage.alert import alert_for
from ..graph.alert_triage.layout import EVENT, REPO, ROLE_EXECUTOR, ROLE_TRIAGE, RUN_FILE
from ..graph.alert_triage.redact import redact
from ..graph.alert_triage.targets import load_target
from ..intake.secret_store import GITHUB_TOKEN_SECRET, SecretError
from .credentials import GITHUB_APP_SECRET, read_secret
from .git import clone
from .github_app import READ, GithubApp
from .reader_token import reader_token
from .session_login import identity, login_files
from .settings import GRAPH, load_settings
from .slack import announce, escape


def opening_text(event: dict[str, Any], ref: str) -> str:
    """The message that says what the run is looking at; the subject is alert text, so it is masked."""
    subject = escape(redact(str(event.get("subject", ""))))
    return f"*Alert triage* · {escape(str(event['source']))} {escape(ref)} · looking at: {subject}"


def before(ctx: StepContext) -> RoleFiles:
    """Clone the target read-only and hand triage the clone and its read tokens; both roles get the card's GitHub
    sign-in, so the executor or the fixer pushes and works its PR as the signed-in account."""
    settings = load_settings()
    target = load_target(GRAPH / "targets" / f"{settings.target}.toml")
    event = json.loads((ctx.inputs / EVENT).read_text())
    alert = alert_for(event)
    read = GithubApp(read_secret(ctx, GITHUB_APP_SECRET)).token(target.repo, READ)
    clone_dir = ctx.work / REPO
    clone(target, read, clone_dir)
    announce(ctx, settings, opening_text(event, alert.ref))
    run_file = json.dumps(
        {
            "target": settings.target,
            "project": ctx.project,
            "github": read,
            "google": reader_token(ctx.project, settings.reader_account),
        }
    )
    login = github_login(ctx)
    return {
        ROLE_TRIAGE: {REPO: clone_dir, RUN_FILE: run_file, **login},
        ROLE_EXECUTOR: {REPO: clone_dir, **login},
    }


# Reviewed 2026-11-11: triage's HOME gets this login for the fixer's shell. Triage's own agent has no
# shell and its file tools are rooted in its report folder and read-only mounts (triage/graph.py), so it
# cannot read ~/.config/gh; the principal accepted the token there (plan's rules box).
def github_login(ctx: StepContext) -> dict[str, str]:
    """The `gh` login from the card's GitHub sign-in, for the executor and the fixer (triage's shell); none
    until an admin has signed in, and an actor then ends needs-you saying so when it has to push."""
    try:
        token = read_secret(ctx, GITHUB_TOKEN_SECRET)
    except SecretError:
        return {}
    try:
        with httpx.Client(timeout=30.0) as http:
            account = identity(http, token)
    except httpx.HTTPError:
        # A token GitHub refuses (revoked) counts as no sign-in, so the alert is still triaged.
        return {}
    return login_files(token, *account)
