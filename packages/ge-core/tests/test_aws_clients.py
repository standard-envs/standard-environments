"""AwsClients builds its boto3 session lazily so the API can construct the runner."""

import pytest
from botocore.exceptions import ProfileNotFound

from ge_core.aws_batch.client import AwsClients
from ge_core.aws_batch.models import AwsBatchSettings


def test_constructing_clients_needs_no_credentials_until_a_call_is_made():
    """Codex (PR 248): the API lifespan built the runner and died on ProfileNotFound."""
    clients = AwsClients(AwsBatchSettings(profile="ge-awsbatch-worker-not-configured"))
    with pytest.raises(ProfileNotFound):
        clients.get("ec2", "us-east-2")


def test_s3_client_uses_configured_worker_profile(monkeypatch):
    from unittest.mock import Mock

    from ge_core.aws_batch.client import SDK_CONFIG

    session = Mock()
    factory = Mock(return_value=session)
    monkeypatch.setattr("boto3.Session", factory)
    clients = AwsClients(AwsBatchSettings(profile="configured-worker"))
    assert clients.get("s3", "us-east-1") is session.client.return_value
    factory.assert_called_once_with(profile_name="configured-worker")
    session.client.assert_called_once_with(
        "s3", region_name="us-east-1", config=SDK_CONFIG
    )
