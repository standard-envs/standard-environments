"""Per-lane gateway runtime addresses (ticket 166 root cause)."""

from __future__ import annotations

import pytest

from ge_core.config import MeterSettings

DOCKER_HOST = "http://host.docker.internal:4000"
PUBLIC = "https://gateway.example.com"


def test_lane_override_wins_and_other_lanes_keep_the_shared_address() -> None:
    meter = MeterSettings(
        litellm_runtime_base_url=DOCKER_HOST,
        litellm_runtime_base_urls={"gcpbatch": PUBLIC},
    )
    assert meter.runtime_base_url_for("gcpbatch") == PUBLIC
    assert meter.runtime_base_url_for("docker") == DOCKER_HOST


def test_without_any_runtime_address_the_lane_lookup_is_none() -> None:
    assert MeterSettings().runtime_base_url_for("gcpbatch") is None


@pytest.mark.parametrize("url", ["gateway.example.com", "https://x/v1", "ftp://x"])
def test_lane_addresses_must_be_bare_http_origins(url: str) -> None:
    with pytest.raises(ValueError):
        MeterSettings(litellm_runtime_base_urls={"gcpbatch": url})


@pytest.mark.parametrize(
    ("url", "host"),
    [
        (DOCKER_HOST, "host.docker.internal"),
        ("http://localhost:4000", "localhost"),
        ("http://gateway.localhost:4000", "gateway.localhost"),
        ("http://127.0.0.1:4000", "127.0.0.1"),
        ("http://[::1]:4000", "::1"),
        ("http://0.0.0.0:4000", "0.0.0.0"),
    ],
)
def test_docker_only_and_loopback_hosts_are_unreachable_from_a_vm(
    url: str, host: str
) -> None:
    meter = MeterSettings(litellm_runtime_base_url=url)
    assert meter.cloud_unreachable_host("gcpbatch") == host


@pytest.mark.parametrize("url", [PUBLIC, "http://10.0.0.5:4000", "http://34.1.2.3"])
def test_public_and_vpc_addresses_are_not_refused(url: str) -> None:
    meter = MeterSettings(litellm_runtime_base_url=url)
    assert meter.cloud_unreachable_host("gcpbatch") is None


def test_a_lane_override_makes_gcpbatch_reachable_while_docker_stays_local() -> None:
    meter = MeterSettings(
        litellm_base_url="http://127.0.0.1:4000",
        litellm_runtime_base_url=DOCKER_HOST,
        litellm_runtime_base_urls={"gcpbatch": PUBLIC},
    )
    assert meter.cloud_unreachable_host("gcpbatch") is None
    assert meter.cloud_unreachable_host("docker") == "host.docker.internal"


def test_control_plane_address_is_the_fallback_when_no_runtime_address_is_set() -> None:
    meter = MeterSettings(litellm_base_url="http://127.0.0.1:4000")
    assert meter.cloud_unreachable_host("gcpbatch") == "127.0.0.1"
    assert MeterSettings().cloud_unreachable_host("gcpbatch") is None
