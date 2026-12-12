from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_cli_core.credential_channel import (
    RoleCredentialChannel,
    read_role_credential_channel,
)


def _channel(path: Path, payload: object, *, mode: int = 0o600) -> Path:
    path.write_text(json.dumps(payload))
    path.chmod(mode)
    return path


def test_reads_exact_owner_private_role_channel(tmp_path: Path) -> None:
    secret = "line one\nline two = exact"
    path = _channel(
        tmp_path / "judge.json",
        {"env": {"OPENAI_API_KEY": secret}, "unset": ["CODEX_HOME"]},
    )

    channel = read_role_credential_channel(path)

    assert channel.env == {"OPENAI_API_KEY": secret}
    assert channel.unset == frozenset({"CODEX_HOME"})


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o666])
def test_rejects_channel_readable_by_other_users(tmp_path: Path, mode: int) -> None:
    path = _channel(tmp_path / "judge.json", {"env": {}, "unset": []}, mode=mode)

    with pytest.raises(ValueError, match="mode 0600"):
        read_role_credential_channel(path)


def test_rejects_symlinked_channel(tmp_path: Path) -> None:
    target = _channel(tmp_path / "target.json", {"env": {}, "unset": []})
    path = tmp_path / "judge.json"
    path.symlink_to(target)

    with pytest.raises(ValueError, match="regular file"):
        read_role_credential_channel(path)


def test_consumes_channel_after_read(tmp_path: Path) -> None:
    path = _channel(tmp_path / "judge.json", {"env": {}, "unset": []})

    read_role_credential_channel(path, consume=True)

    assert not path.exists()


def test_per_agent_values_round_trip_through_the_payload() -> None:
    """The shape `LocalRunner._credential_channels` builds for a gateway job."""
    channel = RoleCredentialChannel(
        env={"OPENAI_API_KEY": "sk-gw"},
        per_agent={
            "codex": {
                "env": {},
                "kwargs": {"config": {"model_context_window": 128000}},
            },
            "goose": {"env": {"GOOSE_CONTEXT_LIMIT": "128000"}, "kwargs": {}},
        },
    )

    payload = json.loads(json.dumps(channel.to_payload()))

    assert RoleCredentialChannel.from_payload(payload) == channel
    assert bool(RoleCredentialChannel(per_agent={"goose": {"env": {"A": "1"}}}))
    # Values stay out of the text a log may carry; agent names are not secret.
    assert "128000" not in repr(channel) and "goose" in repr(channel)


def test_a_payload_from_before_per_agent_values_still_loads() -> None:
    """What `to_payload` wrote before the field: env and unset, kwargs when set."""
    channel = RoleCredentialChannel.from_payload(
        {"env": {"OPENAI_API_KEY": "sk-gw"}, "unset": [], "kwargs": {"a": 1}}
    )

    assert channel.per_agent == {}
    assert "per_agent" not in channel.to_payload()


@pytest.mark.parametrize(
    "per_agent",
    [
        {"": {"env": {"A": "1"}}},
        {"goose": ["A"]},
        {"goose": {"env": {"A": 1}}},
        {"goose": {"env": {"A": ""}}},
        {"goose": {"kwargs": ["a"]}},
        {"goose": {"unset": ["A"]}},
    ],
)
def test_rejects_per_agent_values_of_the_wrong_shape(per_agent) -> None:
    """A per-agent entry that is not env and kwargs by agent name is refused."""
    with pytest.raises(ValueError, match="per-agent"):
        RoleCredentialChannel(per_agent=per_agent)
    with pytest.raises(ValueError, match="per-agent"):
        RoleCredentialChannel.from_payload(
            {"env": {}, "unset": [], "per_agent": per_agent}
        )


def test_blank_names_round_trip_and_are_set_empty_by_the_supervisor() -> None:
    """A required template with no value is an explicit `blank`, never an empty env."""
    from ge_cli_core.harbor.supervisor import _inject_channels

    channel = RoleCredentialChannel(env={"A": "x"}, blank=frozenset({"GA_JUDGE_KEY"}))
    again = RoleCredentialChannel.from_payload(channel.to_payload())
    config: dict = {}

    _inject_channels(config, RoleCredentialChannel(), again)

    assert again.blank == frozenset({"GA_JUDGE_KEY"})
    assert config["verifier"]["env"] == {"A": "x", "GA_JUDGE_KEY": ""}
    with pytest.raises(ValueError, match="non-empty"):
        RoleCredentialChannel(env={"A": ""})
