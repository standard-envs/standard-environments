"""The relay's pinned release and plugin wire types (ticket 144)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_core.relay.plugin_protocol import (
    PluginOp,
    PluginRequest,
    accept,
    reject,
)
from ge_core.relay.release import load_frp_release, pinned_frp_release


def test_pinned_release_is_exact_complete_and_quarantined() -> None:
    release = pinned_frp_release()
    assert release.version == "0.71.0"
    assert set(release.assets) == {
        "linux_amd64",
        "linux_arm64",
        "darwin_amd64",
        "darwin_arm64",
        "windows_amd64",
        "windows_arm64",
    }
    for asset in release.assets.values():
        assert asset.url.endswith(asset.asset)
        assert asset.url.startswith(
            "https://github.com/fatedier/frp/releases/download/v0.71.0/"
        )
        assert len(asset.sha256) == 64
    assert release.binary_name("windows_amd64") == "frpc.exe"
    assert release.binary_name("linux_arm64") == "frpc"
    published = datetime.fromisoformat(release.published_at.replace("Z", "+00:00"))
    # Intuition 12: at least two weeks old when adopted (manifest dated 2026-09-02).
    assert datetime(2026, 9, 2, tzinfo=UTC) - published >= timedelta(days=14)


def test_manifest_refuses_ranges_and_missing_digests(tmp_path: Path) -> None:
    bad = tmp_path / "frp-release.toml"
    bad.write_text(
        'version = "0.71"\npublished_at = "x"\n'
        'url_template = "https://github.com/fatedier/frp/releases/download/v{version}/{asset}"\n'
        '[assets.linux_amd64]\nasset = "frp_0.71_linux_amd64.tar.gz"\nsha256 = "abc"\n'
    )
    with pytest.raises(ValueError):
        load_frp_release(bad)
    elsewhere = tmp_path / "other.toml"
    elsewhere.write_text(
        'version = "0.71.0"\npublished_at = "x"\n'
        'url_template = "https://example.com/{version}/{asset}"\n'
        '[assets.linux_amd64]\nasset = "frp_0.71.0_linux_amd64.tar.gz"\nsha256 = "'
        + "0" * 64
        + '"\n'
    )
    with pytest.raises(ValueError, match="fatedier/frp"):
        load_frp_release(elsewhere)


def test_plugin_request_reads_the_fields_the_plugin_decides_on() -> None:
    request = PluginRequest.model_validate(
        {
            "version": "0.1.0",
            "op": "NewProxy",
            "content": {
                "user": "1a2b3c4d",
                "metas": {"token": "tok"},
                "proxy_name": "1a2b3c4d.models",
                "proxy_type": "tcp",
                "remote_port": 20001,
                "unknown": True,
            },
        }
    )
    assert request.op is PluginOp.NEW_PROXY
    assert request.user == "1a2b3c4d" and request.token == "tok"
    assert request.proxy_name == "1a2b3c4d.models"
    assert request.proxy_type == "tcp" and request.remote_port == 20001
    empty = PluginRequest(op=PluginOp.PING)
    assert empty.user == "" and empty.token == "" and empty.remote_port is None
    assert accept().model_dump() == {
        "reject": False,
        "reject_reason": "",
        "unchange": True,
        "content": None,
    }
    assert reject("no").model_dump()["reject_reason"] == "no"


def test_manifest_refuses_asset_names_outside_the_release_shape(tmp_path: Path) -> None:
    bad = tmp_path / "frp-release.toml"
    bad.write_text(
        'version = "0.71.0"\n'
        'published_at = "2026-08-14T06:36:29Z"\n'
        'url_template = "https://github.com/fatedier/frp/releases/download/v{version}/{asset}"\n'
        "[assets.linux_amd64]\n"
        'asset = "frp_0.71.0_linux_amd64_evil/../x.tar.gz"\n'
        'sha256 = "' + "a" * 64 + '"\n'
    )
    with pytest.raises(ValueError, match="does not match"):
        load_frp_release(bad)


def test_run_commands_refuse_shell_text_in_the_config_path() -> None:
    from ge_core.relay.connector_config import run_commands

    assert run_commands("frpc.toml")["linux"] == "./frpc -c frpc.toml"
    with pytest.raises(ValueError):
        run_commands("frpc.toml; rm -rf ~")
    with pytest.raises(ValueError):
        run_commands("../frpc.toml")


def test_relay_public_host_refuses_toml_and_shell_metacharacters() -> None:
    from ge_core.config import RelaySettings

    assert (
        RelaySettings(public_host="Relay.Example.COM").public_host
        == "relay.example.com"
    )
    for bad in ('relay"\nserverPort = 1', "relay example", "relay/x", "-relay"):
        with pytest.raises(ValueError):
            RelaySettings(public_host=bad)
