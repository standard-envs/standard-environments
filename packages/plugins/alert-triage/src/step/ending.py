"""How a run ends, decided from what the roles reported: code, not an agent, and nothing from the target runs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ValidationError

from ge_core.plugin_step import RoleOutcome, StepContext, StepOutcome

from ..graph.alert_triage.alert import Alert
from ..graph.alert_triage.execute.finish import Outcome
from ..graph.alert_triage.execute.validation import Validation
from ..graph.alert_triage.github import github_server, github_tools
from ..graph.alert_triage.layout import OUTCOME, PATCH, REPO, ROLE_EXECUTOR, ROLE_TRIAGE, TRIAGE, VALIDATION
from ..graph.alert_triage.redact import redact
from ..graph.alert_triage.targets import Target, branch_name
from ..graph.alert_triage.triage.decision import TriageDecision, fix_title
from ..graph.alert_triage.triage.gate import DECISION_FILE
from ..graph.alert_triage.triage.policy import load_policy, route
from .credentials import GITHUB_APP_SECRET, read_secret
from .git import push
from .github_app import WRITE, GithubApp
from .labels import NEEDS_YOU, NO_ACTION, OPENED, Published
from .patch import PatchRefused, apply_patch
from .pr_body import pr_body
from .pull_requests import PUBLISH_TOOLS, PullRequests
from .settings import GRAPH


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


def gate_text(actor: str, outcome: Outcome) -> str:
    """What the pull request says about the target's gate, as the actor reported it."""
    if not outcome.gate_ran:
        return "The target names no pre-push hook, so no gate ran."
    return (
        f"The {actor} ran the target's pre-push hook in its sandbox on this change and reports that it "
        f"passed.\n\n```\n{outcome.gate_tail}\n```"
    )


def unfinished(role: RoleOutcome | None, actor: str) -> str | None:
    """Why the role that was to act did not: it never ran, or its report failed its checks."""
    if role is not None and role.ran and role.report is not None:
        return None
    reason = redact(role.error) if role is not None and role.error else "it wrote no report"
    return f"the {actor} did not finish: {reason}"


async def pull_requests(
    target: Target, token: str, work: Callable[[PullRequests], Awaitable[str | None]]
) -> str | None:
    """Run `work` over the target's pull requests, through the MCP server holding `token`."""
    async with github_tools(github_server(token=token, tools=PUBLISH_TOOLS)) as tools:
        return await work(PullRequests({tool.name: tool for tool in tools}, target.repo))


def end(ctx: StepContext, outcome: StepOutcome, target: Target, event: dict[str, object], alert: Alert) -> Published:
    """Find how the run ends, in the order that stops soonest."""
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
        return done(NEEDS_YOU, f"the {chosen.actor} wrote no outcome")
    if not result.changed:
        return done(
            NO_ACTION,
            f"the {chosen.actor} changed nothing" + (f": {redact(result.note)}" if result.note else ""),
            handled=False,
        )
    if result.gate_ran and not result.gate_passed:
        return done(NEEDS_YOU, "the pre-push gate failed")
    patch_file = role.report_file(PATCH)
    if patch_file is None:
        return done(NEEDS_YOU, f"the {chosen.actor} wrote no patch")
    branch, title = branch_name(target, str(event["source"]), alert.ref), fix_title(decision)
    clone_dir = ctx.work / REPO
    try:
        head = apply_patch(clone_dir, patch_file.read_bytes(), branch=branch, title=title, target=target)
    except PatchRefused as refused:
        return done(NEEDS_YOU, f"the patch was refused: {refused}")
    token = GithubApp(read_secret(ctx, GITHUB_APP_SECRET)).token(target.repo, WRITE)
    already = asyncio.run(pull_requests(target, token, lambda host: host.find_open(alert.ref)))
    if already:
        return done(NO_ACTION, f"already in {already}", already)
    if failed_push := push(clone_dir, head, branch, target, token, ctx.work):
        return done(NEEDS_YOU, f"the push failed: {redact(failed_push)}")
    body = pr_body(
        target,
        report=read_text(triage, TRIAGE),
        alert=alert.text,
        validation=validation,
        gate=gate_text(chosen.actor, result),
    )
    base = target.default_branch
    url = asyncio.run(
        pull_requests(target, token, lambda host: host.open(title=title, head=branch, base=base, body=body))
    )
    return done(OPENED, "opened", url)
