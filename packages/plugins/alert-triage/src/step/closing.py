"""What runs after the roles: the actor's pull request read back, the email labeled, Slack told."""

from __future__ import annotations

import json
import logging

from ge_core.plugin_step import StepContext, StepOutcome

from ..graph.alert_triage.alert import Alert, alert_for
from ..graph.alert_triage.layout import EVENT, ROLE_TRIAGE, TRIAGE
from ..graph.alert_triage.redact import redact
from ..graph.alert_triage.targets import branch_name, load_target
from ..graph.alert_triage.triage.gate import section
from ..intake.gmail.mailbox import gmail_client
from ..intake.record import PullStates
from ..intake.secret_store import SecretStore
from .ending import end, pr_number, read_text
from .labels import NEEDS_YOU, NO_ACTION, OPENED, Published, replaced_by
from .settings import GRAPH, Settings, load_settings
from .slack import conclude, escape

logger = logging.getLogger(__name__)

HEADLINE = {OPENED: "Pull request ready for your review", NO_ACTION: "No change", NEEDS_YOU: "Needs you"}


def outcome_line(done: Published, number: str | None) -> str:
    """How the run ended in one line: the ready pull request, what its pull request needs, or why."""
    if number is not None and done.label == OPENED:
        return f"{HEADLINE[OPENED]}: #{number} {done.pr_url}"
    if number is not None and done.label == NEEDS_YOU:
        return f"#{number} needs you: {done.why} {done.pr_url}"
    return f"{HEADLINE[done.label]}: {done.pr_url or done.why}"


def closing_text(
    ctx: StepContext, settings: Settings, done: Published, alert: Alert, summary: str, number: str | None = None
) -> str:
    """The message that says how the run ended; all of it is masked, and none of it can mention or link."""
    verdict = f" · {done.verdict} at {done.level}" if done.verdict else ""
    outcome = outcome_line(done, number)
    run = settings.run_url.format(analysis_id=ctx.analysis_id)
    lines = [f"*Alert triage* · {alert.ref}{verdict}", summary, outcome, f"Run: {run}"]
    return escape(redact("\n".join(line for line in lines if line)))


def label_email(ctx: StepContext, message_id: str, label: str) -> None:
    """Label the alert email with how the run ended."""
    with SecretStore(ctx.project, token=ctx.token) as secrets, gmail_client(secrets) as gmail:
        gmail.label(message_id, label, remove=replaced_by(label))


def pr_head(ctx: StepContext, url: str) -> str | None:
    """The head branch of the pull request at `url`, read with the GitHub App; None when GitHub cannot say."""
    with SecretStore(ctx.project, token=ctx.token) as secrets:
        return PullStates(secrets).head(url)


def after(ctx: StepContext, outcome: StepOutcome) -> dict[str, str | bool | None]:
    """Settle the run from what the roles reported, tell Slack and label the email, and return
    what the log keeps. A crash still labels and tells Slack, then fails the run so it shows."""
    settings = load_settings()
    target = load_target(GRAPH / "targets" / f"{settings.target}.toml")
    event = json.loads((ctx.inputs / EVENT).read_text())
    alert = alert_for(event)
    crash: Exception | None = None
    try:
        branch = branch_name(target, str(event["source"]), alert.ref)
        done = end(outcome, target, branch, lambda url: pr_head(ctx, url))
    except Exception as error:
        done, crash = Published(NEEDS_YOU, f"the step failed: {type(error).__name__}"), error
    triage = outcome.roles.get(ROLE_TRIAGE)
    summary = section(read_text(triage, TRIAGE), "Summary").strip() if triage else ""
    text = closing_text(ctx, settings, done, alert, summary, pr_number(target, done.pr_url))
    conclude(ctx, settings, text, ask=done.label == NEEDS_YOU)
    try:
        label_email(ctx, alert.message_id, done.label)
    except Exception as error:
        logger.warning("gmail label failed: %s", redact(f"{type(error).__name__}: {error}"))
    if crash is not None:
        raise crash
    return {
        "label": done.label,
        "pr_url": done.pr_url,
        "why": redact(done.why),
        "verdict": done.verdict,
        "handled": done.handled,
    }
