"""The reviewed GGUF quantization vocabulary and the text rule a reported build
rides on, with no transport, so the probe and the API tables read one parser."""

from __future__ import annotations

import hashlib
import re

__all__ = [
    "MAX_REPORTED_TEXT",
    "joined_digest",
    "parse_quantization",
    "rejection_state",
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
    """The reviewed GGUF build, upper-cased, as llama.cpp's own spellings name it;
    else None."""
    value = short_ascii(value)
    if value is None:
        return None
    value = value.removeprefix(_GUESSED_PREFIX).strip()
    value = _LLAMA_CPP_SPELLING.get(value.casefold(), value)
    return value.upper() if _GGUF_QUANTIZATION.fullmatch(value) else None


def stated_quantization(value: object) -> tuple[str | None, str | None]:
    """The reviewed build a report states, and the digest of one it states and the
    vocabulary rejects; (None, None) when it states nothing."""
    build = parse_quantization(value)
    # Review (PR 2994), shown invalid: a truthy non-string report (e.g. a numeric
    # file-type code) still states a build the vocabulary cannot read; treating it as
    # unstated would let a model of unknown format run with no build, so it is marked
    # and the owner declares once.
    text = value.strip() if isinstance(value, str) else repr(value) if value else ""
    if build is not None or not text:
        return build, None
    return None, hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def joined_digest(*digests: str | None) -> str | None:
    """One digest of every rejected report given, so a change in any of them shows;
    None when none was rejected."""
    stated = [digest for digest in digests if digest is not None]
    if len(stated) < 2:
        return stated[0] if stated else None
    return hashlib.sha256("\n".join(stated).encode()).hexdigest()


def rejection_state(
    build: str | None,
    digest: str | None,
    *,
    stored: tuple[bool, str | None],
    declared: str | None,
) -> tuple[bool, str | None]:
    """The row's (unrecognized, digest) after a report: a recognized build clears both,
    silence keeps both, a rejected one marks it unless declared over the same digest."""
    marked, held = stored
    if build is not None:
        return False, None
    if digest is None:
        return stored
    return not (digest == held and declared is not None and not marked), digest
