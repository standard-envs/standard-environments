"""A card pick (harness and credential kind) finds its runner row; nothing else names a CLI."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core.launcher.runners import RegistryError, load_registry, row_for  # noqa: E402

ROW = """
[{name}]
argv = ["agent", "{{prompt}}"]
stdin = "closed"
metadata = "codex_rollout"
{extra}
[{name}.skills]
copy_to = "{{home}}/skills"
[{name}.permissions]
sandbox = "workspace-write"
writable_roots = ["{{workdir}}"]
network = false
"""


def _registry(tmp_path: Path, *rows: tuple[str, str]) -> dict:
    """A registry of rows, each (name, extra keys)."""
    path = tmp_path / "runners.toml"
    path.write_text("".join(ROW.format(name=name, extra=extra) for name, extra in rows))
    return load_registry(path)


def test_the_packaged_codex_picks_find_their_ci_rows() -> None:
    """A Codex sign-in is codex-ci and a Codex API key codex-ci-key, each as one main agent."""
    registry = load_registry()

    assert row_for(registry, "codex", "sign_in").name == "codex-ci"
    assert row_for(registry, "codex", "api_key").name == "codex-ci-key"
    assert {row_for(registry, "codex", c).team for c in ("sign_in", "api_key")} == {"one"}
    # Rows for evals and laptops name no pick, so an order never lands on one.
    assert registry["codex"].harness is None and registry["codex-net"].credential is None


def test_no_runner_rows_install_calls_sudo() -> None:
    """Review jobs run on an image without sudo, so an install that needs it fails the job."""
    registry = load_registry()

    assert [name for name, row in registry.items() if "sudo" in (row.install or "")] == []


def test_the_antigravity_install_puts_agy_in_npms_global_bin(tmp_path: Path) -> None:
    """The row's last line copies the tool next to the CLIs `npm install -g` installs."""
    last = load_registry()["agy-ci"].install.strip().splitlines()[-1]
    got, prefix = tmp_path / "got", tmp_path / "prefix"
    (prefix / "bin").mkdir(parents=True)
    got.mkdir()
    (got / "antigravity").write_text("#!/bin/sh\n")
    env = {**os.environ, "got": str(got), "npm_config_prefix": str(prefix)}

    done = subprocess.run(["bash", "-ec", last], env=env, capture_output=True, text=True)

    assert done.returncode == 0, done.stderr
    assert os.access(prefix / "bin" / "agy", os.X_OK)


def test_a_pick_with_no_row_or_two_rows_is_refused_by_name(tmp_path: Path) -> None:
    """The refusal names the pick, so the job log says which row is missing or doubled."""
    pick = 'harness = "agy"\ncredential = "sign_in"\nteam = "separate"'
    registry = _registry(tmp_path, ("a", pick), ("b", pick), ("plain", ""))

    assert row_for(_registry(tmp_path, ("a", pick)), "agy", "sign_in").team == "separate"
    with pytest.raises(RegistryError, match="agy on a sign_in pick: a, b"):
        row_for(registry, "agy", "sign_in")
    with pytest.raises(RegistryError, match="agy on a api_key pick: none"):
        row_for(registry, "agy", "api_key")


@pytest.mark.parametrize("extra", ['credential = "password"', 'team = "pair"'])
def test_a_row_with_an_unknown_credential_or_team_does_not_load(tmp_path: Path, extra: str) -> None:
    """A typo in a row fails the registry, not a review half way through."""
    with pytest.raises(RegistryError):
        _registry(tmp_path, ("bad", extra))


def test_one_claude_code_row_serves_both_kinds_of_pick_as_separate_reviewers() -> None:
    """The row names no credential: the two kinds differ only in the order's variables."""
    registry = load_registry()

    rows = {row_for(registry, "claude-code", kind).name for kind in ("sign_in", "api_key")}

    assert rows == {"claude-ci"}
    assert (registry["claude-ci"].team, registry["claude-ci"].metadata) == (
        "separate",
        "claude_session",
    )


def test_a_rows_files_are_written_into_the_agents_home_before_the_orders(tmp_path: Path) -> None:
    """Claude Code's settings confine its commands' writes; the order's files win."""
    import json

    from review_core.launcher.runners import agent_env

    entry, home, order = load_registry()["claude-ci"], tmp_path / "home", tmp_path / "order"
    home.mkdir()
    ctx = {"home": str(home), "workdir": str(tmp_path)}

    agent_env(entry, ctx)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["sandbox"] == {
        "enabled": True, "allowUnsandboxedCommands": False, "network": {"allowedDomains": []},
    }  # fmt: skip
    # The row does not claim a network block it does not have (probed 2026-11-12).
    assert entry.permissions.network is True
    assert settings["permissions"]["deny"] == ["WebFetch", "WebSearch"]

    (order / ".claude").mkdir(parents=True)
    (order / ".claude" / "settings.json").write_text("{}")
    agent_env(entry, ctx, None, order)
    assert (home / ".claude" / "settings.json").read_text() == "{}"
