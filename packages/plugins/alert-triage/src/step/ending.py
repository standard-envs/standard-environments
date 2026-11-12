"""How a run ends, decided from what the roles reported: code, not an agent, and nothing from the target runs.
The actor publishes and reviews its own pull request; this reads how that went."""

from __future__ import annotations

import re
from collections.abc import Callable

from pydantic import BaseModel, ValidationError

from ge_core.plugin_step import RoleOutcome, StepOutcome

from ..graph.alert_triage.execute.finish import Outcome
from ..graph.alert_triage.execute.validation import Validation
from ..graph.alert_triage.layout import OUTCOME, ROLE_EXECUTOR, ROLE_TRIAGE, VALIDATION
from ..graph.alert_triage.redact import redact
from ..graph.alert_triage.targets import Target
from ..graph.alert_triage.triage.decision import TriageDecision
from ..graph.alert_triage.triage.gate import DECISION_FILE
from ..graph.alert_triage.triage.policy import load_policy, route
from .labels import NEEDS_YOU, NO_ACTION, OPENED, Published
from .settings import GRAPH


def pr_number(target: Target, url: str | None) -> str | None:
    """The number of `url` when it is a pull request of the target's repository, else None."""
    found = re.fullmatch(rf"https://github\.com/{re.escape(target.repo)}/pull/(\d+)", url or "")
    return found.group(1) if found else None


def unparsed[Model: BaseModel](role: RoleOutcome, name: str, model: type[Model]) -> str | None:
    """Why the report file `name` of `role` is not a `model`: its first field and message, never its value."""
    path = role.report_file(name)
    if path is None:
        return None
    try:
        model.model_validate_json(path.read_bytes())
    except ValidationError as error:
        first = error.errors()[0]
        return f"{'.'.join(str(part) for part in first['loc']) or name}: {first['msg']}"
    return None


def read_model[Model: BaseModel](role: RoleOutcome, name: str, model: type[Model]) -> Model | None:
    """The report file `name` of `role` as `model`, or None when it is absent or not that shape."""
    path = role.report_file(name)
    if path is None:
        return None
    try:
        return model.model_validate_json(path.read_bytes())
    except ValueError:
        return None


def read_text(role: RoleOutcome, name: str) -> str:
    """The report file `name` of `role` as text; empty when it is absent."""
    path = role.report_file(name)
    return path.read_text(errors="replace") if path else ""


def unfinished(role: RoleOutcome | None, actor: str) -> str | None:
    """Why the role that was to act did not: it never ran, or its report failed its checks."""
    if role is not None and role.ran and role.report is not None:
        return None
    reason = redact(role.error) if role is not None and role.error else "it wrote no report"
    return f"the {actor} did not finish: {reason}"


def end(
    outcome: StepOutcome, target: Target, branch: str = "", head_of: Callable[[str], str | None] = lambda url: None
) -> Published:
    """Find how the run ends, in the order that stops soonest; *head_of* reads a reported pull request's head
    branch, and one GitHub says is not *branch* was not this run's."""
    triage = outcome.roles.get(ROLE_TRIAGE)
    if triage is None or not triage.ran or triage.report is None:
        return Published(NEEDS_YOU, f"triage did not finish: {redact(outcome.error or 'it wrote no report')}")
    decision = read_model(triage, DECISION_FILE, TriageDecision)
    if decision is None:
        return Published(NEEDS_YOU, "the run recorded no decision")
    chosen = route(decision, load_policy(GRAPH / "policy" / "complexity.toml"))

    def done(label: str, why: str, url: str | None = None, *, handled: bool = True) -> Published:
        """A Published that carries the verdict and the level code settled on."""
        return Published(label, why, url, decision.verdict, chosen.level, handled)

    if chosen.needs_you:
        return done(NEEDS_YOU, chosen.why)
    if chosen.actor == "label":
        covered = f"https://github.com/{target.repo}/pull/{decision.covered_by}" if decision.covered_by else None
        return done(NO_ACTION, chosen.why, covered)
    actor = ROLE_EXECUTOR if chosen.actor == "executor" else ROLE_TRIAGE
    role = outcome.roles.get(actor)
    if (failed := unfinished(role, actor)) is not None or role is None:
        return done(NEEDS_YOU, failed or "")
    validation = read_model(role, VALIDATION, Validation) if actor == ROLE_EXECUTOR else None
    if actor == ROLE_EXECUTOR and validation is None:
        if (why := unparsed(role, VALIDATION, Validation)) is not None:
            return done(NEEDS_YOU, f"the executor's verdict did not parse ({why})")
        return done(NEEDS_YOU, "the executor recorded no verdict on the plan")
    # A rejected plan or an empty change is the actor's answer that nothing is warranted, not a breakage.
    if validation is not None and validation.verdict == "reject":
        return done(NO_ACTION, f"the executor rejected the plan: {redact(validation.reasons)}", handled=False)
    result = read_model(role, OUTCOME, Outcome)
    if result is None:
        if (why := unparsed(role, OUTCOME, Outcome)) is not None:
            return done(NEEDS_YOU, f"the {chosen.actor}'s outcome did not parse ({why})")
        return done(NEEDS_YOU, f"the {chosen.actor} wrote no outcome")
    note = redact(result.note)
    if result.state == "no_change":
        return done(NO_ACTION, f"the {chosen.actor} changed nothing" + (f": {note}" if note else ""), handled=False)
    # Reviewed 2026-11-11: the rounds and `ready` are the actor's own report by design (GitHub cannot prove the
    # rounds ran, and the principal reads the PR before merging); which pull request it was is checked below.
    url = result.pr_url if pr_number(target, result.pr_url) else None
    # The report is the actor's, and alert text reached it: a pull request it did not open must not stand
    # for this alert. Reviewed 2026-11-11 (PR 1773): a failed lookup keeps the actor's PR on purpose (the
    # principal's less-strict default); harm needs an injected wrong PR and that one read failing at once.
    if url is not None and branch and (head := head_of(url)) is not None and head != branch:
        return done(NEEDS_YOU, f"the {chosen.actor} reported {url}, which is not this run's branch {branch}")
    if result.state == "ready" and url is not None:
        return done(OPENED, f"ready after {result.rounds} review rounds", url)
    if result.state == "ready":
        return done(NEEDS_YOU, f"the {chosen.actor} called a pull request ready that is not one of {target.repo}")
    if result.state == "opened":
        return done(NEEDS_YOU, f"the {chosen.actor} stopped before calling the pull request ready", url)
    return done(NEEDS_YOU, note or f"the {chosen.actor} said it needs you", url)
