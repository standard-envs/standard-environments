"""Resolve merge conflicts that sit only in OKF notes' attestation frontmatter: run it
after `git merge origin/main` stops; it exits 1 naming each file left for a person."""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from typing import Any

import yaml

_START, _BASE, _MIDDLE, _END = "<<<<<<< ", "||||||| ", "=======", ">>>>>>> "
_EARLIER = " Earlier: "
_RECORD = ("by", "at", "details", "method", "status")
_ABSENT = object()  # a mapping field one side does not carry, unlike a `null` one


def _git(*args: str) -> str:
    """Output of one git command in the current checkout."""
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True
    ).stdout


def _split(text: str) -> tuple[str, str]:
    """A note's frontmatter (between the `---` lines) and the rest."""
    if not text.startswith("---\n"):
        raise ValueError("no frontmatter")
    front, sep, body = text[4:].partition("\n---\n")
    if not sep:
        raise ValueError("frontmatter never closes")
    return front, body


def _meta(text: str) -> dict[str, Any]:
    """A note's parsed frontmatter."""
    return yaml.safe_load(_split(text)[0]) or {}


def _stage(path: str, stage: int) -> str:
    """One side of the merge: 1 the base, 2 ours, 3 theirs; empty when absent."""
    try:
        return _git("show", f":{stage}:{path}")
    except subprocess.CalledProcessError:
        return ""


def _ours_in_hunks(text: str) -> str:
    """The merged file with our side of each conflict hunk; refuses a hunk in the
    note's text, which no rule may resolve."""
    lines = text.split("\n")
    end = lines.index("---", 1)
    out: list[str] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith(_START):
            out.append(lines[index])
            index += 1
            continue
        middle = lines.index(_MIDDLE, index)
        stop = next(j for j in range(middle, len(lines)) if lines[j].startswith(_END))
        if stop > end:
            raise ValueError(f"a conflict at line {index + 1} is in the note's text")
        # diff3 and zdiff3 put the base lines between our side and "=======".
        ours_end = next(
            (j for j in range(index + 1, middle) if lines[j].startswith(_BASE)), middle
        )
        # A field only theirs changed inside this hunk is dropped here, and `_check`
        # then refuses the note: a person merges it, never a guess.
        out.extend(lines[index + 1 : ours_end])
        index = stop + 1
    return "\n".join(out)


def _block(text: str) -> tuple[int, int]:
    """Where the `verified:` block's indented lines start and stop in *text*."""
    lines = text.split("\n")
    start = lines.index("verified:") + 1
    stop = start
    while stop < len(lines) and lines[stop].startswith("  "):
        stop += 1
    return start, stop


def _entries(text: str) -> list[list[str]]:
    """A `verified:` list's entries as their own lines, verbatim; none for a mapping."""
    if not isinstance(_meta(text).get("verified"), list):
        return []
    lines = text.split("\n")
    start, stop = _block(text)
    entries: list[list[str]] = []
    for line in lines[start:stop]:
        if line.startswith("  - "):
            entries.append([])
        entries[-1].append(line)
    return entries


def _parsed(entry: list[str]) -> Any:
    """One entry's value, for comparing entries across the merge's sides."""
    return yaml.safe_load("\n".join(entry))


def _quoted(value: str) -> str:
    """A YAML double-quoted scalar on one line."""
    return yaml.safe_dump(
        value, default_style='"', width=10**9, allow_unicode=True
    ).strip()


def _field(key: str, value: Any) -> list[str]:
    """One mapping attestation field as indented lines: text double-quoted, `status`
    and any nested value as YAML writes them."""
    if isinstance(value, str) and key != "status":
        return [f"  {key}: {_quoted(value)}"]
    dumped = yaml.safe_dump(
        {key: value}, sort_keys=False, width=10**9, allow_unicode=True
    )
    return [f"  {line}" for line in dumped.rstrip("\n").split("\n")]


def _norm(record: dict[str, Any]) -> dict[str, Any]:
    """A mapping attestation as `VerificationRecord` reads it: `status` defaults to
    pass and a `null` field is the same as a missing one."""
    return {"status": "pass", **{k: v for k, v in record.items() if v is not None}}


def _chained(base: Any, mine: Any, other: Any) -> str:
    """One "Earlier:" chain merged three ways: our new segments, theirs, then the
    chain both started from; refuses a side that rewrote that shared chain."""
    shared = str(base).split(_EARLIER) if base else []

    def new(chain: Any) -> list[str]:
        """The segments a side put ahead of the shared chain; none for a missing one."""
        segments = str(chain).split(_EARLIER) if chain else []
        if not shared:
            return segments
        if segments[-len(shared) :] != shared:
            raise ValueError("a side rewrote the attestation history both started from")
        return segments[: -len(shared)]

    ours_new = new(mine)
    # A segment both sides added word for word is kept once: one mapping holds one
    # `by`, so the copy adds nothing, and repeat merges never double it.
    theirs_new = [segment for segment in new(other) if segment not in ours_new]
    return _EARLIER.join(ours_new + theirs_new + shared)


def _changeover(
    base: Any, listed: list[list[str]], record: dict[str, Any]
) -> list[str]:
    """One side put list entries above the note's old mapping and the other chained
    onto it: the new entries, then the other side's record in the old one's place."""
    if not isinstance(base, dict) or not listed or _parsed(listed[-1]) != [base]:
        raise ValueError("the sides disagree on the shape of `verified:`")
    for key in ("details", "method"):
        _chained(base.get(key), record.get(key), base.get(key))
    lines = [line for key, value in record.items() for line in _field(key, value)]
    entry = ["  - " + lines[0][2:], *("  " + line for line in lines[1:])]
    return [line for item in listed[:-1] for line in item] + entry


def _merged_block(base: str, ours: str, theirs: str) -> list[str]:
    """The `verified:` lines both sides' attestations need: for a list, ours then
    theirs' new entries; for one mapping, ours with theirs chained in as "Earlier:"."""
    mine, other = _meta(ours).get("verified"), _meta(theirs).get("verified")
    if isinstance(mine, dict) and isinstance(other, dict):
        held = _meta(base).get("verified") if base else None
        if held is not None and not isinstance(held, dict):
            raise ValueError("the sides disagree on the shape of `verified:`")
        start = held if isinstance(held, dict) else {}
        if start and _norm(start) in (_norm(mine), _norm(other)):
            # One side left the record as it was: the other side's whole record stands.
            record = other if _norm(mine) == _norm(start) else mine
            return [
                line for key, value in record.items() for line in _field(key, value)
            ]
        if _norm(mine)["status"] != _norm(other)["status"]:
            raise ValueError("the sides' attestations disagree on `status`")
        merged = dict(mine)
        for key in (set(mine) | set(other)) - set(_RECORD):
            merged[key] = _expected(
                start.get(key, _ABSENT), mine.get(key, _ABSENT), other.get(key, _ABSENT)
            )
        merged = {key: value for key, value in merged.items() if value is not _ABSENT}
        for key in ("details", "method"):
            chain = _chained(start.get(key), mine.get(key), other.get(key))
            if chain:
                merged[key] = chain
            else:
                merged.pop(key, None)
        return [line for key, value in merged.items() for line in _field(key, value)]
    base_verified = _meta(base).get("verified") if base else None
    if isinstance(mine, list) and isinstance(other, dict):
        return _changeover(base_verified, _entries(ours), other)
    if isinstance(mine, dict) and isinstance(other, list):
        return _changeover(base_verified, _entries(theirs), mine)
    if not (isinstance(mine, list) and isinstance(other, list)):
        raise ValueError("the sides disagree on the shape of `verified:`")
    # A note first attested as one mapping holds it as its oldest entry. `_parsed` of
    # a list entry ("  - by: ...") is a one-item list, so the base is wrapped twice
    # to compare equal; test_okf_resolver_keeps_a_note_first_attested_as_one_mapping
    # pins the order ours, theirs, then this entry.
    held = (
        [_parsed(entry) for entry in _entries(base)]
        if isinstance(base_verified, list)
        else [[base_verified]]
        if base_verified
        else []
    )
    ours_entries = _entries(ours)
    for entries in (ours_entries, _entries(theirs)):
        tail = [_parsed(entry) for entry in entries[len(entries) - len(held) :]]
        if len(entries) < len(held) or (held and tail != held):
            raise ValueError(
                "a side edited or removed an attestation both started from"
            )
    seen = [_parsed(entry) for entry in ours_entries]
    added = [entry for entry in _entries(theirs) if _parsed(entry) not in seen + held]
    new_ours = [e for e in ours_entries if _parsed(e) not in held]
    kept = [e for e in ours_entries if _parsed(e) in held]
    return [line for entry in new_ours + added + kept for line in entry]


def _instant(line: str) -> datetime:
    """A `timestamp:` line's value as an instant; refuses one without a UTC offset."""
    value = datetime.fromisoformat(line.partition(":")[2].strip().strip("'\""))
    if value.tzinfo is None:
        raise ValueError(f"{line!r} names no UTC offset")
    return value


def _timestamp(ours: str, theirs: str) -> str | None:
    """The later of the two sides' frontmatter `timestamp:` lines, as instants."""
    stamps = [
        line
        for text in (ours, theirs)
        for line in _split(text)[0].split("\n")
        if line.startswith("timestamp:")
    ]
    return max(stamps, key=_instant) if stamps else None


def _expected(base: Any, ours: Any, theirs: Any) -> Any:
    """What a three-way merge of one value gives, or a refusal when both changed it."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    raise ValueError("both sides changed the same field")


def _check(result: str, base: str, ours: str, theirs: str) -> None:
    """Refuse a resolution that is not each side's attestations plus a three-way
    merge of every other field."""
    got, b, o, t = (
        _meta(text) if text else {} for text in (result, base, ours, theirs)
    )
    for key in set(b) | set(o) | set(t):
        if key in ("verified", "timestamp"):
            continue
        wanted = _expected(
            b.get(key, _ABSENT), o.get(key, _ABSENT), t.get(key, _ABSENT)
        )
        if got.get(key, _ABSENT) != wanted:
            raise ValueError(f"field {key!r} did not merge cleanly")
    mine, other = o.get("verified"), t.get("verified")
    if isinstance(mine, list) and isinstance(other, list):
        wanted = mine + [entry for entry in other if entry not in mine]
        if sorted(map(repr, got.get("verified") or [])) != sorted(map(repr, wanted)):
            raise ValueError("the attestations are not both sides' entries")
    elif isinstance(mine, dict) and isinstance(other, dict):
        kept = got.get("verified") or {}
        start = b.get("verified")
        held: dict[str, Any] = start if isinstance(start, dict) else {}
        if held and _norm(held) in (_norm(mine), _norm(other)):
            if kept != (other if _norm(mine) == _norm(held) else mine):
                raise ValueError("the attestation is not the side that changed it")
            return
        if (kept.get("by"), _norm(kept)["status"]) != (
            mine.get("by"),
            _norm(other)["status"],
        ):
            raise ValueError("the attestation is not ours, or hides their status")
        for key in (set(mine) | set(other)) - set(_RECORD):
            wanted = _expected(
                held.get(key, _ABSENT), mine.get(key, _ABSENT), other.get(key, _ABSENT)
            )
            if kept.get(key, _ABSENT) != wanted:
                raise ValueError(f"the attestation's {key!r} did not merge cleanly")
    elif isinstance(mine, (list, dict)) and isinstance(other, (list, dict)):
        listed, record = (mine, other) if isinstance(mine, list) else (other, mine)
        if got.get("verified") != [*listed[:-1], record]:
            raise ValueError("the changeover did not keep both sides' records")


def resolve(path: str) -> str:
    """The note at *path* with its frontmatter conflicts resolved, or ValueError."""
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    base, ours, theirs = (_stage(path, stage) for stage in (1, 2, 3))
    if not ours or not theirs:
        raise ValueError("one side deleted the note")
    lines = _ours_in_hunks(text).split("\n")
    start, stop = _block("\n".join(lines))
    lines[start:stop] = _merged_block(base, ours, theirs)
    stamp = _timestamp(ours, theirs)
    stamped = ["timestamp" in _meta(text) for text in (ours, theirs)]
    if base and "timestamp" in _meta(base) and stamped.count(False) == 1:
        raise ValueError("one side deleted `timestamp:`")
    end = lines.index("---", 1)
    if stamp is not None:
        if not any(line.startswith("timestamp:") for line in lines[:end]):
            raise ValueError("a side deleted `timestamp:` the other changed")
        lines[:end] = [
            stamp if line.startswith("timestamp:") else line for line in lines[:end]
        ]
    result = "\n".join(lines)
    _check(result, base, ours, theirs)
    return result


def main() -> int:
    """Resolve and stage every conflicted OKF note; list what is left."""
    left = []
    for path in filter(
        None, _git("diff", "--name-only", "-z", "--diff-filter=U").split("\0")
    ):
        if not (path.startswith("okf/") and path.endswith(".md")):
            left.append(f"{path}: not an OKF note")
            continue
        try:
            resolved = resolve(path)
        except Exception as exc:  # noqa: BLE001 -- one odd note is named, never stops the run
            left.append(f"{path}: {exc or type(exc).__name__}")
            continue
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(resolved)
        _git("--literal-pathspecs", "add", "--", path)
        print(f"resolved {path}")
    for line in left:
        print(f"left for you: {line}", file=sys.stderr)
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
