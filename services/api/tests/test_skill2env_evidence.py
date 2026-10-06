"""Validation receipts use only bounded, digest-verified storage-port reads."""

import hashlib

import pytest

from ge_api.services.skill2env import Skill2EnvRefused, _read_evidence
from ge_core.storage_stream import CorruptObject


class PrefixStorage:
    """Expose the storage port's bounded reads without a whole-object extension."""

    def __init__(self, payload: bytes, size: int | None = None):
        """Keep one small receipt and a count of requested prefix reads."""
        self.payload = payload
        self.size = len(payload) if size is None else size
        self.reads = []

    async def stat(self, digest):
        """Return the stored object's declared size."""
        return self.size

    async def get_prefix(self, digest, max_bytes):
        """Record the bound and return no more than the requested prefix."""
        self.reads.append(max_bytes)
        return self.payload[:max_bytes]


async def test_receipt_uses_bounded_storage_port_reads():
    """Receipt import works without an adapter-specific whole-object method."""
    payload = b'{"schema_valid": true}'
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    storage = PrefixStorage(payload)
    assert await _read_evidence(storage, digest) == {"schema_valid": True}
    assert storage.reads == [len(payload) + 1]


async def test_receipt_verifies_content_address():
    """Same-size substituted bytes cannot become a trusted quality receipt."""
    storage = PrefixStorage(b'{"schema_valid": true}')
    with pytest.raises(CorruptObject):
        await _read_evidence(storage, "sha256:" + "a" * 64)


async def test_oversized_receipt_is_refused_before_transfer():
    """The one-MiB receipt ceiling rejects the object before fetching bytes."""
    storage = PrefixStorage(b"{}", 1024 * 1024 + 1)
    with pytest.raises(Skill2EnvRefused, match="one MiB"):
        await _read_evidence(storage, "sha256:" + "a" * 64)
    assert storage.reads == []
