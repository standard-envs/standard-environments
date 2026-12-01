"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

OWNER = "dev-contributor"
EDITOR = "dev-reviewer"
VIEWER = "dev-lab"
DESCRIPTOR = dict(
    version=1,
    method="n_way_preference",
    group_by="task_version",
    candidates="selected_trials",
    min_candidates=2,
    reveal="after_selection",
    artifact_root="/logs/artifacts/revision",
    original="before.html",
    revised="after.html",
    changes="changes.json",
    provenance="evidence.json",
    completion="done.json",
    completion_field="state",
    completion_values=["finished"],
)
