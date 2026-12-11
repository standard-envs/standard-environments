"""Stream gzip-compressed PAX tar members from their headers and byte chunks."""

from __future__ import annotations

import tarfile
import zlib
from collections.abc import Generator, Iterable
from contextlib import closing


class TarMemberSizeMismatch(OSError):
    """A member supplied a different number of bytes than its tar header declares."""


def tar_gz(
    members: Iterable[tuple[tarfile.TarInfo, Generator[bytes]]],
) -> Generator[bytes]:
    """Frame and compress one member at a time, closing its body on interruption."""
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    written = 0
    for info, chunks in members:
        with closing(chunks):
            header = info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape")
            written += len(header)
            if packed := compressor.compress(header):
                yield packed
            size = 0
            for data in chunks:
                size += len(data)
                if size > info.size:
                    raise TarMemberSizeMismatch(info.name)
                if packed := compressor.compress(data):
                    yield packed
            if size != info.size:
                raise TarMemberSizeMismatch(info.name)
        padding = -size % tarfile.BLOCKSIZE
        written += size + padding
        if packed := compressor.compress(tarfile.NUL * padding):
            yield packed
    # Two zero blocks end the archive; tar pads the stream to a record.
    end = 2 * tarfile.BLOCKSIZE
    end += -(written + end) % tarfile.RECORDSIZE
    yield compressor.compress(tarfile.NUL * end) + compressor.flush()
