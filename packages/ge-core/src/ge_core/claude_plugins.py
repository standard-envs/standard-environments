"""Claude Code plugins a plugin role's session gets, shipped as Harbor ships skills:
the image fetches each pinned commit once, and a run copies the role's skills into its
harness row's `skills_dir` in HOME (`~/.claude/skills/` for Claude Code).

    python -m ge_core.claude_plugins install --dest /opt/ge/claude-plugins
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

from ge_core.git_cmd import GIT_NO_AUTO_MAINTENANCE
from ge_core.run_plugins import ClaudePluginPin, load_plugins, plugins_root

#: Where the plugin-run image keeps each fetched plugin (images/plugin-run/Dockerfile).
CLAUDE_PLUGINS_DIR = Path("/opt/ge/claude-plugins")


def checkout(pin: ClaudePluginPin, base: Path = CLAUDE_PLUGINS_DIR) -> Path:
    """Where *pin*'s commit is fetched: one folder per name and commit."""
    return base / f"{pin.name}-{pin.commit[:12]}"


def all_pins(root: Path) -> list[ClaudePluginPin]:
    """Every pin the plugins under *root* name, once each; one name at two commits is
    refused, so a run never gets a version the image did not fetch."""
    pins: dict[str, ClaudePluginPin] = {}
    for plugin in load_plugins(root):
        for role in plugin.manifest.roles:
            for pin in role.claude_plugins:
                seen = pins.setdefault(pin.name, pin)
                if seen != pin:
                    raise ValueError(f"claude plugin {pin.name!r} is pinned twice")
    return list(pins.values())


def install(pins: Iterable[ClaudePluginPin], dest: Path) -> None:
    """Fetch each pin's commit into *dest* (git checks the commit is the one named)."""
    for pin in pins:
        target = checkout(pin, dest)
        # Reviewed 2026-11-11 (PR 1773): no partial checkout survives. Its one caller is
        # one Dockerfile RUN into a fresh dest; a failure fails that step, and Docker
        # keeps no layer from a failed RUN, so a rebuild starts with no target.
        if target.exists():
            continue
        target.mkdir(parents=True)
        for argv in (
            ["git", "init", "-q"],
            [
                "git",
                *GIT_NO_AUTO_MAINTENANCE,
                "fetch",
                "-q",
                "--depth",
                "1",
                pin.repo,
                pin.commit,
            ],
            # Reviewed 2026-11-28 (PR 2932): `git checkout` does not run
            # auto-maintenance; test_install_fetch_does_not_start_detached_maintenance
            # traces init, fetch, and checkout under GIT_TRACE2_EVENT (0 spawns).
            ["git", "checkout", "-q", "--detach", pin.commit],
        ):
            subprocess.run(argv, cwd=target, check=True)
        shutil.rmtree(target / ".git")
        if not (target / pin.skills).is_dir():
            raise ValueError(f"claude plugin {pin.name!r} has no {pin.skills}/")


def copy_skills(
    pins: Sequence[ClaudePluginPin], dest: Path, base: Path = CLAUDE_PLUGINS_DIR
) -> list[str]:
    """Copy each pin's skills into *dest*, the role's skills folder; the names copied.
    A name already there or in two plugins is refused, never silently replaced."""
    copied: list[str] = []
    for pin in pins:
        source = checkout(pin, base) / pin.skills
        if not source.is_dir():
            raise ValueError(f"claude plugin {pin.name!r} is not in this image")
        for skill in sorted(p for p in source.iterdir() if (p / "SKILL.md").is_file()):
            if skill.name in copied or (dest / skill.name).exists():
                raise ValueError(f"skill {skill.name!r} is already in this HOME")
            shutil.copytree(skill, dest / skill.name, symlinks=True)
            copied.append(skill.name)
    return copied


def main(argv: Sequence[str] | None = None) -> int:
    """`install --dest DIR`: fetch every plugin the plugins root pins."""
    parser = argparse.ArgumentParser(prog="python -m ge_core.claude_plugins")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("install")
    fetch.add_argument("--dest", type=Path, default=CLAUDE_PLUGINS_DIR)
    args = parser.parse_args(argv)
    root = plugins_root()
    if root is None:
        parser.error("no plugins root (set GE_PLUGINS_ROOT)")
    install(all_pins(root), args.dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
