"""The shipped external plugin loads from its manifest alone, as the image ships it."""

import shutil
from pathlib import Path

from ge_core.run_plugins import plugin


def test_the_card_loads_from_its_manifest_alone(tmp_path):
    """The hosted image holds an external plugin's `plugin.toml` and nothing else."""
    source = Path(__file__).resolve().parents[1]
    (tmp_path / "open-code-review").mkdir()
    shutil.copy(source / "plugin.toml", tmp_path / "open-code-review")

    found = plugin("open-code-review", tmp_path)

    assert found.manifest.external is True
    assert found.role_names == ("reviewer",)
    assert found.manifest.roles[0].harnesses == (
        "codex",
        "claude-code",
        "antigravity-cli",
    )
