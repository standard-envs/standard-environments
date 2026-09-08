"""Conditional S3 writes: the create marker must survive a concurrent-write conflict."""

from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from ge_core.aws_batch.objects import S3NamedObjectStore


def _error(code: str) -> ClientError:
    """The shape botocore raises for a failed conditional PutObject."""
    return ClientError({"Error": {"Code": code, "Message": code}}, "PutObject")


async def test_create_retries_a_conditional_request_conflict_then_loses():
    client = MagicMock()
    client.put_object.side_effect = [
        _error("ConditionalRequestConflict"),
        _error("PreconditionFailed"),
    ]
    store = S3NamedObjectStore("bucket", client=client, prefix="control")
    assert await store.create("allocations/a.json", b"{}") is False
    assert client.put_object.call_count == 2


async def test_create_retries_a_conditional_request_conflict_then_wins():
    client = MagicMock()
    client.put_object.side_effect = [_error("ConditionalRequestConflict"), {}]
    store = S3NamedObjectStore("bucket", client=client, prefix="control")
    assert await store.create("allocations/a.json", b"{}") is True


async def test_create_gives_up_after_persistent_conflicts():
    client = MagicMock()
    client.put_object.side_effect = _error("ConditionalRequestConflict")
    store = S3NamedObjectStore("bucket", client=client, prefix="control")
    with pytest.raises(ClientError):
        await store.create("allocations/a.json", b"{}")
