"""The poster's guard: the run's credentials, and the check that no text about to leave holds one.
Standard library only."""

from __future__ import annotations

import base64
import functools
import json
import os
import re
from collections import Counter
from pathlib import Path

MIN_CREDENTIAL = 16  # shorter strings in a login file are ids and modes, not credentials
# The marks Markdown or prose puts around a word; a piece of a credential may sit inside them.
_MARKS = "`*_~'\"()[]{}<>.,;:!?|"
# A one-character word is no piece: a review whose one-character words covered 0-9 and a-f spelled
# out every secret's hex form and was refused (measured on a test review, 2026-11-19).
MIN_PIECE = 2


class CredentialInOutput(Exception):
    """The text about to be posted holds a credential of this run; nothing was posted."""


def _strings(value) -> list[str]:
    """Every string inside a JSON value, at any depth."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def credentials(files: list[Path], names: list[str], env_files: list[Path] = ()) -> list[str]:
    """Every credential the run holds (long strings of the login files and named variables), which
    the poster checks its output against, as the reviewer agents can read the seeded login."""
    found: set[str] = set()
    for path in files:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:  # unchecked is unsafe: stop rather than post
            raise CredentialInOutput(f"cannot read the login file {path} to check against") from exc
        try:
            found.update(_strings(json.loads(text)))
        except ValueError:  # a login that is not JSON (a bare token file): each line counts
            found.update(line.strip() for line in text.splitlines())
    for path in env_files:  # an order's variables: each value after the first `=`
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise CredentialInOutput(f"cannot read the env file {path} to check against") from exc
        found.update(line.partition("=")[2].strip() for line in lines)
    found.update(os.environ.get(n, "") for n in names)
    return sorted(s for s in found if len(s) >= MIN_CREDENTIAL)


def _forms(text: str) -> tuple[str, str]:
    """The text as sent and as GitHub shows it: Markdown escapes and whitespace removed."""
    return text, re.sub(r"\s+", "", text.replace("\\", ""))


def _encodings(secret: str, floor: int = MIN_CREDENTIAL) -> list[str]:
    """The secret as a misled reviewer might copy it (as is, reversed, hex, its own base64) and the
    base64 run, at least `floor` long, that only it produces at each of the three byte offsets."""
    raw = secret.encode()
    found = [secret, secret[::-1], raw.hex()]
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        # Whole, padding and all: under three bytes, as `x` is `eA==`, no offset gives a run.
        if len(whole := encode(raw).decode()) >= floor:
            found.append(whole)
        for k in range(3):
            start, end = (4 if k else 0), (k + len(raw)) // 3 * 4
            core = encode(b"\0" * k + raw).decode()[start:end]
            if len(core) >= floor:
                found.append(core)
    return found


def _pieces(texts: list[str], alphabet: str) -> Counter[str]:
    """Each word as sent or shown, bare of marks, and its stretches of the alphabet's characters
    alone (`1/ab` gives `ab`, `ab-ab` gives it twice), each place in a word spent at most once."""
    stretch = re.compile(f"[{re.escape(alphabet)}]+")
    found: Counter[str] = Counter()
    for form in (texts, [text.replace("\\", "") for text in texts]):
        counted: Counter[str] = Counter()
        for word in (w for t in form for w in t.split()):
            counted.update(Counter(stretch.findall(word)) | Counter({word, word.strip(_MARKS)}))
        found |= Counter({p: n for p, n in counted.items() if len(p) >= MIN_PIECE})
    return found


def _pieced(needle: str, words: Counter[str], sizes: list[int]) -> bool:
    """Whether the needle is words of the texts run together in any order, none used more often
    than printed: a credential cut into pieces across comments, each too short to check alone."""
    pieces = [w for w in words if w in needle]
    index = {w: i for i, w in enumerate(pieces)}

    @functools.cache
    def tiled(start: int, left: tuple[int, ...]) -> bool:
        """Whether the needle from `start` on is pieces still left, `left[i]` uses of piece i."""
        if start == len(needle):
            return True
        for size in sizes:  # ascending, so the first that overruns ends the search from here
            end = start + size
            if end > len(needle):
                break
            i = index.get(needle[start:end])
            if i is not None and left[i] and tiled(end, (*left[:i], left[i] - 1, *left[i + 1 :])):
                return True
        return False

    return tiled(0, tuple(words[w] for w in pieces))


def _check(texts: list[str], secrets: list[str]) -> None:
    """Raise CredentialInOutput when any text, as sent or as shown, holds a form of a secret,
    or the words of all the texts together spell one out."""
    needles = [n for secret in secrets for n in _encodings(secret)]
    for text in texts:
        for form in _forms(text):
            if any(needle in form for needle in needles):
                raise CredentialInOutput("the review output holds a credential of this run")
    by_alphabet = {}
    for needle in needles:
        by_alphabet.setdefault("".join(sorted(set(needle))), []).append(needle)
    for alphabet, group in by_alphabet.items():
        pieces = _pieces(texts, alphabet)
        sizes = sorted({len(p) for p in pieces})
        if any(_pieced(needle, pieces, sizes) for needle in group):
            raise CredentialInOutput("the review output holds a credential of this run, in pieces")
