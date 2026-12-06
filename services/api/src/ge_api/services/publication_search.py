"""The per-publication word set a Zero search reads instead of scanning members.

The REST task search runs through Tantivy with whitespace-tokenized fields and a
regex per word (`.*word.*`), so a word matches a substring inside any token of the
fields the index reads. The stored set is those tokens, lowered and unique, joined by
spaces; a search matches when every split word is a substring of that joined set.
A split word never contains a space, so a substring cannot cross a token boundary.
"""

from __future__ import annotations

from collections.abc import Iterable

from ge_api.services.catalog_search import split_words


def word_set(texts: Iterable[str]) -> str:
    """The unique, lowered whitespace tokens of *texts*, space-joined."""
    return " ".join(sorted({token for text in texts for token in text.lower().split()}))


def matches(words: str, q: str) -> bool:
    """Whether the stored *words* hold every split word of *q*, as the index does."""
    split = split_words(q)
    return bool(split) and all(word in words for word in split)
