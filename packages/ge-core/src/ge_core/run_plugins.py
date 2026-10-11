"""In-app plugins: folders under `packages/plugins/` the app reads and ships.

Each folder's `plugin.toml` declares the plugin's targets, the skill folder its agent
installs, where its inputs are staged and which output files make its report. A second
plugin is a new folder; nothing here names one.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MANIFEST_NAME = "plugin.toml"

#: The analysis targets a plugin may accept (`ge_api.analysis_targets.AnalysisTarget`).
TargetKind = Literal["round", "run_group", "jobs"]


class PluginManifestError(ValueError):
    """A plugin folder whose manifest cannot be used, named by its folder."""


class _Strict(BaseModel):
    """Manifest tables refuse unknown keys, so a typo fails at load."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class SkillSpec(_Strict):
    """The folder the agent installs: `entry` at its root, `include` beside it."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    entry: str
    include: tuple[str, ...] = ()


class InputSpec(_Strict):
    """Where inputs are staged in the container, and which names are left out."""

    root: str = Field(pattern=r"^/[^\s]*$")
    omit_suffixes_from: str


class ReportSpec(_Strict):
    """The output files the app records as the plugin's report."""

    entry: str
    files: tuple[str, ...]
    dirs: tuple[str, ...] = ()


class PluginManifest(_Strict):
    """One `plugin.toml`."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    title: str = Field(min_length=1)
    version: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1)
    targets: tuple[TargetKind, ...] = Field(min_length=1)
    agent_timeout_sec: int = Field(gt=0)
    skill: SkillSpec
    inputs: InputSpec
    report: ReportSpec


@dataclass(frozen=True, slots=True)
class Plugin:
    """A loaded plugin: its manifest plus the resolved paths the manifest names."""

    manifest: PluginManifest
    folder: Path
    skill_entry: Path
    skill_folders: tuple[Path, ...]
    omit_suffixes: tuple[str, ...]

    @property
    def name(self) -> str:
        """The plugin's name, as rows and job configs key it."""
        return self.manifest.name

    @property
    def version(self) -> str:
        """The plugin's version, recorded on each analysis it produces."""
        return self.manifest.version

    @property
    def targets(self) -> tuple[str, ...]:
        """The analysis target kinds the plugin reads."""
        return self.manifest.targets

    @property
    def skill(self) -> SkillSpec:
        """The skill folder spec."""
        return self.manifest.skill

    @property
    def inputs(self) -> InputSpec:
        """The input staging spec."""
        return self.manifest.inputs

    @property
    def report(self) -> ReportSpec:
        """The report spec."""
        return self.manifest.report


def _inside(folder: Path, relative: str, name: str) -> Path:
    """*relative* resolved under *folder*; a path that escapes it is refused."""
    path = (folder / relative).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise PluginManifestError(f"{name}: {relative!r} is outside the plugin folder")
    return path


def _load(folder: Path) -> Plugin:
    """Read and check one plugin folder."""
    name = folder.name
    try:
        raw = tomllib.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest = PluginManifest.model_validate(raw)
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as exc:
        raise PluginManifestError(f"{name}: {exc}") from exc
    if manifest.name != name:
        raise PluginManifestError(f"{name}: manifest names {manifest.name!r}")
    entry = _inside(folder, manifest.skill.entry, name)
    if not entry.is_file():
        raise PluginManifestError(
            f"{name}: skill entry {manifest.skill.entry} is missing"
        )
    folders = tuple(_inside(folder, path, name) for path in manifest.skill.include)
    missing = [path.name for path in folders if not path.is_dir()]
    if missing:
        raise PluginManifestError(f"{name}: skill folders {missing} are missing")
    rules = _inside(folder, manifest.inputs.omit_suffixes_from, name)
    try:
        suffixes = tomllib.loads(rules.read_text(encoding="utf-8"))["archive_suffixes"]
    except (OSError, tomllib.TOMLDecodeError, KeyError) as exc:
        raise PluginManifestError(
            f"{name}: no archive_suffixes in {rules.name}"
        ) from exc
    return Plugin(manifest, folder, entry, folders, tuple(str(s) for s in suffixes))


def load_plugins(root: Path) -> tuple[Plugin, ...]:
    """Every plugin under *root*, by folder name; a bad manifest fails the load."""
    if not root.is_dir():
        return ()
    return tuple(
        _load(folder)
        for folder in sorted(root.iterdir())
        if (folder / MANIFEST_NAME).is_file()
    )


def plugin(name: str, root: Path) -> Plugin:
    """The plugin called *name* under *root*."""
    found = next((item for item in load_plugins(root) if item.name == name), None)
    if found is None:
        raise PluginManifestError(f"no plugin named {name!r} in {root}")
    return found
