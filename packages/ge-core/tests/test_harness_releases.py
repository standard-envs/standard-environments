"""Harness release rows, re-derived from the pinned Harbor installers they describe."""

from __future__ import annotations

import importlib
import inspect
from typing import Any

import pytest
from harbor.agents.factory import AgentFactory
from harbor.models.agent.name import AgentName

from ge_core.harbor.harness_releases import (
    HARNESS_RELEASES,
    HarnessRelease,
    ReleaseArtifact,
    ReleaseSource,
    VersionCheck,
    admits_release_digests,
    bare_version,
    check_reported_version,
    harness_release,
    pinned_version,
    release_digests_value,
)
from ge_core.pinned_clis import UPDATE_OFF

#: Pinned installers whose ``install()`` never reads the requested version.
_IGNORES_VERSION = ("aider",)
_UNSAFE = ("1.2.3;id", "$(id)", "1.2.3 && id", "1.2.3\nid", "`id`", "1.2.3|sh")


def _agent_class(harness: str) -> Any:
    module_path, _, name = AgentFactory._AGENT_MAP[AgentName(harness)].partition(":")
    return getattr(importlib.import_module(module_path), name)


def _row(**overrides: object) -> HarnessRelease:
    fields: dict[str, object] = {
        "harness": "claude-code",
        "version_kwarg": "version",
        "source": ReleaseSource.NPM,
        "package": "@anthropic-ai/claude-code",
        "version_shape": r"^\d+\.\d+\.\d+$",
        "self_reports_version": True,
    }
    return HarnessRelease(**{**fields, **overrides})  # type: ignore[arg-type]


def test_the_rows_are_the_npm_harnesses_agy_and_the_two_channel_pointers() -> None:
    assert set(HARNESS_RELEASES) == {
        "claude-code",
        "codex",
        "gemini-cli",
        "antigravity-cli",
        "grok-build",
        "cursor-cli",
    }
    assert {
        row.harness: (row.source, row.package) for row in HARNESS_RELEASES.values()
    } == {
        "claude-code": (ReleaseSource.NPM, "@anthropic-ai/claude-code"),
        "codex": (ReleaseSource.NPM, "@openai/codex"),
        "gemini-cli": (ReleaseSource.NPM, "@google/gemini-cli"),
        "antigravity-cli": (ReleaseSource.GITHUB, "google-antigravity/antigravity-cli"),
        "grok-build": (ReleaseSource.CHANNEL, "https://x.ai/cli/stable"),
        "cursor-cli": (ReleaseSource.CHANNEL, "https://cursor.com/install"),
    }


@pytest.mark.parametrize("harness", sorted(HARNESS_RELEASES))
def test_each_row_names_a_pinned_harbor_agent(harness: str) -> None:
    assert AgentName(harness) in AgentFactory._AGENT_MAP


@pytest.mark.parametrize("harness", sorted(HARNESS_RELEASES))
def test_each_pinnable_harness_declares_its_update_switch(harness: str) -> None:
    """A pin holds only if the CLI cannot replace itself mid-trial, so every row
    states its switch in `pinned_clis.toml` (an empty one when none is needed)."""
    assert harness in UPDATE_OFF


@pytest.mark.parametrize("harness", sorted(HARNESS_RELEASES))
def test_each_installer_reads_its_version_kwarg_and_installs_the_package(
    harness: str,
) -> None:
    row = HARNESS_RELEASES[harness]
    agent = _agent_class(harness)
    assert row.version_kwarg in inspect.signature(agent.__init__).parameters or (
        row.version_kwarg == "version"
    )
    install = inspect.getsource(agent.install)
    assert f"self._{row.version_kwarg}" in install
    if row.source is ReleaseSource.GITHUB:
        # A GitHub installer downloads the row's repo's release assets by name.
        module = inspect.getsource(inspect.getmodule(agent))  # type: ignore[arg-type]
        assert f"github.com/{row.package}/releases/download" in module
        assert row.artifact is not None
        for asset in row.artifact.github_assets.values():
            prefix = asset.split("linux")[0]
            assert prefix in module, asset
    elif row.source is ReleaseSource.CHANNEL:
        # The installer names the pointer, or the install script beside it.
        module = inspect.getsource(inspect.getmodule(agent))  # type: ignore[arg-type]
        install_script = f"{row.package.rsplit('/', 1)[0]}/install.sh"
        assert row.package in module or install_script in module
    else:
        assert row.package in install
    if row.digests_kwarg is not None:
        accepted = set(inspect.signature(agent.__init__).parameters)
        accepted |= set(
            getattr(getattr(agent, "options_model", None), "model_fields", {})
        )
        assert row.digests_kwarg in accepted


@pytest.mark.parametrize("harness", _IGNORES_VERSION)
def test_an_installer_that_ignores_the_version_has_no_row(harness: str) -> None:
    assert "self._version" not in inspect.getsource(_agent_class(harness).install)
    assert harness_release(harness) is None


@pytest.mark.parametrize("harness", sorted(HARNESS_RELEASES))
def test_self_reports_version_matches_the_trajectory_builder(harness: str) -> None:
    # An ATIF agent built from ``self.version()`` echoes the request back.
    module = inspect.getmodule(_agent_class(harness))
    echoes = "version=self.version()" in inspect.getsource(module)  # type: ignore[arg-type]
    assert HARNESS_RELEASES[harness].self_reports_version is not echoes


def test_gemini_cannot_self_report_but_claude_and_codex_can() -> None:
    assert HARNESS_RELEASES["claude-code"].self_reports_version
    assert HARNESS_RELEASES["codex"].self_reports_version
    assert not HARNESS_RELEASES["gemini-cli"].self_reports_version


def test_lookup() -> None:
    assert harness_release("claude-code") is HARNESS_RELEASES["claude-code"]
    assert harness_release("antigravity-cli") is HARNESS_RELEASES["antigravity-cli"]
    assert harness_release("aider") is None


@pytest.mark.parametrize("harness", sorted(HARNESS_RELEASES))
@pytest.mark.parametrize("value", _UNSAFE)
def test_no_row_admits_a_shell_metacharacter(harness: str, value: str) -> None:
    assert not HARNESS_RELEASES[harness].admits(value)


@pytest.mark.parametrize("value", ["2.1.280", "0.156.1", "0.60.0"])
def test_a_plain_release_is_admitted(value: str) -> None:
    assert _row().admits(value)


@pytest.mark.parametrize("value", ["", "2.1", "v2.1.280", "2.1.280-beta", " 2.1.280"])
def test_the_npm_shape_refuses_anything_but_a_stable_release(value: str) -> None:
    assert not _row().admits(value)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"version_kwarg": ""}, "kwarg"),
        ({"version_shape": r"\d+\.\d+\.\d+"}, "anchored"),
        ({"version_shape": r"^\d+\.\d+\.\d+"}, "anchored"),
        ({"version_shape": r"^(\d+$"}, "compile"),
        ({"version_shape": r"^.*$"}, "unsafe"),
        ({"package": ""}, "package"),
    ],
)
def test_a_malformed_row_is_refused(overrides: dict[str, object], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        _row(**overrides)


@pytest.mark.parametrize(
    ("artifact", "reason"),
    [
        ({"member": "", "npm_platform_suffix": "-linux-x64"}, "member"),
        ({"member": "../agy", "npm_platform_suffix": "-linux-x64"}, "member"),
        ({"member": "codex"}, "exactly one"),
        (
            {
                "member": "agy",
                "npm_platform_suffix": "-linux-x64",
                "github_assets": {"linux_x64": "a.tar.gz"},
            },
            "exactly one",
        ),
        ({"member": "agy", "github_assets": {"linux_arm64": "a.tar.gz"}}, "linux_x64"),
        ({"member": "agy", "github_assets": {"darwin_arm64": "a.tar.gz"}}, "linux"),
    ],
)
def test_a_malformed_artifact_recipe_is_refused(
    artifact: dict[str, object], reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        ReleaseArtifact(**artifact)  # type: ignore[arg-type]


def test_a_digests_kwarg_needs_github_assets_to_digest() -> None:
    npm = ReleaseArtifact(member="codex", npm_platform_suffix="-linux-x64")
    with pytest.raises(ValueError, match="digests kwarg"):
        _row(artifact=npm, digests_kwarg="version_digests")


def test_the_version_picker_offers_the_newest_ten_releases() -> None:
    """Principal, 2026-10-01: the dropdown keeps a rolling window of ten."""
    from ge_core.config import Settings

    assert Settings.model_fields["harness_version_window"].default == 10


def test_codex_lists_from_its_npm_linux_build() -> None:
    artifact = HARNESS_RELEASES["codex"].artifact
    assert artifact is not None
    assert artifact.npm_platform_suffix == "-linux-x64"
    assert HARNESS_RELEASES["claude-code"].artifact is None


def test_the_pin_is_read_from_the_rows_kwarg_only() -> None:
    assert pinned_version("claude-code", {"version": "2.1.280"}) == "2.1.280"
    assert pinned_version("claude-code", {"max_turns": 12}) is None
    assert pinned_version("claude-code", "not-a-mapping") is None
    assert pinned_version("claude-code", {"version": 2}) is None
    assert pinned_version("aider", {"version": "1.0.0"}) is None


@pytest.mark.parametrize("selector", ["latest", "2.1.280-beta.1", "2.1.280; id"])
def test_a_selector_the_row_does_not_admit_is_not_a_pin(selector: str) -> None:
    """Codex, PR 492: an npm tag or prerelease is not an exact release pin."""
    assert pinned_version("claude-code", {"version": selector}) is None


@pytest.mark.parametrize(
    ("harness", "pinned", "reported", "expected"),
    (
        ("claude-code", "2.1.280", "2.1.280", VersionCheck.MATCH),
        ("claude-code", "2.1.280", "2.1.279", VersionCheck.MISMATCH),
        ("codex", "0.156.1", "0.157.0", VersionCheck.MISMATCH),
        ("claude-code", "2.1.280", None, VersionCheck.UNVERIFIED),
        ("claude-code", "2.1.280", "unknown", VersionCheck.UNVERIFIED),
        ("gemini-cli", "0.40.0", "0.40.0", VersionCheck.UNVERIFIED),
        ("gemini-cli", "0.40.0", "0.39.0", VersionCheck.UNVERIFIED),
        ("claude-code", None, "2.1.279", None),
        ("aider", "1.0.0", "1.0.1", None),
    ),
)
def test_a_pinned_release_is_checked_only_against_a_real_self_report(
    harness: str, pinned: str | None, reported: str | None, expected: object
) -> None:
    assert check_reported_version(harness, pinned=pinned, reported=reported) == expected


# Digests as `adapters/github_releases._artifact` records them for agy 1.1.28.
_X64 = "sha256:074ff4f732a750ad727aeed5fc82ed34b1fb72fda2a6ceba6c8e652ffd0a94b0"
_ARM = "sha256:789420d2937393498eb158c4af8321d78c387e31c861db0c79627879509aa8a8"
_AGY = HARNESS_RELEASES["antigravity-cli"]


def test_a_pin_writes_the_version_and_any_digests_kwarg() -> None:
    assert _AGY.pin_kwargs == ("version", "version_digests")
    assert HARNESS_RELEASES["codex"].pin_kwargs == ("version",)


def test_the_digests_value_names_only_the_rows_platforms() -> None:
    recorded = {"linux_x64": _X64, "linux_arm64": _ARM, "mac_arm64": _X64}

    value = release_digests_value(_AGY, recorded)

    assert value == f"linux_arm64={_ARM},linux_x64={_X64}"
    assert admits_release_digests(_AGY, value)


def test_no_digests_value_without_the_listing_platform() -> None:
    assert release_digests_value(_AGY, {"linux_arm64": _ARM}) is None
    assert release_digests_value(HARNESS_RELEASES["codex"], {"linux_x64": _X64}) is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        f"linux_x64={_X64};id",
        "linux_x64=sha256:abc",
        f"mac_arm64={_X64}",
        f"linux_x64={_X64},linux_x64={_X64}",
        f"linux_x64 ={_X64}",
        "$(id)",
    ],
)
def test_a_runner_refuses_a_digests_value_the_row_never_recorded(value: str) -> None:
    assert not admits_release_digests(_AGY, value)


@pytest.mark.parametrize(
    ("captured", "expected"),
    [
        ("0.62.0", "0.62.0"),
        ("  2.1.280\n", "2.1.280"),
        ("0.162.1-rc.1", "0.162.1-rc.1"),
        ("unknown", "unknown"),
        ("version 0.1.0", "0.1.0"),
        ("claude 2.1.280 (Claude Code)", "2.1.280"),
        ("codex-cli 0.46.0 (Python 3.12)", "0.46.0"),
        # A `v` the CLI printed is dropped, bare or decorated, as pins never carry it.
        ("v0.156.1", "0.156.1"),
        ("codex v0.156.1", "0.156.1"),
        ("WARNING: update\nv0.156.1", "0.156.1"),
        ("Unknown", "unknown"),
        # A bare token that is no number is still the version Harbor recorded (goose).
        ("stable", "stable"),
        ("X 1.2.3\nDone.", "unknown"),
        # Warnings first, the CLI's own line last (OpenHands).
        (
            "a.py:10: AuthlibDeprecationWarning: use joserfc.\n"
            "It will be compatible before version 2.0.0.\n"
            "OpenHands version: 0.62.0",
            "0.62.0",
        ),
        # No version anywhere, or one only in a warning above the last line.
        ('WARNING: no aliases (codex_home: AbsolutePathBuf("/tmp/.codex"))', "unknown"),
        ("removed in 2.0.0.\nready", "unknown"),
        ("", "unknown"),
        ("9" * 70 + ".1", "unknown"),
    ],
)
def test_a_captured_version_is_cut_to_the_bare_version_or_unknown(
    captured: str, expected: str
) -> None:
    """Warnings and runtimes around a CLI's version never become its identity."""
    assert bare_version(captured) == expected


@pytest.mark.parametrize("harness", sorted(HARNESS_RELEASES))
def test_a_printed_v_records_a_version_the_release_row_admits(harness: str) -> None:
    """A CLI printing `v` plus its release records the pin, so a round can be replayed."""
    sample = {
        "cursor-cli": "2026.11.13-eacade1",
    }.get(harness, "0.156.1")
    assert HARNESS_RELEASES[harness].admits(bare_version(f"{harness} v{sample}"))
