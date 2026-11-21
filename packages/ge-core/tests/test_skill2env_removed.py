"""Skill2Env's conversion code was removed on 2026-11-21 and stays removed."""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
# Each folder the conversion code lived in, with the modules deleted from it.
REMOVED = {
    "packages/ge-core/src/ge_core/plugins/skill2env": (
        "__init__.py",
        "__main__.py",
        "contracts.py",
        "creator_image.py",
        "engine.py",
        "gcp_runner.py",
        "local_runner.py",
        "local_runtime.py",
        "plugin.py",
        "project.py",
        "runtime.py",
        "sources.py",
    ),
    "packages/ge-core/src/ge_core/plugins/skill2env/_upstream": (
        "__init__.py",
        "__main__.py",
        "axes.py",
        "batch.py",
        "buildaudit.py",
        "bundle.py",
        "cli.py",
        "generator.py",
        "models.py",
        "output.py",
        "pipeline.py",
        "prompts.py",
        "submit.py",
        "task_config.py",
        "tracker.py",
        "validation.py",
    ),
}


@pytest.mark.parametrize(
    ("folder", "name"),
    [(folder, name) for folder, names in REMOVED.items() for name in names],
)
def test_removed_skill2env_module_is_not_restored(folder: str, name: str) -> None:
    """A conversion module deleted with Skill2Env is not added back."""
    assert not (REPO_ROOT / folder / name).exists()
