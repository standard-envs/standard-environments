"""Self-hosted endpoints: the vocabulary, the alias, the row (ticket 144)."""

from __future__ import annotations

import tomllib
from pathlib import Path
from uuid import UUID

import pytest

from ge_core.config import RelaySettings
from ge_core.models import job_env
from ge_core.models.credential import (
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    env_for,
    provider_display_name,
    usable_kinds_for,
)
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    AccessMode,
    CatalogSource,
    JudgeSelector,
    ModelSurface,
)
from ge_core.models.model_shapes import (
    is_self_hosted_alias,
    is_self_hosted_judge_route,
)
from ge_core.models.self_hosted import (
    DEFAULT_LOCAL_PORTS,
    PortRange,
    ServerKind,
    gateway_alias,
    validate_public_base_url,
)
from ge_core.relay.connector_config import (
    CONNECTOR_CA_FILE_NAME,
    RELAY_HOST_PATTERN,
    ConnectorTarget,
    render_frpc_toml,
    run_commands,
    run_notes,
)

ENDPOINT = UUID("1a2b3c4d-1111-2222-3333-444444444444")


# -- alias -------------------------------------------------------------------


def test_alias_is_slash_free_and_prefixed_by_the_endpoint() -> None:
    alias = gateway_alias(ENDPOINT, "qwen/qwen3.8-27b")
    assert alias.startswith("sh-1a2b3c4d-")
    assert "/" not in alias and ":" not in alias
    assert is_self_hosted_alias(alias)
    assert is_self_hosted_judge_route(f"openai/{alias}")


def test_alias_is_deterministic_and_distinct_per_model_id() -> None:
    assert gateway_alias(ENDPOINT, "gpt-oss:20b") == gateway_alias(
        ENDPOINT, "gpt-oss:20b"
    )
    assert gateway_alias(ENDPOINT, "a/b") != gateway_alias(ENDPOINT, "a:b")
    assert gateway_alias(ENDPOINT, "a/b") != gateway_alias(ENDPOINT, "a-b")


def test_alias_without_junk_carries_no_digest_suffix() -> None:
    assert gateway_alias(ENDPOINT, "llama-3.1") == "sh-1a2b3c4d-llama-3.1"


def test_alias_refuses_empty_or_non_ascii_ids() -> None:
    with pytest.raises(ValueError):
        gateway_alias(ENDPOINT, "")
    with pytest.raises(ValueError):
        gateway_alias(ENDPOINT, "modèle")


def test_alias_stays_within_the_reviewed_shape_for_long_ids() -> None:
    alias = gateway_alias(ENDPOINT, "publisher/" + "x" * 200 + "@q4_k_m")
    assert is_self_hosted_alias(alias)


def test_shape_refuses_prefixed_or_malformed_values() -> None:
    assert not is_self_hosted_alias("openrouter/sh-1a2b3c4d-x")
    assert not is_self_hosted_alias("sh-1a2b3c-x")
    assert not is_self_hosted_alias("sh-1a2b3c4d-x\n")
    assert not is_self_hosted_judge_route("sh-1a2b3c4d-x")
    assert not is_self_hosted_judge_route("openai/sh-1a2b3c4d-x\n")


@pytest.mark.parametrize("model_id", ["task-router-7b", "risk-model", "whisk", "ask"])
def test_alias_admits_model_ids_that_merely_contain_sk(model_id: str) -> None:
    # Review B1: the predicate answers shape, so a derived alias round-trips.
    alias = gateway_alias(ENDPOINT, model_id)
    assert is_self_hosted_alias(alias)
    assert alias == f"sh-1a2b3c4d-{model_id}"


def test_the_sk_ban_lives_on_the_admitted_judge_selector() -> None:
    # Matches the `value NOT LIKE '%sk-%'` the job_env selector CHECK carries.
    assert not is_self_hosted_judge_route("openai/sh-deadbeef-sk-leak")
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "openai/sh-deadbeef-sk-leak"
    )
    assert is_self_hosted_judge_route("openai/sh-deadbeef-qwen2.5-coder")


# -- port range --------------------------------------------------------------


def test_port_range_parses_and_bounds() -> None:
    ports = PortRange.parse("20000-20009")
    assert len(ports) == 10 and 20005 in ports and 19999 not in ports
    with pytest.raises(ValueError):
        PortRange.parse("80-90")
    with pytest.raises(ValueError):
        PortRange.parse("30000-20000")
    with pytest.raises(ValueError):
        PortRange.parse("20000")


def test_default_local_ports_match_first_party_docs() -> None:
    assert DEFAULT_LOCAL_PORTS[ServerKind.LMSTUDIO] == 1234
    assert DEFAULT_LOCAL_PORTS[ServerKind.OLLAMA] == 11434


# -- the provider row --------------------------------------------------------


def test_self_hosted_is_one_row_served_by_both_surfaces() -> None:
    row = MODEL_PROVIDERS["self-hosted"]
    assert row.access_mode is AccessMode.USER_ENDPOINT
    assert row.credential_provider is CredentialProvider.SELF_HOSTED
    assert row.credential_kinds == ()
    assert row.catalog_source is CatalogSource.LIVE_ENUMERATED
    assert row.judge_selector is JudgeSelector.PROVIDER_ROUTE
    assert row.serves(ModelSurface.RUN) and row.serves(ModelSurface.JUDGE)
    alias = gateway_alias(ENDPOINT, "qwen/qwen3.8-27b")
    assert row.harbor_model_name(alias) == f"openai/{alias}"
    assert row.admits_model(f"openai/{alias}")
    assert not row.admits_model(alias)


def test_self_hosted_judge_route_is_an_approved_selector_shape() -> None:
    alias = gateway_alias(ENDPOINT, "qwen/qwen3.8-27b")
    assert job_env.is_approved_job_env_selector("REWARDKIT_JUDGE", f"openai/{alias}")
    assert not job_env.is_approved_job_env_selector("REWARDKIT_JUDGE", alias)
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_MODEL", f"openai/{alias}"
    )


def test_self_hosted_is_never_a_vault_credential() -> None:
    assert provider_display_name(CredentialProvider.SELF_HOSTED) == "Self-hosted server"
    assert usable_kinds_for(CredentialProvider.SELF_HOSTED) == frozenset()
    for kind in CredentialKind:
        with pytest.raises(CredentialNotMaterialisable) as refused:
            env_for(CredentialProvider.SELF_HOSTED, kind, "never-a-secret")
        assert refused.value.measured_absent


# -- relay settings ----------------------------------------------------------


def test_relay_settings_default_to_disabled_and_validate_shape() -> None:
    assert not RelaySettings().enabled
    assert RelaySettings(public_host="Relay.Example.com").public_host == (
        "relay.example.com"
    )
    with pytest.raises(ValueError):
        RelaySettings(public_host="https://relay.example.com")
    with pytest.raises(ValueError):
        RelaySettings(port_range="1-2")
    with pytest.raises(ValueError):
        RelaySettings(public_port=0)


# -- connector config --------------------------------------------------------


def _target(**overrides: object) -> ConnectorTarget:
    base: dict[str, object] = dict(
        server_addr="relay.example.com",
        server_port=7000,
        token="tok-abc123",
        user="1a2b3c4d",
        local_port=1234,
        remote_port=20001,
    )
    base.update(overrides)
    return ConnectorTarget(**base)  # type: ignore[arg-type]


def test_frpc_toml_carries_exactly_the_assigned_route() -> None:
    rendered = render_frpc_toml(_target())
    assert rendered == (
        'serverAddr = "relay.example.com"\n'
        "serverPort = 7000\n"
        'user = "1a2b3c4d"\n'
        "loginFailExit = true\n"
        "\n"
        "transport.tls.enable = true\n"
        'transport.tls.trustedCaFile = "ge-relay-ca.pem"\n'
        'transport.tls.serverName = "relay.example.com"\n'
        "\n"
        "[metadatas]\n"
        'token = "tok-abc123"\n'
        "\n"
        "[[proxies]]\n"
        'name = "models"\n'
        'type = "tcp"\n'
        'localIP = "127.0.0.1"\n'
        "localPort = 1234\n"
        "remotePort = 20001\n"
    )


def test_frpc_tls_pins_the_relay_ca_and_name_never_bare_enable() -> None:
    # Review B2: `enable` alone makes frpc accept any certificate.
    rendered = render_frpc_toml(_target(server_addr="relay.two.example.net"))
    assert f'transport.tls.trustedCaFile = "{CONNECTOR_CA_FILE_NAME}"' in rendered
    assert 'transport.tls.serverName = "relay.two.example.net"' in rendered
    assert CONNECTOR_CA_FILE_NAME == "ge-relay-ca.pem"
    parsed = tomllib.loads(rendered)
    assert parsed["transport"]["tls"] == {
        "enable": True,
        "trustedCaFile": "ge-relay-ca.pem",
        "serverName": "relay.two.example.net",
    }


def test_connector_target_refuses_unsafe_values() -> None:
    with pytest.raises(ValueError):
        _target(server_addr="https://relay.example.com")
    with pytest.raises(ValueError):
        _target(token='a"b')
    with pytest.raises(ValueError):
        _target(user="Not Valid")
    with pytest.raises(ValueError):
        _target(remote_port=0)
    assert "token=set" in repr(_target()) and "tok-abc123" not in repr(_target())


def test_local_ip_is_parsed_as_an_address_not_a_digit_soup() -> None:
    assert _target(local_ip="::1").local_ip == "::1"
    assert _target(local_ip="localhost").local_ip == "localhost"
    for bad in ("....", "127.0.0.256", "1.2.3", "", "127.0.0.1;x"):
        with pytest.raises(ValueError):
            _target(local_ip=bad)


def test_relay_host_rule_is_one_constant_shared_with_the_settings() -> None:
    from ge_core import config

    assert config._HOSTNAME.pattern == RELAY_HOST_PATTERN
    too_long = ("a" * 63 + ".") * 4 + "com"
    assert not config._HOSTNAME.fullmatch(too_long)
    with pytest.raises(ValueError):
        _target(server_addr=too_long)


def test_run_commands_name_the_config_per_os() -> None:
    commands = run_commands("frpc.toml")
    assert set(commands) == {"linux", "macos", "windows"}
    assert commands["windows"].startswith(".\\frpc.exe")


def test_run_notes_state_the_ca_placement_for_every_run_command() -> None:
    notes = run_notes("frpc.toml")
    assert set(notes) == set(run_commands("frpc.toml"))
    for note in notes.values():
        assert CONNECTOR_CA_FILE_NAME in note and "frpc.toml" in note
    with pytest.raises(ValueError):
        run_notes("../frpc.toml")


def test_relay_settings_carry_the_pinned_ca_bundle_path() -> None:
    assert RelaySettings().tls_ca_file is None
    assert RelaySettings(tls_ca_file="/etc/ge/ca.pem").tls_ca_file == Path(
        "/etc/ge/ca.pem"
    )


def test_alias_separates_ids_that_differ_only_by_case() -> None:
    endpoint = UUID("1a2b3c4d-1111-2222-3333-444444444444")
    assert gateway_alias(endpoint, "Qwen/x") != gateway_alias(endpoint, "qwen/x")
    assert gateway_alias(endpoint, "Model-A") != gateway_alias(endpoint, "model-a")


@pytest.mark.parametrize(
    "url",
    [
        "https://models.example.net/%252e%252e/admin",
        "https://models.example.net/v1%2F..%2Fx",
        "https://models.example.net/a%2eb",
    ],
)
def test_public_url_policy_refuses_percent_encoded_paths(url: str) -> None:
    with pytest.raises(ValueError):
        validate_public_base_url(url)


def test_public_url_policy_accepts_bracketed_ipv6_literals() -> None:
    assert (
        validate_public_base_url("https://[2606:4700::1111]:8443/")
        == "https://[2606:4700::1111]:8443"
    )


def test_alias_digest_separates_ids_that_slug_alike() -> None:
    endpoint = UUID("0123456789abcdef0123456789abcdef")
    one = gateway_alias(endpoint, "a@ _b")
    two = gateway_alias(endpoint, "a_@/@b")
    assert one != two
    assert one.startswith("sh-01234567-a-b-") and two.startswith("sh-01234567-a-b-")
    assert len(one.rsplit("-", 1)[1]) == 8
    longest = gateway_alias(endpoint, "x" * 200)
    assert len(longest) <= len("sh-01234567-") + 61
