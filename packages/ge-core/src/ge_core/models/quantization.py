"""The reviewed GGUF quantization vocabulary and the text rule a reported build
rides on, with no transport, so the probe and the API tables read one parser."""

from __future__ import annotations

import re

__all__ = [
    "MAX_REPORTED_TEXT",
    "parse_quantization",
    "short_ascii",
    "stated_quantization",
]

#: Codex security review (2026-11-28): a server could return ~2 MiB names and
#: builds, kept in endpoint_models across create → refresh → revoke.
MAX_REPORTED_TEXT = 100
_GGUF_QUANTIZATION = re.compile(
    r"(?:UD-)?(?:Q[2-8]_(?:[01]|K(?:_[SML]|_XL)?|0_(?:4_4|4_8|8_8))"
    r"|IQ[1-4]_(?:XXS|XS|S|M|NL)|TQ[12]_0|BF16|F16|F32|MXFP4(?:_MOE)?)",
    re.IGNORECASE,
)
#: llama.cpp's `llama_ftype_name` prints these builds under another name, and
#: starts a name with this prefix when it inferred the type from the tensors.
_GUESSED_PREFIX = "(guessed) "
_LLAMA_CPP_SPELLING = {
    "all f32": "F32",
    "iq3_s mix": "IQ3_M",
    "mxfp4 moe": "MXFP4_MOE",
}


def short_ascii(value: object, *, lower: bool = False) -> str | None:
    """A reported text kept only when short, printable ASCII; else None."""
    if not isinstance(value, str) or not value.isascii():
        return None
    value = value.strip()
    if not value or len(value) > MAX_REPORTED_TEXT:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    return value.lower() if lower else value


def parse_quantization(value: object) -> str | None:
    """The reviewed GGUF quantization vocabulary, upper-cased; else None.

    Reads the names `llama_ftype_name` prints for a few builds, and its guess prefix."""
    value = short_ascii(value)
    if value is None:
        return None
    value = value.removeprefix(_GUESSED_PREFIX).strip()
    value = _LLAMA_CPP_SPELLING.get(value.casefold(), value)
    return value.upper() if _GGUF_QUANTIZATION.fullmatch(value) else None


def stated_quantization(value: object) -> tuple[str | None, bool]:
    """The reviewed build a report states, and whether it stated one that was rejected.

    A report naming nothing, or only blanks, is `(None, False)`; one the vocabulary
    rejects is `(None, True)`, so a caller never lets a declaration stand in for it."""
    build = parse_quantization(value)
    stated = bool(value.strip()) if isinstance(value, str) else bool(value)
    return build, build is None and stated
