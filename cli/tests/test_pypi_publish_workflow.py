"""Check the CLI release workflow's publishing configuration."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/pypi-publish.yml"


def _workflow() -> dict:
    """Read Actions configuration using its literal keys and values."""
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_releases_on_the_same_ref_do_not_overlap() -> None:
    """A new run waits for an active release of the same tag to finish."""
    concurrency = _workflow()["concurrency"]
    assert concurrency["group"] == "pypi-publish-${{ github.ref }}"
    assert concurrency["cancel-in-progress"] == "false"


def test_cli_release_build_uses_no_shared_uv_cache() -> None:
    """The build runner's default cache setting cannot affect releases."""
    steps = _workflow()["jobs"]["build"]["steps"]
    setup_uv = next(
        step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")
    )
    assert setup_uv["with"]["enable-cache"] == "false"
