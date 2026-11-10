"""The Gmail labels that say how an alert ended."""

OPENED = "triage/pr"
NO_ACTION = "triage/no-action"
NEEDS_YOU = "triage/needs-you"

#: The labels a run ends with; an email carries one, so a new ending takes the others off.
ENDINGS = (OPENED, NO_ACTION, NEEDS_YOU)


def replaced_by(label: str) -> tuple[str, ...]:
    """The ending labels a new `label` takes off the email."""
    return tuple(ending for ending in ENDINGS if ending != label)
