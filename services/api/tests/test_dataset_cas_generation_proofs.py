"""Concurrency and cleanup at the carried-generation proof boundary."""

from __future__ import annotations

import threading
from typing import BinaryIO, cast

from ge_api.services.dataset_cas_generation_proofs import (
    verify_reader,
)
from ge_core.layer_manifest import digest_bytes
from ge_core.storage_stream import VerifyingReader


async def test_verify_reader_opens_and_reads_on_the_storage_pool() -> None:
    """Cold reads share the sized storage pool with the other provider calls."""
    names: list[str] = []
    payload = b"abcd"

    def open_reader() -> BinaryIO:
        """Record the opening thread around a real verifying reader."""
        names.append(threading.current_thread().name)

        def fetch(start: int, end: int) -> bytes:
            """Record each range's thread."""
            names.append(threading.current_thread().name)
            return payload[start : end + 1]

        reader = VerifyingReader(
            fetch, digest=digest_bytes(payload), size=len(payload), chunk_bytes=2
        )
        return cast("BinaryIO", reader)

    await verify_reader(open_reader)

    assert len(names) == 3
    assert all(name.startswith("storage") for name in names), names
