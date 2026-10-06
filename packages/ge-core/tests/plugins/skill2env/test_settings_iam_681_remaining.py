"""Production IAM concurrency and hosted build-policy readiness regressions."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from google.api_core.exceptions import Aborted, AlreadyExists
from google.cloud import secretmanager
from google.iam.v1 import policy_pb2
from test_runtime import harness as harness

from ge_core.config import Skill2EnvSettings
from ge_core.gcp_batch.client import GoogleSecretClient
from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.source_network import build_network_policy

_ACCESSOR = "roles/secretmanager.secretAccessor"
_ADDER = "roles/secretmanager.secretVersionAdder"
_CREATOR = "serviceAccount:creator@example.com"
_WORKER = "serviceAccount:worker@example.com"
_RESOURCE = "projects/proj/secrets/conversion"


class EtagSecretManager:
    """Model Secret Manager's policy copies and optimistic concurrency token."""

    def __init__(self, bindings: dict[str, list[str]]) -> None:
        """Use real SDK payloads and protobuf policy messages without cloud calls."""
        self.policy = policy_pb2.Policy(etag=b"initial", version=1)
        for role, members in bindings.items():
            self.policy.bindings.add(role=role, members=members)
        self.writes: list[policy_pb2.Policy] = []
        self.create_secret = Mock(side_effect=AlreadyExists("existing secret"))
        self.access_secret_version = Mock(
            return_value=secretmanager.AccessSecretVersionResponse(
                name=_RESOURCE + "/versions/1",
                payload=secretmanager.SecretPayload(data=b"payload"),
            )
        )
        self.add_secret_version = Mock()

    def get_iam_policy(self, *, request: dict) -> policy_pb2.Policy:
        """Return a detached policy carrying the current server etag."""
        assert request["resource"] == _RESOURCE
        return policy_pb2.Policy.FromString(self.policy.SerializeToString())

    def set_iam_policy(self, *, request: dict) -> policy_pb2.Policy:
        """Reject a stale etag and rotate the server token after a successful write."""
        assert request["resource"] == _RESOURCE
        incoming = request["policy"]
        if incoming.etag != self.policy.etag:
            raise Aborted("policy etag is stale")
        self.writes.append(policy_pb2.Policy.FromString(incoming.SerializeToString()))
        self.policy.CopyFrom(incoming)
        self.policy.etag = f"updated-{len(self.writes)}".encode()
        return policy_pb2.Policy.FromString(self.policy.SerializeToString())


@pytest.mark.parametrize(
    "bindings,allow,expected_writes",
    [
        ({}, True, 1),
        ({_ACCESSOR: [_CREATOR]}, True, 1),
        ({_ACCESSOR: [_CREATOR, _WORKER]}, True, 1),
        ({_ADDER: [_CREATOR]}, True, 1),
        ({_ACCESSOR: [_CREATOR, _WORKER], _ADDER: [_CREATOR]}, True, 0),
        ({}, False, 1),
        ({_ACCESSOR: [_CREATOR, _WORKER]}, False, 0),
    ],
)
async def test_secret_role_updates_share_one_current_etag(
    monkeypatch, bindings, allow, expected_writes
):
    """Both required roles commit atomically; complete policies remain untouched."""
    unrelated = "roles/secretmanager.viewer"
    raw = EtagSecretManager(bindings | {unrelated: ["user:operator@example.com"]})
    monkeypatch.setattr(
        secretmanager, "SecretManagerServiceClient", Mock(return_value=raw)
    )
    client = GoogleSecretClient(
        project="proj", credentials=None, worker_email="worker@example.com"
    )
    options = {"allow_version_add": True} if allow else {}
    version = await client.ensure_secret(
        "conversion", b"payload", accessor="creator@example.com", labels={}, **options
    )
    assert version == _RESOURCE + "/versions/1"
    assert len(raw.writes) == expected_writes
    current = {binding.role: set(binding.members) for binding in raw.policy.bindings}
    assert current[_ACCESSOR] == {_CREATOR, _WORKER}
    assert current[unrelated] == {"user:operator@example.com"}
    if allow:
        assert current[_ADDER] == {_CREATOR}
    else:
        assert _ADDER not in current
    raw.add_secret_version.assert_not_called()
    if raw.writes:
        assert raw.writes[0].etag == b"initial"


@pytest.mark.parametrize(
    "hosts",
    [
        ["*.example.com"],
        ["PYPI.ORG"],
        ["pypi.org", "pypi.org"],
        [f"host-{index}.example.com" for index in range(129)],
        ["https://pypi.org"],
        ["127.0.0.1"],
    ],
)
async def test_invalid_build_hosts_refuse_before_conversion_launch(harness, hosts):
    """Runtime-invalid operator hosts cannot allocate a VM or write its login."""
    runner, batch, secrets, named, _, spec = harness
    runner.settings.skill2env.build_allowed_hosts = hosts
    with pytest.raises(ImageSourceError):
        build_network_policy({"mode": "allowlist", "allowed_hosts": hosts})
    with pytest.raises(ValueError, match="build_allowed_hosts"):
        await runner.submit(spec)
    assert not batch.requests and not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []


@pytest.mark.parametrize(
    "hosts",
    [[], ["pypi.org"], [f"host-{index}.example.com" for index in range(128)]],
)
async def test_valid_build_hosts_reach_frozen_runtime_policy(harness, hosts):
    """Disabled egress and exact host allowlists retain their runtime semantics."""
    runner, batch, _, _, _, spec = harness
    runner.settings.skill2env.build_allowed_hosts = hosts
    assert runner.settings.skill2env.missing() == []
    await runner.submit(spec)
    policy = json.loads(batch.requests[0].plain_env["GE_SKILL2ENV_POLICY"])
    assert policy["build_allowed_hosts"] == hosts
    parsed = build_network_policy(
        {"mode": "allowlist" if hosts else "none", "allowed_hosts": hosts}
    )
    assert parsed.allowed_hosts == tuple(hosts)


def test_docker_readiness_accepts_exact_build_hosts():
    """The Docker backend accepts the exact-host grammar it consumes locally."""
    settings = Skill2EnvSettings(
        enabled=True,
        backend="docker",
        codex_image="sha256:" + "a" * 64,
        isolation_policy_version="1",
        build_allowed_hosts=["example.com"],
    )
    assert (
        settings.missing(
            egress_sidecar_image="registry.example/egress@sha256:" + "e" * 64
        )
        == []
    )
