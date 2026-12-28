"""`GcpBatchSettings` lifecycle knobs and the `GE_GCPBATCH__PLACEMENTS` shape (164)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from ge_core.config import (
    GcpBatchSettings,
    IdentitySettings,
    MeterSettings,
    RetiredLiteLlmGatewaySettings,
    Settings,
    StorageSettings,
    TemporalSettings,
)
from ge_core.gateway_urls import GatewayUrlUserinfoError


def test_gateway_settings_load_without_importing_the_gateway_port() -> None:
    """Configuration can validate an address without depending on the port facade."""
    program = """\
import builtins
real_import = builtins.__import__
def without_gateway_port(name, globals=None, locals=None, fromlist=(), level=0):
    '''Reject imports from config into the ports package.'''
    if (name.startswith('ge_core.ports') and globals
            and globals.get('__name__') == 'ge_core.config'):
        raise ImportError('configuration imported a gateway port')
    return real_import(name, globals, locals, fromlist, level)
builtins.__import__ = without_gateway_port
from ge_core.config import MeterSettings
MeterSettings(litellm_public_base_url='https://gateway.example')
"""
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_runner_signing_queue_is_separate_from_catalog_queue():
    """Trusted build activities cannot share a queue with catalog script activities."""
    assert TemporalSettings().runner_image_task_queue == "ge-runner-images"
    with pytest.raises(ValueError, match="runner_image_task_queue"):
        TemporalSettings(dataset_task_queue="same", runner_image_task_queue="same")


def _settings_from_env(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_lifecycle_settings_default_values():
    s = GcpBatchSettings()
    assert s.placement_total_seconds == 1800
    assert s.capacity_retry_delay_seconds == 900
    assert s.cancel_stuck_seconds == 3600
    assert s.placement_timeout_seconds == 600


def test_lifecycle_settings_read_from_environment(monkeypatch: pytest.MonkeyPatch):
    s = _settings_from_env(
        monkeypatch,
        GE_GCPBATCH__PLACEMENT_TOTAL_SECONDS="900",
        GE_GCPBATCH__CAPACITY_RETRY_DELAY_SECONDS="120",
        GE_GCPBATCH__CANCEL_STUCK_SECONDS="600",
    ).gcpbatch
    assert (
        s.placement_total_seconds,
        s.capacity_retry_delay_seconds,
        s.cancel_stuck_seconds,
    ) == (900, 120, 600)


def test_placements_load_from_json_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
):
    s = _settings_from_env(
        monkeypatch,
        GE_GCPBATCH__PLACEMENTS=(
            '[{"region":"us-west2","zones":["us-west2-a","us-west2-b"],'
            '"subnetwork":"ge-batch-subnet","machine_types":["e2-standard-4"]}]'
        ),
    ).gcpbatch
    assert [c.region for c in s.placements] == ["us-west2"]
    assert s.placements[0].zones == ["us-west2-a", "us-west2-b"]
    assert s.placements[0].machine_types == ["e2-standard-4"]


def test_placements_env_refuses_zone_outside_region(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(ValueError) as err:
        _settings_from_env(
            monkeypatch,
            GE_GCPBATCH__PLACEMENTS=(
                '[{"region":"us-west2","zones":["us-east1-b"],"machine_types":["e2-standard-4"]}]'
            ),
        )
    assert "us-east1-b" in str(err.value) and "us-west2" in str(err.value)


def test_region_set_and_placements_unset_derives_one_home_region_candidate():
    s = GcpBatchSettings(region="us-west2")
    assert [c.region for c in s.placements] == ["us-west2"]


def test_explicit_nine_region_placements_are_accepted_unchanged():
    from ge_core.gcp_batch.placement import DEFAULT_US_PLACEMENTS, DEFAULT_US_REGIONS

    s = GcpBatchSettings(placements=list(DEFAULT_US_PLACEMENTS))
    assert [c.region for c in s.placements] == list(DEFAULT_US_REGIONS)


@pytest.mark.parametrize(
    "field",
    [
        "placement_timeout_seconds",
        "placement_total_seconds",
        "capacity_retry_delay_seconds",
        "cancel_stuck_seconds",
    ],
)
@pytest.mark.parametrize("bad_value", [0, -1])
def test_lifecycle_seconds_reject_non_positive(field: str, bad_value: int):
    with pytest.raises(ValueError):
        GcpBatchSettings(region="us-west2", **{field: bad_value})


@pytest.mark.parametrize(
    "field",
    [
        "placement_timeout_seconds",
        "placement_total_seconds",
        "capacity_retry_delay_seconds",
        "cancel_stuck_seconds",
    ],
)
def test_lifecycle_seconds_accept_positive(field: str):
    s = GcpBatchSettings(region="us-west2", **{field: 1})
    assert getattr(s, field) == 1


def test_provisioning_model_is_normalised_and_checked():
    """Devin r10: `spot` and `SPOT` are one setting; anything else is refused."""
    assert GcpBatchSettings(provisioning_model="spot").provisioning_model == "SPOT"
    assert (
        GcpBatchSettings(provisioning_model=" standard ").provisioning_model
        == "STANDARD"
    )
    with pytest.raises(ValueError, match="STANDARD or SPOT"):
        GcpBatchSettings(provisioning_model="preemptible")


def test_remote_candidates_must_name_a_subnetwork_when_the_home_one_is_set():
    """Devin r10: the home subnet exists in the home region only."""
    from ge_core.gcp_batch.placement import PlacementCandidate

    home = PlacementCandidate(region="us-east1", machine_types=["e2-standard-4"])
    remote = PlacementCandidate(region="us-east4", machine_types=["e2-standard-4"])
    with pytest.raises(ValueError, match="us-east4"):
        GcpBatchSettings(
            region="us-east1", subnetwork="ge-batch-subnet", placements=[home, remote]
        )
    # An empty string is no subnetwork either: `_job_request` would drop the pin.
    blank = remote.model_copy(update={"subnetwork": ""})
    with pytest.raises(ValueError, match="us-east4"):
        GcpBatchSettings(
            region="us-east1", subnetwork="ge-batch-subnet", placements=[home, blank]
        )
    named = remote.model_copy(update={"subnetwork": "ge-batch-subnet-us-east4"})
    assert (
        GcpBatchSettings(
            region="us-east1", subnetwork="ge-batch-subnet", placements=[home, named]
        )
        .placements[1]
        .subnetwork
        == "ge-batch-subnet-us-east4"
    )
    # No custom subnetwork: the network's own per-region subnets serve every candidate.
    assert (
        len(GcpBatchSettings(region="us-east1", placements=[home, remote]).placements)
        == 2
    )


def test_placement_candidates_name_each_region_once():
    """Macroscope r3: a stored decision realigns by region, so it must be unique."""
    from ge_core.gcp_batch.placement import PlacementCandidate

    east = PlacementCandidate(region="us-east1", machine_types=["e2-standard-4"])
    again = PlacementCandidate(region="us-east1", machine_types=["n2-standard-4"])
    with pytest.raises(ValueError, match=r"each region once: \['us-east1'\]"):
        GcpBatchSettings(region="us-east1", placements=[east, again])


def test_the_runner_image_names_a_tag_or_a_digest_never_a_bare_repository() -> None:
    from ge_core.config import GcpBatchSettings

    base = dict(
        project="p",
        region="us-east1",
        bucket="b",
        runner_service_account="x@y",
        network="n",
        subnetwork="s",
        worker_service_account="ge-batch-worker@p.iam.gserviceaccount.com",
    )
    repo = "us-east1-docker.pkg.dev/p/ge/batch-runner"
    assert GcpBatchSettings(**base, runner_image=f"{repo}:main").runner_image
    assert GcpBatchSettings(**base, runner_image=f"{repo}@sha256:{'0' * 64}")
    with pytest.raises(ValueError, match="<repository>:<tag>"):
        GcpBatchSettings(**base, runner_image=repo)


def test_the_egress_sidecar_image_follows_the_same_tag_or_digest_rule() -> None:
    from ge_core.config import GcpBatchSettings

    base = dict(
        project="p",
        region="us-east1",
        bucket="b",
        runner_service_account="x@y",
        network="n",
        subnetwork="s",
        worker_service_account="ge-batch-worker@p.iam.gserviceaccount.com",
    )
    repo = "us-east1-docker.pkg.dev/p/ge/harbor-egress-sidecar"
    assert GcpBatchSettings(**base).egress_sidecar_image is None
    assert GcpBatchSettings(**base, egress_sidecar_image=f"{repo}:main")
    with pytest.raises(ValueError, match="<repository>:<tag>"):
        GcpBatchSettings(**base, egress_sidecar_image=repo)


def test_an_ipv4_mapped_loopback_is_unreachable_from_a_gcpbatch_vm() -> None:
    url = "http://[::ffff:127.0.0.1]:4000"
    meter = MeterSettings(litellm_runtime_base_url=url)
    assert meter.cloud_unreachable_host("gcpbatch") == "::ffff:127.0.0.1"


@pytest.mark.parametrize(
    "url",
    ("retired.example", "https://retired.example/v1", "ftp://retired.example"),
)
def test_retired_gateway_runtime_must_be_a_bare_http_origin(url: str) -> None:
    with pytest.raises(ValueError, match="retired runtime base URL"):
        RetiredLiteLlmGatewaySettings(
            base_url="https://retired-admin.example",
            master_key="sk-retired",
            runtime_base_url=url,
        )


@pytest.mark.parametrize(
    "field",
    (
        "litellm_base_url",
        "litellm_runtime_base_url",
        "litellm_public_base_url",
        "lane",
        "retired_management",
        "retired_runtime",
    ),
)
@pytest.mark.parametrize(
    "userinfo",
    ("user:private-token", "user", "", ":private-token", "user%40host:private-token"),
)
def test_gateway_settings_reject_userinfo_without_echoing_it(
    field: str, userinfo: str
) -> None:
    """No configured gateway address exposes embedded credentials in an error."""
    url = f"https://{userinfo}@gateway.example"
    value: dict[str, object]
    if field == "lane":
        value = {"litellm_runtime_base_urls": {"docker": url}}
    elif field.startswith("retired_"):
        retired = {"base_url": "https://retired.example", "master_key": "sk-retired"}
        retired["base_url" if field == "retired_management" else "runtime_base_url"] = (
            url
        )
        value = {"litellm_retired_gateways": [retired]}
    else:
        value = {field: url}
    with pytest.raises(GatewayUrlUserinfoError) as caught:
        MeterSettings.model_validate(value)
    assert url not in str(caught.value)
    assert "private-token" not in str(caught.value)
    setting = {
        "lane": "litellm_runtime_base_urls",
        "retired_management": "retired base_url",
        "retired_runtime": "retired runtime_base_url",
    }.get(field, field)
    assert setting in str(caught.value)


def test_top_level_settings_do_not_echo_gateway_userinfo() -> None:
    """The outer settings error cannot expose a nested gateway URL."""
    url = "https://user:private-token@gateway.example"
    with pytest.raises(GatewayUrlUserinfoError) as caught:
        Settings(_env_file=None, meter={"litellm_public_base_url": url})  # type: ignore[call-arg,arg-type]
    assert url not in str(caught.value)
    assert "private-token" not in str(caught.value)


@pytest.mark.parametrize(
    "url", ("https://user:private-token@[broken", "//user:private-token@[broken")
)
def test_malformed_gateway_setting_with_userinfo_is_redacted(url: str) -> None:
    """A malformed host must not leak userinfo through Pydantic errors."""
    with pytest.raises(GatewayUrlUserinfoError) as caught:
        MeterSettings(litellm_public_base_url=url)
    assert "private-token" not in str(caught.value)


def test_gateway_public_url_allows_at_sign_in_path() -> None:
    """A public URL may retain an at-sign outside its authority."""
    url = "https://gateway.example/team@example"
    assert MeterSettings(litellm_public_base_url=url).litellm_public_base_url == url


def test_empty_api_key_prefix_is_rejected_at_startup() -> None:
    """402: an empty prefix would make every bearer token look like a key."""
    with pytest.raises(ValueError, match="api_key_prefix"):
        IdentitySettings(api_key_prefix="")


def test_default_api_key_prefix_is_accepted() -> None:
    assert IdentitySettings().api_key_prefix == "ge-sk-"


@pytest.mark.parametrize(
    "bad_value",
    ["ge sk-", "ey", "ge_sk", "ab-", "e", "eyJ", "ge$sk-"],
)
def test_malformed_api_key_prefixes_are_rejected(bad_value: str) -> None:
    """Whitespace, JWT-like ('ey'/'eyJ'), no-trailing-dash, too-short, and
    off-charset prefixes must all fail closed (post-402 hardening)."""
    with pytest.raises(ValueError, match="api_key_prefix"):
        IdentitySettings(api_key_prefix=bad_value)


def test_a_prefix_starting_with_the_jwt_marker_is_rejected() -> None:
    """Codex (PR 276): the check was `"eyJ".startswith(value)`, which can
    never fire once length>=4 is enforced; it must reject the other direction."""
    with pytest.raises(ValueError, match="api_key_prefix"):
        IdentitySettings(api_key_prefix="eyJ-")
    assert IdentitySettings(api_key_prefix="ge-sk-").api_key_prefix == "ge-sk-"


def test_live_workflow_batches_have_a_bucket_of_their_own() -> None:
    """It follows the project and never the CAS bucket; local files have none."""
    cloud = {"bucket": "cas", "project": "p", "signing_service_account": "signer"}

    assert (
        StorageSettings(backend="gcs", **cloud).workflow_traces_bucket
        == "p-workflow-traces"
    )
    assert StorageSettings(backend="local", **cloud).workflow_traces_bucket is None


@pytest.mark.parametrize(
    "url",
    (
        "https://[64:ff9b::10.0.0.1]/api/v1",
        "https://[::10.0.0.1]/api/v1",
        "https://[fec0::1]/api/v1",
        "https://224.0.0.1/api/v1",
    ),
)
def test_openrouter_base_url_rejects_non_public_ipv6_and_multicast_literals(
    url: str,
) -> None:
    """OpenRouter literal URL validation delegates to the shared public-IP rule."""
    with pytest.raises(ValueError, match="globally routable"):
        Settings(_env_file=None, openrouter_base_url=url)  # type: ignore[call-arg]


def test_openrouter_base_url_accepts_global_unicast_ipv6_literal() -> None:
    """A public global unicast IPv6 literal with an API path stays accepted."""
    url = "https://[2606:4700::1111]/api/v1"
    assert Settings(_env_file=None, openrouter_base_url=url).openrouter_base_url == url  # type: ignore[call-arg]
