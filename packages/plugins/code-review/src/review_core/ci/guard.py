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


def _places(word: str, stretch: re.Pattern[str]) -> list[tuple[str, ...]]:
    """The places in one word that can hold a piece: each stretch of the alphabet's characters
    (`1/ab` gives `ab`, `ab-ab` gives it twice), read whole or bare of marks (`ab.`)."""
    bare, at = word.strip(_MARKS), len(word) - len(word.lstrip(_MARKS))
    found = []
    for run in stretch.finditer(word):
        inside = bool(bare) and run.start() <= at and at + len(bare) <= run.end()
        ways = {run.group(), bare} if inside else {run.group()}
        if kept := tuple(sorted(w for w in ways if len(w) >= MIN_PIECE)):
            found.append(kept)
    return found


# A kind of place: its readings, how many (per word, in an escaped group), and for words an escape
# changes, their group and reading (1 as sent, 2 as shown with escapes removed).
_Kind = tuple[tuple[str, ...], int, "tuple[int, int] | None"]


def _pieces(texts: list[str], alphabet: str) -> tuple[list[_Kind], list[int]]:
    """Each kind of place in the texts, and the size of each group of escaped words: words an
    escape changes, grouped when they have the same places as sent and as shown."""
    stretch = re.compile(f"[{re.escape(alphabet)}]+")
    plain: Counter[tuple[str, ...]] = Counter()
    alike: Counter[tuple[tuple, tuple]] = Counter()
    for word in (w for t in texts for w in t.split()):
        sent = Counter(_places(word, stretch))
        shown = Counter(_places(word.replace("\\", ""), stretch))
        if sent == shown:
            plain.update(sent)
        else:
            alike[(tuple(sorted(sent.items())), tuple(sorted(shown.items())))] += 1
    kinds: list[_Kind] = [(ways, n, None) for ways, n in plain.items()]
    for g, readings in enumerate(alike):
        for r, places in enumerate(readings, start=1):
            kinds += [(ways, n, (g, r)) for ways, n in places]
    return kinds, list(alike.values())


def _pieced(needle: str, places: tuple[list[_Kind], list[int]]) -> bool:
    """Whether the needle is pieces of the texts run together in any order, each place read one way
    and used once, each escaped word read one way (as sent or as shown) for all its places."""
    every, words = places
    # Readings the needle lacks are dropped first, so places and groups left alike share a counter.
    plain: Counter[tuple[str, ...]] = Counter()
    readings: dict[int, tuple[Counter[tuple[str, ...]], ...]] = {}
    for ways, n, group in every:
        if not (kept := tuple(way for way in ways if way in needle)):
            continue
        if group is None:
            plain[kept] += n
        else:
            readings.setdefault(group[0], (Counter(), Counter()))[group[1] - 1][kept] += n
    alike: Counter[tuple[tuple, tuple]] = Counter()
    for g, (sent, shown) in readings.items():
        if (
            sent <= shown or shown <= sent
        ):  # one reading gives all the other does: each word takes it
            for ways, n in (shown if sent <= shown else sent).items():
                plain[ways] += n * words[g]
        else:
            alike[(tuple(sorted(sent.items())), tuple(sorted(shown.items())))] += words[g]
    kinds: list[_Kind] = [(ways, n, None) for ways, n in plain.items()]
    for g, both in enumerate(alike):
        for r, found in enumerate(both, start=1):
            kinds += [(ways, n, (g, r)) for ways, n in found]
    words = list(alike.values())
    held = [frozenset(ways) for ways, _, _ in kinds]
    of_group: dict[tuple[int, int], list[int]] = {}
    for i, (_, _, group) in enumerate(kinds):
        if group:
            of_group.setdefault(group, []).append(i)

    def fits(used: tuple[int, ...], g: int) -> bool:
        """Whether group g's words, each read one way, hold its uses: the fewest each reading
        needs (its most used place over that place's count per word) total at most its size."""
        need = (
            max((-(-used[j] // kinds[j][1]) for j in of_group.get((g, r), ())), default=0)
            for r in (1, 2)
        )
        return sum(need) <= words[g]

    of_way: dict[str, list[int]] = {}
    # Plain places with the fewest readings come first: once one gives a piece, a place holding all
    # its readings is not tried for it too, as that place stays free for whatever the first would.
    for i in sorted(range(len(kinds)), key=lambda i: (kinds[i][2] is not None, len(kinds[i][0]))):
        for way in kinds[i][0]:
            of_way.setdefault(way, []).append(i)
    sizes = sorted({len(way) for way in of_way})
    first = (0, (0,) * len(kinds))
    seen, todo = {first}, [first]
    while todo:  # a stack: a long needle in short pieces is deeper than Python's recursion limit
        start, used = todo.pop()
        if start == len(needle):
            return True
        for size in sizes:  # ascending, so the first that overruns ends the search from here
            end = start + size
            if end > len(needle):
                break
            took: list[frozenset[str]] = []
            for i in of_way.get(needle[start:end], ()):
                n, group = kinds[i][1:]
                more = (*used[:i], used[i] + 1, *used[i + 1 :])
                if any(t <= held[i] for t in took):
                    continue
                if more[i] > n if group is None else not fits(more, group[0]):
                    continue
                step = (end, more)
                if step not in seen:
                    seen.add(step)
                    todo.append(step)
                if group is None:
                    took.append(held[i])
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
        places = _pieces(texts, alphabet)
        if any(_pieced(needle, places) for needle in group):
            raise CredentialInOutput("the review output holds a credential of this run, in pieces")
