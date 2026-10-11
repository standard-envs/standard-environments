"""In-app plugins: the shipped run-analysis manifest, a second plugin by folder alone,
and the manifests the loader refuses."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.config import Settings
from ge_core.run_plugins import PluginManifestError, load_plugins, plugin

REPO_PLUGINS = Path(__file__).resolve().parents[3] / "packages" / "plugins"


def _write_plugin(root: Path, name: str, extra: str = "") -> Path:
    """A minimal plugin folder with a skill entry and one included folder."""
    folder = root / name
    (folder / "src" / "skills" / "go").mkdir(parents=True)
    (folder / "src" / "skills" / "go" / "SKILL.md").write_text("---\nname: go\n---\n")
    (folder / "src" / "scripts").mkdir()
    (folder / "src" / "config").mkdir()
    (folder / "src" / "config" / "rules.toml").write_text(
        'archive_suffixes = [".zip"]\n'
    )
    (folder / "plugin.toml").write_text(
        f'name = "{name}"\ntitle = "T"\nversion = "1.0.0"\ndescription = "d"\n'
        'targets = ["jobs"]\nagent_timeout_sec = 60\n'
        f"{extra}"
        '[skill]\nname = "go"\nentry = "src/skills/go/SKILL.md"\n'
        'include = ["src/scripts"]\n'
        '[inputs]\nroot = "/app/in"\nomit_suffixes_from = "src/config/rules.toml"\n'
        '[report]\nentry = "SUMMARY.md"\nfiles = ["SUMMARY.md"]\ndirs = []\n'
    )
    return folder


def test_the_shipped_run_analysis_manifest_loads() -> None:
    """The repo's own plugin, read through the loader the launch uses."""
    found = plugin("run-analysis", REPO_PLUGINS)

    assert found.version == "0.3.0"
    assert found.targets == ("round", "run_group", "jobs")
    assert found.skill.name == "analyze-runs"
    assert found.skill_entry.name == "SKILL.md" and found.skill_entry.is_file()
    assert [path.name for path in found.skill_folders] == ["scripts", "config"]
    assert found.report.entry == "SUMMARY.md"
    assert ".tar.gz" in found.omit_suffixes


def test_a_second_plugin_is_a_folder_and_a_manifest(tmp_path: Path) -> None:
    """R2: the loader lists every manifest under the root, with no code naming them."""
    _write_plugin(tmp_path, "alpha")
    _write_plugin(tmp_path, "beta")

    assert [found.name for found in load_plugins(tmp_path)] == ["alpha", "beta"]
    assert plugin("beta", tmp_path).omit_suffixes == (".zip",)


def test_a_missing_skill_entry_is_refused_by_plugin_name(tmp_path: Path) -> None:
    """A manifest pointing at a SKILL.md that is not there fails at load, naming it."""
    folder = _write_plugin(tmp_path, "gamma")
    (folder / "src" / "skills" / "go" / "SKILL.md").unlink()

    with pytest.raises(PluginManifestError, match="gamma"):
        load_plugins(tmp_path)


def test_an_unknown_manifest_key_is_refused(tmp_path: Path) -> None:
    """A typo in a manifest fails at load instead of being ignored."""
    _write_plugin(tmp_path, "delta", extra='agnet = "codex"\n')

    with pytest.raises(PluginManifestError, match="delta"):
        load_plugins(tmp_path)


def test_an_unknown_plugin_name_is_refused(tmp_path: Path) -> None:
    """Asking for a plugin the root does not hold names it."""
    _write_plugin(tmp_path, "alpha")

    with pytest.raises(PluginManifestError, match="omega"):
        plugin("omega", tmp_path)


def test_settings_find_the_checkout_plugins_folder() -> None:
    """The default root is the checkout's (or image's) `packages/plugins`."""
    assert Settings().plugins_root == REPO_PLUGINS
