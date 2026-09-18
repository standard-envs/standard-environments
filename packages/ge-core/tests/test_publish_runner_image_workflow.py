"""426: the CI runner-image publish workflow's contract (Codex r1)."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/publish-runner-image.yml"


def workflow() -> dict:
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_publish_runs_on_main_for_every_image_input() -> None:
    config = workflow()
    push = config["on"]["push"]
    assert push["branches"] == ["main"]
    assert "images/batch-runner/Dockerfile" in push["paths"]
    assert "scripts/build_batch_runner_image.py" in push["paths"]
    assert "packages/ge-core/**" in push["paths"]
    assert "uv.lock" in push["paths"]
    assert config["permissions"] == {"contents": "read", "id-token": "write"}


def test_each_provider_pushes_its_own_repository_at_main() -> None:
    """Red before: one shared repository let the second push overwrite `:main`."""
    job = workflow()["jobs"]["publish"]
    include = job["strategy"]["matrix"]["include"]
    assert include == [
        {"provider": "gcpbatch", "repository": "batch-runner"},
        {"provider": "awsbatch", "repository": "aws-batch-runner"},
    ]
    build = next(step for step in job["steps"] if step.get("id") == "build")
    assert "--repository ${{ matrix.repository }}" in build["run"]
    assert "--provider ${{ matrix.provider }}" in build["run"]
    assert "--image-version main" in build["run"]


def test_only_a_first_attempt_on_current_green_main_may_publish() -> None:
    """Codex security (PR 429): a re-run keeps the old run's SHA, so it must
    not be able to overwrite `:main` with an earlier revision."""
    config = workflow()
    publish = config["jobs"]["publish"]

    assert "github.run_attempt == 1" in publish["if"]
    guard = next(
        step
        for step in publish["steps"]
        if step.get("name", "").startswith("Require current main")
    )
    script = guard["run"]
    assert "git/ref/heads/main" in script
    assert 'test "$PUBLISH_SHA" = "$current_main"' in script
    assert 'test "$conclusion" = success' in script
    names = [step.get("name") or step.get("uses", "") for step in publish["steps"]]
    assert names.index(guard["name"]) < next(
        index for index, name in enumerate(names) if "actions/checkout" in name
    )
