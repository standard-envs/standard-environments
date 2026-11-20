"""The poster's guard: the run's credentials, and the check that no text about to leave holds one.
Standard library only."""

from __future__ import annotations

import base64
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
        for value in (line.partition("=")[2].strip() for line in lines):
            # runners.read_env_file passes a value as written and _from_env_file without one pair
            # of matching quotes, so the agent may hold either.
            found.add(value)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                found.add(value[1:-1])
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


def _pieces(texts: list[str], alphabet: str) -> list[Counter[tuple[str, ...]]]:
    """Each place in a word that can hold a piece, counted once for the texts as sent and once as
    shown (escapes removed): a stretch of the alphabet's characters (`1/ab` gives `ab`, `ab-ab`
    gives it twice), read whole or bare of marks (`ab.`). The two are kept apart, as an escape can
    change a word's readings and one printed word is not a place in each."""
    stretch = re.compile(f"[{re.escape(alphabet)}]+")
    found: list[Counter[tuple[str, ...]]] = []
    for form in (texts, [text.replace("\\", "") for text in texts]):
        counted: Counter[tuple[str, ...]] = Counter()
        for word in (w for t in form for w in t.split()):
            bare, at = word.strip(_MARKS), len(word) - len(word.lstrip(_MARKS))
            for run in stretch.finditer(word):
                inside = bool(bare) and run.start() <= at and at + len(bare) <= run.end()
                ways = {run.group(), bare} if inside else {run.group()}
                if kept := tuple(sorted(w for w in ways if len(w) >= MIN_PIECE)):
                    counted[kept] += 1
        if counted not in found:  # a text with no escapes reads the same both ways
            found.append(counted)
    return found


def _pieced(needle: str, places: Counter[tuple[str, ...]]) -> bool:
    """Whether the needle is pieces of the texts run together in any order, each place read one way
    and used once: a credential cut up across comments, each piece too short to check alone."""
    kinds = [ways for ways in places if any(way in needle for way in ways)]
    of_way: dict[str, list[int]] = {}
    # A place read only as `ab` comes first for `ab`: whatever an `ab`-or-`ab.` place would have
    # spelled instead, it still can, so trying the wider place too only multiplies the states.
    for i, ways in sorted(enumerate(kinds), key=lambda kind: len(kind[1])):
        for way in ways:
            of_way.setdefault(way, []).append(i)
    sizes = sorted({len(way) for way in of_way})
    first = (0, tuple(places[ways] for ways in kinds))
    seen, todo = {first}, [first]
    while todo:  # a stack: a long needle in short pieces is deeper than Python's recursion limit
        start, left = todo.pop()
        if start == len(needle):
            return True
        for size in sizes:  # ascending, so the first that overruns ends the search from here
            end = start + size
            if end > len(needle):
                break
            for i in of_way.get(needle[start:end], ()):
                if not left[i]:
                    continue
                step = (end, (*left[:i], left[i] - 1, *left[i + 1 :]))
                if step not in seen:
                    seen.add(step)
                    todo.append(step)
                if len(kinds[i]) == 1:
                    break
    return False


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
        if any(_pieced(needle, places) for places in _pieces(texts, alphabet) for needle in group):
            raise CredentialInOutput("the review output holds a credential of this run, in pieces")
