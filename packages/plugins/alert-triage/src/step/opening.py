"""What runs before the roles: the target cloned read-only, the read credentials, and the opening message."""

from __future__ import annotations

import json
from typing import Any

from ge_core.plugin_step import RoleFiles, StepContext

from ..graph.alert_triage.alert import alert_for
from ..graph.alert_triage.layout import EVENT, REPO, ROLE_EXECUTOR, ROLE_TRIAGE, RUN_FILE
from ..graph.alert_triage.redact import redact
from ..graph.alert_triage.targets import load_target
from .credentials import GITHUB_APP_SECRET, read_secret
from .git import clone
from .github_app import READ, GithubApp
from .reader_token import reader_token
from .settings import GRAPH, load_settings
from .slack import announce, escape


def opening_text(event: dict[str, Any], ref: str) -> str:
    """The message that says what the run is looking at; the subject is alert text, so it is masked."""
    subject = escape(redact(str(event.get("subject", ""))))
    return f"*Alert triage* · {escape(str(event['source']))} {escape(ref)} · looking at: {subject}"


def before(ctx: StepContext) -> RoleFiles:
    """Clone the target read-only and hand triage the clone and its read tokens; the executor gets a copy and no token.
    The write token is never minted here."""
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
    return {ROLE_TRIAGE: {REPO: clone_dir, RUN_FILE: run_file}, ROLE_EXECUTOR: {REPO: clone_dir}}
