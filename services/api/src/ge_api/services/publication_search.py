"""The per-benchmark word set the Library's one search reads over Zero.

The index matches a word inside a whitespace token; the set holds those tokens, lowered,
unique and sorted, in chunks of whole tokens, so a word matches a chunk the same way.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence

from ge_api.services.catalog_search import split_words

#: UTF-8 bytes of whole tokens per chunk. Measured 2026-12-09 (STA-469) in zero-cache's
#: SQLite: 12-58 ms a word over 10-60 MB, at most 216 KB synced for a word in every one.
CHUNK_BYTES = 256


def word_set(texts: Iterable[str]) -> list[str]:
    """The unique, lowered whitespace tokens of *texts*, sorted."""
    return sorted({token for text in texts for token in text.lower().split()})


def chunks(tokens: Sequence[str]) -> list[str]:
    """*tokens* joined into chunks of at most `CHUNK_BYTES`; a longer token is alone."""
    found: list[str] = []
    part: list[str] = []
    size = 0
    for token in tokens:
        length = len(token.encode()) + 1
        if part and size + length > CHUNK_BYTES:
            found.append(" ".join(part))
            part, size = [], 0
        part.append(token)
        size += length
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
