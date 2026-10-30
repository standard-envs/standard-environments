"""Bound raster canvas headers without decoding compressed image data."""

from __future__ import annotations

from typing import Literal

MAX_IMAGE_CHUNKS = 4096


def _integer(
    payload: bytes, start: int, size: int, order: Literal["little", "big"] = "little"
) -> int:
    """Read one complete header integer, rejecting truncated containers."""
    if start < 0 or start + size > len(payload):
        raise ValueError("Truncated raster header")
    return int.from_bytes(payload[start : start + size], order)


def _png_size(payload: bytes) -> tuple[int, int]:
    """Require a complete static PNG container with its leading IHDR canvas."""
    if payload[8:16] != b"\x00\x00\x00\rIHDR":
        raise ValueError("PNG has no leading IHDR")
    size = (_integer(payload, 16, 4, "big"), _integer(payload, 20, 4, "big"))
    offset = 8
    for _ in range(MAX_IMAGE_CHUNKS):
        length = _integer(payload, offset, 4, "big")
        end = offset + 12 + length
        if end > len(payload):
            raise ValueError("Truncated PNG chunk")
        kind = payload[offset + 4 : offset + 8]
        if kind == b"IHDR" and offset != 8:
            raise ValueError("Ambiguous PNG canvas")
        if kind == b"acTL":
            raise ValueError("Animated raster images are unsupported")
        if kind == b"IEND":
            if length != 0 or end != len(payload):
                raise ValueError("Invalid PNG ending")
            return size
        offset = end
    raise ValueError("PNG exceeds chunk limit")


def _jpeg_size(payload: bytes) -> tuple[int, int]:
    """Read the unique JPEG frame header before compressed scan data starts."""
    offset, size = 2, None
    frames = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    for _ in range(MAX_IMAGE_CHUNKS):
        if payload[offset : offset + 1] != b"\xff":
            raise ValueError("Invalid JPEG marker")
        while payload[offset : offset + 1] == b"\xff":
            offset += 1
        marker = _integer(payload, offset, 1)
        offset += 1
        if marker == 0xDA and size is not None:
            return size
        if marker in {0x00, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            raise ValueError("Invalid JPEG frame boundary")
        length = _integer(payload, offset, 2, "big")
        if length < 2 or offset + length > len(payload):
            raise ValueError("Truncated JPEG segment")
        if marker in frames:
            if size is not None or length < 8:
                raise ValueError("Ambiguous JPEG frame")
            size = (
                _integer(payload, offset + 5, 2, "big"),
                _integer(payload, offset + 3, 2, "big"),
            )
        offset += length
    raise ValueError("JPEG exceeds segment limit")


def _gif_blocks(payload: bytes, offset: int) -> int:
    """Skip complete GIF sub-blocks without interpreting compressed bytes."""
    for _ in range(MAX_IMAGE_CHUNKS):
        count = _integer(payload, offset, 1)
        offset += count + 1
        if offset > len(payload):
            raise ValueError("Truncated GIF sub-block")
        if count == 0:
            return offset
    raise ValueError("GIF exceeds sub-block limit")


def _gif_size(payload: bytes) -> tuple[int, int]:
    """Check logical and frame dimensions and refuse animated GIFs."""
    width, height = _integer(payload, 6, 2), _integer(payload, 8, 2)
    packed = _integer(payload, 10, 1)
    offset = 13 + (3 * 2 ** ((packed & 7) + 1) if packed & 0x80 else 0)
    frames = 0
    for _ in range(MAX_IMAGE_CHUNKS):
        marker = _integer(payload, offset, 1)
        offset += 1
        if marker == 0x3B and frames == 1 and offset == len(payload):
            return width, height
        if marker == 0x21:
            offset = _gif_blocks(payload, offset + 1)
        elif marker == 0x2C:
            frames += 1
            if frames > 1:
                raise ValueError("Animated raster images are unsupported")
            width = max(
                width, _integer(payload, offset, 2) + _integer(payload, offset + 4, 2)
            )
            height = max(
                height,
                _integer(payload, offset + 2, 2) + _integer(payload, offset + 6, 2),
            )
            packed = _integer(payload, offset + 8, 1)
            offset += 9 + (3 * 2 ** ((packed & 7) + 1) if packed & 0x80 else 0)
            offset = _gif_blocks(payload, offset + 1)
        else:
            raise ValueError("Invalid GIF block")
    raise ValueError("GIF exceeds block limit")


def _webp_size(payload: bytes) -> tuple[int, int]:
    """Check RIFF canvas and frame headers and refuse animation chunks."""
    if _integer(payload, 4, 4) + 8 != len(payload):
        raise ValueError("Invalid WebP RIFF length")
    offset, width, height, frames = 12, 0, 0, 0
    for _ in range(MAX_IMAGE_CHUNKS):
        if offset == len(payload) and frames == 1:
            return width, height
        kind, length = payload[offset : offset + 4], _integer(payload, offset + 4, 4)
        start = offset + 8
        end = start + length
        if end > len(payload):
            raise ValueError("Truncated WebP chunk")
        body = payload[start:end]
        if kind in {b"ANIM", b"ANMF"}:
            raise ValueError("Animated raster images are unsupported")
        if kind == b"VP8X":
            if len(body) != 10 or body[0] & 2:
                raise ValueError("Invalid or animated WebP canvas")
            w, h = _integer(body, 4, 3) + 1, _integer(body, 7, 3) + 1
        elif kind == b"VP8 ":
            if body[3:6] != b"\x9d\x01\x2a":
                raise ValueError("Invalid WebP frame header")
            w, h = _integer(body, 6, 2) & 0x3FFF, _integer(body, 8, 2) & 0x3FFF
            frames += 1
        elif kind == b"VP8L":
            if body[:1] != b"\x2f":
                raise ValueError("Invalid WebP lossless header")
            bits = _integer(body, 1, 4)
            w, h = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            frames += 1
        else:
            w, h = 0, 0
        if frames > 1:
            raise ValueError("Ambiguous WebP frames")
        width, height = max(width, w), max(height, h)
        offset = end + (length & 1)
    raise ValueError("WebP exceeds chunk limit")


def raster_dimensions(payload: bytes, media: str) -> tuple[int, int]:
    """Return static canvas dimensions without decompressing pixels."""
    parsers = {
        "image/png": _png_size,
        "image/jpeg": _jpeg_size,
        "image/gif": _gif_size,
        "image/webp": _webp_size,
    }
    size = parsers[media](payload)
    if min(size) < 1:
        raise ValueError("Raster dimensions must be positive")
    return size
