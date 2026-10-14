"""Claude terminal text shared by one-shot and conversational plugin runs."""

from typing import Any


def claude_result_text(event: dict[str, Any]) -> str | None:
    """Keep errors-only diagnostics and successful result text in the same schema."""
    text = (
        (event.get("errors") or event.get("result"))
        if event.get("is_error")
        else event.get("result")
    )
    if isinstance(text, list):
        text = "\n".join(map(str, text))
    return text if isinstance(text, str) else None
