"""Cross-layer Task QA workflow identifiers."""

from __future__ import annotations

from uuid import UUID


def task_qa_workflow_id(session_id: UUID | str, generation: int) -> str:
    """The one Temporal workflow that owns a Task QA session generation."""
    return f"task-qa/{session_id}/{generation}"
