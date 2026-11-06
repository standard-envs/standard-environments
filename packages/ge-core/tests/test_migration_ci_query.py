"""Keep exact successful CI checks independent of server-side status filtering."""

import json
from pathlib import Path

import pytest
from test_migration_head_guard import GUARDS, MAIN, REPO, TESTED, _github, _guard, _key


def _runs(github: Path, runs: list[dict[str, str]]) -> None:
    """Replace the fake provider response with production-shaped CI records."""
    path = github / "api" / f"{_key(f'{REPO}/actions/workflows/ci.yml/runs')}.json"
    path.write_text(json.dumps({"workflow_runs": runs}))


def _run() -> dict[str, str]:
    """Return one completed successful push run for the exact migration commit."""
    return dict(
        head_sha=TESTED,
        head_branch="main",
        event="push",
        status="completed",
        conclusion="success",
        run_started_at="2026-11-06T09:33:11Z",
    )


@pytest.mark.parametrize("name", GUARDS)
def test_completed_ci_survives_a_broken_provider_status_filter(tmp_path, name):
    """The observed empty status-filter response must not hide exact successful CI."""
    github = _github(tmp_path)
    binary = github / "bin" / "gh"
    source = binary.read_text()
    source = source.replace(
        "set -euo pipefail",
        """set -euo pipefail
for arg in "$@"; do
 if [[ "$arg" == status=completed ]]; then
  echo '{"workflow_runs": []}'
  exit 0
 fi
done""",
        1,
    )
    binary.write_text(source)
    assert _guard(github, name).returncode == 0


@pytest.mark.parametrize("name", GUARDS)
@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", MAIN),
        ("head_branch", "feature"),
        ("event", "workflow_dispatch"),
        ("status", "in_progress"),
        ("conclusion", "failure"),
    ],
)
def test_only_exact_completed_successful_main_push_is_accepted(
    tmp_path, name, field, value
):
    """Another identity or an unfinished run cannot substitute exact completed CI."""
    github = _github(tmp_path)
    run = _run()
    run[field] = value
    _runs(github, [run])
    assert _guard(github, name).returncode != 0


@pytest.mark.parametrize("name", GUARDS)
def test_latest_completed_failure_is_not_hidden_by_an_older_success(tmp_path, name):
    """Local filtering retains the newest completed run's conclusion."""
    github = _github(tmp_path)
    success = _run()
    failed = {
        **success,
        "run_started_at": "2026-11-06T10:33:11Z",
        "conclusion": "failure",
    }
    _runs(github, [failed, success])
    assert _guard(github, name).returncode != 0
