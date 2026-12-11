"""The per-benchmark word set the Library's one search reads over Zero.

The set holds whole lowercase tokens, unique and sorted. A search matches substrings
inside those tokens, as the index does.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence

from ge_api.services.catalog_search import (
    SEARCH_WORD_CHARACTERS,
    search_tokens,
    split_words,
)

#: UTF-8 packing size for ordinary tokens. Measured 2026-12-09 (STA-469) in zero-cache's
#: SQLite: 12-58 ms a word over 10-60 MB, at most 216 KB synced for a word in every one.
CHUNK_BYTES = 256
_TOKEN_WINDOW = 2 * SEARCH_WORD_CHARACTERS
_TOKEN_OVERLAP = SEARCH_WORD_CHARACTERS - 1


def word_set(texts: Iterable[str]) -> list[str]:
    """The unique lowercase search tokens of *texts*, sorted."""
    return sorted({token for text in texts for token in search_tokens(text)})


def chunks(tokens: Sequence[str]) -> list[str]:
    """Pack ordinary tokens and store oversized tokens in overlapping windows."""
    found: list[str] = []
    part: list[str] = []
    size = 0
    for token in tokens:
        length = len(token.encode())
        if part and size + length + 1 > CHUNK_BYTES:
            found.append(" ".join(part))
            part, size = [], 0
        if length > CHUNK_BYTES:
            stride = _TOKEN_WINDOW - _TOKEN_OVERLAP
            # Skip a trailing slice when its text already fits in the previous window.
            end = max(1, len(token) - _TOKEN_OVERLAP)
            found.extend(
                token[start : start + _TOKEN_WINDOW] for start in range(0, end, stride)
            )
            continue
        part.append(token)
        size += length + 1
    if part:
        found.append(" ".join(part))
    return found


def chunks_digest(stored: Sequence[str]) -> str:
    """A stable digest of *stored* chunks, so an unchanged word set is not rewritten."""
    return hashlib.sha256("\n".join(stored).encode()).hexdigest()


def matches(stored: Sequence[str], q: str) -> bool:
    """Whether the *stored* chunks hold every split word of *q*, as the index does."""
    split = split_words(q)
    return bool(split) and all(any(word in chunk for chunk in stored) for word in split)
