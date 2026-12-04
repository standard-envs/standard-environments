"""Tests for `scripts/hosted_image_plugins.py`: the plugin paths the image ships."""

from __future__ import annotations

import subprocess
from pathlib import PurePosixPath

from hosted_image_test_support import SCRIPTS, _load
from hosted_image_test_support import (
    _no_host_images as _no_host_images,
)


def test_every_file_a_plugin_manifest_names_ships_in_the_image() -> None:
    """A role's `claude_settings` is copied from the plugin folder in the image, so it
    must sit under a path `plugin_paths` ships (PR 1773: alert triage's did not)."""
    from ge_core.run_plugins import load_plugins

    module = _load("hosted_image_plugins")
    shipped = [PurePosixPath(path) for path in module.plugin_paths()]
    root = SCRIPTS.parent / "packages" / "plugins"
    named = [
        PurePosixPath("packages/plugins") / found.folder.name / role.claude_settings
        for found in load_plugins(root)
        for role in found.manifest.roles
        if role.claude_settings is not None
    ]
    assert named, "no manifest names a claude_settings file to check"
    unshipped = [
        str(path)
        for path in named
        if not any(path == item or item in path.parents for item in shipped)
    ]
    assert unshipped == []


def test_the_image_ships_only_the_shared_components_a_plugin_bakes(monkeypatch) -> None:
    """A component under `packages/plugins/shared/` no running plugin's `[skill] shared`
    names stays out of the image; the one a plugin bakes ships."""
    module = _load("hosted_image_plugins")
    files = {
        "packages/plugins/run-analysis/plugin.toml": (
            '[skill]\nshared = ["failure-analysis"]\n'
        ),
        "packages/plugins/shared/failure-analysis/METHOD.md": "",
        "packages/plugins/shared/unused/NOTES.md": "",
    }

    def run(command, **_kwargs):
        """`git ls-tree` lists the fake HEAD; `git show HEAD:<path>` reads a file."""
        text = (
            "\n".join(files)
            if "ls-tree" in command
            else files[command[-1].removeprefix("HEAD:")]
        )
        return subprocess.CompletedProcess(command, 0, stdout=text)

    monkeypatch.setattr(module.subprocess, "run", run)
    shipped = module.plugin_paths()
    assert "packages/plugins/shared/failure-analysis" in shipped
    assert not [
        path
        for path in shipped
        if path in {"packages/plugins/shared", "packages/plugins/shared/unused"}
    ]
