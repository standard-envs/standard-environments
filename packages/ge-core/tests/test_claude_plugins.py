"""Pinned Claude Code plugins: fetched once at a commit, then their skills copied into
a role's skills folder, as Harbor ships skills to a session."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from ge_core.claude_plugins import all_pins, checkout, copy_skills, install
from ge_core.run_plugins import ClaudePluginPin, plugins_root

COMMIT = "173bd337fa639aac19ce7363d288836a074231a5"


def _repo(tmp_path: Path) -> tuple[Path, str]:
    """A git repository shaped like compound-engineering: `skills/<name>/SKILL.md`
    with a skill's own `scripts/`; its path and head commit."""
    repo = tmp_path / "upstream"
    skill = repo / "skills" / "ce-babysit-pr"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: ce-babysit-pr\n---\n")
    (skill / "scripts" / "pr-snapshot").write_text("#!/bin/sh\n")
    (repo / "skills" / "notes").mkdir()
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"],
    ):
        subprocess.run(argv, cwd=repo, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return repo, head


def test_alert_triage_pins_the_babysit_kit_for_its_executor() -> None:
    """The executor role's pin is the plugin set the image fetches."""
    root = plugins_root()
    assert root is not None
    (pin,) = all_pins(root)  # the triage row and the executor row pin the same commit
    assert (pin.name, pin.commit, pin.skills) == (
        "compound-engineering",
        COMMIT,
        "skills",
    )


def test_a_pin_names_a_github_repo_and_a_full_commit() -> None:
    """A branch, a short sha or another host is refused when the manifest loads."""
    for bad in (
        {"commit": "main"},
        {"commit": COMMIT[:12]},
        {"repo": "https://example.com/x/y.git"},
        {"skills": "../outside"},
    ):
        fields = {
            "name": "kit",
            "repo": "https://github.com/a/b.git",
            "commit": COMMIT,
            **bad,
        }
        with pytest.raises(ValidationError):
            ClaudePluginPin(**fields)


def test_install_fetches_the_commit_and_a_run_copies_its_skills(tmp_path: Path) -> None:
    """The commit lands once with no `.git`; each skill folder, scripts and all, is
    copied into the role's skills folder, and a folder with no SKILL.md is not."""
    repo, head = _repo(tmp_path)
    pin = ClaudePluginPin.model_construct(
        name="kit", repo=str(repo), commit=head, skills="skills"
    )
    base = tmp_path / "plugins"
    install([pin], base)
    assert not (checkout(pin, base) / ".git").exists()

    dest = tmp_path / "home" / ".claude" / "skills"
    dest.mkdir(parents=True)
    assert copy_skills([pin], dest, base) == ["ce-babysit-pr"]
    assert (dest / "ce-babysit-pr" / "scripts" / "pr-snapshot").is_file()
    assert not (dest / "notes").exists()


def test_install_fetch_does_not_start_detached_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`install` disables auto-maintenance on fetch before removing `.git`."""
    repo, head = _repo(tmp_path)
    pin = ClaudePluginPin.model_construct(
        name="kit", repo=str(repo), commit=head, skills="skills"
    )
    trace = tmp_path / "git-trace2.jsonl"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    install([pin], tmp_path / "plugins")

    events = [json.loads(line) for line in trace.read_text().splitlines() if line]
    assert any(event.get("event") == "cmd_name" for event in events)
    maintenance = [
        event.get("argv", [])
        for event in events
        if event.get("event") == "child_start"
        and "maintenance" in event.get("argv", [])
    ]
    # Reviewed 2026-11-28 (PR 2932): Git 2.56 spawns `git maintenance run --auto`
    # on `fetch` unconditionally (checking thresholds inside the child), so this
    # 1-commit hermetic repo fails red without GIT_NO_AUTO_MAINTENANCE.
    assert maintenance == []


def test_a_skill_already_in_the_home_is_never_replaced(tmp_path: Path) -> None:
    """The plugin's own skill keeps its name; a pinned skill of that name is refused."""
    repo, head = _repo(tmp_path)
    pin = ClaudePluginPin.model_construct(
        name="kit", repo=str(repo), commit=head, skills="skills"
    )
    base = tmp_path / "plugins"
    install([pin], base)
    dest = tmp_path / "skills"
    (dest / "ce-babysit-pr").mkdir(parents=True)
    with pytest.raises(ValueError, match="already in this HOME"):
        copy_skills([pin], dest, base)


def test_a_pin_the_image_did_not_fetch_is_refused(tmp_path: Path) -> None:
    """A run never starts with a kit missing from its image."""
    pin = ClaudePluginPin(name="kit", repo="https://github.com/a/b.git", commit=COMMIT)
    with pytest.raises(ValueError, match="not in this image"):
        copy_skills([pin], tmp_path, tmp_path / "plugins")


def test_the_executor_session_gets_the_kit_and_its_settings(tmp_path: Path) -> None:
    """alert-triage's executor HOME holds the pinned skills beside the plugin's own and
    its row's settings file; triage (where the fixer runs) gets the skills only."""
    from ge_core.plugin_exec import install_session_kit
    from ge_core.run_plugins import plugin

    root = plugins_root()
    assert root is not None
    found = plugin("alert-triage", root)
    (pin,) = all_pins(root)
    base = tmp_path / "plugins"
    kit = checkout(pin, base) / pin.skills / "ce-babysit-pr"
    kit.mkdir(parents=True)
    (kit / "SKILL.md").write_text("---\nname: ce-babysit-pr\n---\n")

    home = tmp_path / "executor"
    skills = home / ".claude" / "skills"
    (skills / "alert-triage").mkdir(parents=True)
    install_session_kit(found, "executor", home=home, skills=skills, base=base)
    assert sorted(p.name for p in skills.iterdir()) == ["alert-triage", "ce-babysit-pr"]
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["env"]["BASH_DEFAULT_TIMEOUT_MS"] == "600000"

    triage = tmp_path / "triage"
    install_session_kit(found, "triage", home=triage, skills=triage / "s", base=base)
    assert [p.name for p in (triage / "s").iterdir()] == ["ce-babysit-pr"]
    assert not (triage / ".claude").exists()
