"""The pull request's body, built from the target's list of sections."""

from functools import partial

from ..graph.alert_triage.execute.validation import Validation
from ..graph.alert_triage.targets import Target
from ..graph.alert_triage.triage.gate import section


def _part(source: str, *, report: str, alert: str, validation: Validation | None, gate: str) -> str:
    """Fill one source: `report:<heading>`, or `alert`, `validation` or `gate`."""
    if source.startswith("report:"):
        return section(report, source.removeprefix("report:")).strip()
    if source == "alert":
        return alert
    if source == "gate":
        return gate
    if validation is None:
        return "The executor recorded no verdict on the plan; a fixer carries out a plan without one."
    return f"Verdict: {validation.verdict}.\n\n{validation.reasons}"


def pr_body(target: Target, *, report: str, alert: str, validation: Validation | None, gate: str) -> str:
    """Join the target's sections, each a heading over its sources."""
    fill = partial(_part, report=report, alert=alert, validation=validation, gate=gate)
    sections = ["\n\n".join([f"## {row.title}", *map(fill, row.sources)]) for row in target.pr_sections]
    return "\n\n".join(sections) + "\n"
