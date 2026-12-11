"""The caps a tar's extended headers are read under."""

from __future__ import annotations

import io
import tarfile

import pytest

from ge_cli_core.bounded_tar import (
    MAX_TAR_HEADER_CHAIN,
    BoundedTarInfo,
    TarHeadersTooLarge,
)


def _chained(headers: int) -> bytes:
    """A tar whose one member carries *headers* small GNU long-name headers."""
    long_name = tarfile.TarInfo("d/" + "n" * 150).tobuf(tarfile.GNU_FORMAT)
    # tobuf writes the long-name header and its data, then the member's own block.
    member = long_name[-tarfile.BLOCKSIZE :]
    return long_name[: -tarfile.BLOCKSIZE] * headers + member + b"\0" * 1024


@pytest.mark.parametrize(
    ("headers", "refused"),
    [(MAX_TAR_HEADER_CHAIN, False), (MAX_TAR_HEADER_CHAIN + 1, True)],
)
def test_a_member_past_the_header_chain_cap_is_refused(
    headers: int, refused: bool
) -> None:
    """Small headers stay far under the byte cap, so only the count stops a chain."""
    data = _chained(headers)

    def names() -> list[str]:
        """Every member name, read under the caps."""
        with tarfile.open(
            fileobj=io.BytesIO(data), mode="r:", tarinfo=BoundedTarInfo
        ) as archive:
            return archive.getnames()

    if refused:
        with pytest.raises(TarHeadersTooLarge, match="more than 8 tar headers"):
            names()
    else:
        assert names() == ["d/" + "n" * 150]
