"""The pull request's body, built from the target's list of sections; the actor that opens the pull request
publishes it."""

from functools import partial

from ..targets import Target
from ..triage.gate import section

#: The text under `validation` the executor replaces with its own verdict before publishing.
VERDICT_HERE = "<your verdict on the plan (accept, amend or reject) and your reasons>"
#: The text under `validation` for a fixer, which carries out a graded plan with no verdict of its own.
FIXER_VERDICT = "The fixer carried out the graded plan; it records no separate verdict."


def gate_text(target: Target) -> str:
    """What the pull request says about the target's gate, which runs on every push of the branch."""
    if not target.pre_push_hook:
        return "The target names no pre-push hook, so no gate ran."
    return f"Every push of this branch ran the target's pre-push hook (`{target.pre_push_hook}`)."


def _part(source: str, *, report: str, alert: str, validation: str, gate: str) -> str:
    """Fill one source: `report:<heading>`, or `alert`, `validation` or `gate`."""
    if source.startswith("report:"):
        return section(report, source.removeprefix("report:")).strip()
    return {"alert": alert, "gate": gate, "validation": validation}[source]


def pr_body(target: Target, *, report: str, alert: str, validation: str) -> str:
    """Join the target's sections, each a heading over its sources."""
    fill = partial(_part, report=report, alert=alert, validation=validation, gate=gate_text(target))
    sections = ["\n\n".join([f"## {row.title}", *map(fill, row.sources)]) for row in target.pr_sections]
    return "\n\n".join(sections) + "\n"
