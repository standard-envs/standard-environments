"""The review workflows hand their secrets only to a ready pull request from this repository."""

import pytest
import yaml
from code_review_fixtures import PACKAGE

WORKFLOWS = PACKAGE.parents[2] / ".github/workflows"
GUARD = (
    "!github.event.pull_request.draft",
    "github.event.pull_request.head.repo.full_name == github.repository",
    "github.event.pull_request.user.login != 'dependabot[bot]'",
)


def _requires_guard(condition: str) -> bool:
    """True when the condition is a plain `&&` chain holding all three guard parts."""
    parts = {part.strip() for part in condition.split("&&")}
    return not any(c in condition for c in "|()") and set(GUARD) <= parts


@pytest.mark.parametrize("name", ["code-review.yml", "open-code-review.yml"])
def test_a_job_given_secrets_runs_only_for_a_ready_pull_request_from_this_repo(name: str) -> None:
    """Each job that reads a secret skips drafts, forks and Dependabot, all three at once."""
    jobs = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]
    guarded = [job for job in jobs.values() if "secrets." in yaml.safe_dump(job)]
    assert guarded
    for job in guarded:
        condition = " ".join(str(job.get("if", "")).split())
        assert _requires_guard(condition), condition
        # An `||` in place of any `&&` lets a draft, a fork or Dependabot through.
        pieces = condition.split("&&")
        for at in range(1, len(pieces)):
            weakened = "&&".join(pieces[:at]) + "||" + "&&".join(pieces[at:])
            assert not _requires_guard(weakened), weakened
