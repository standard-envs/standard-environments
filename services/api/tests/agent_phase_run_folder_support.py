"""#2281: a regraded trial's agent-tree folder, where a failed image build leaves its
log, is served by the run folder routes and named by the build-logs route."""

from __future__ import annotations

from pathlib import Path

from test_trial_artifacts_api import _private

SOURCE = "sha256-1ba43482fd460a649cb67fb94__qptkoUT"
GRADED = "sha256-1ba43482fd460a649cb67fb94__k8htxN3"


def _file(path: Path, body: str | bytes) -> None:
    """Write one private run file, as the runner leaves it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        path.write_bytes(body)
    else:
        path.write_text(body)
    _private(path)
