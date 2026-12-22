"""Reads the part of Cloud Logging's query language the plugin and its agent write, and tests an entry against it."""

from __future__ import annotations

import re
import unicodedata
import warnings
from collections.abc import Callable
from datetime import datetime
from typing import Any

Entry = dict[str, Any]
Test = Callable[[Entry], bool]
#: A field path and the operator before a list of values.
Field = tuple[list[str], str]

#: White space and comments, which run from two dashes to the end of their line.
SPACE = re.compile(r"(?:\s+|--[^\n]*)*")
STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
#: A field path: names joined by dots, where a name with dots of its own is quoted.
PATH = re.compile(r'[A-Za-z_]\w*(?:\.(?:[A-Za-z_][\w-]*|"(?:[^"\\]|\\.)*"))*')
SEGMENT = re.compile(r'"((?:[^"\\]|\\.)*)"|[^."]+')
OPERATOR = re.compile(r">=|<=|!=|=~|!~|=|:|>|<")
#: An unquoted value, which ends at white space, a bracket, a quote or the two dashes of a comment.
BARE = re.compile(r'(?:(?!--)[^\s()"])+')
#: Characters Logging's page calls special in an unquoted value and no number carries.
SPECIAL = re.compile(r"[~=:<>,]")
WORD = re.compile(r"(AND|OR|NOT)\b")
#: The fraction of a second in a time; Logging keeps nine digits and `datetime` only six.
FRACTION = re.compile(r"(?<=:\d\d)\.(\d+)")
#: A time as RFC 3339 writes it, which is narrower than what `datetime.fromisoformat` takes.
MOMENT = re.compile(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)")
#: A day alone, which Logging reads as its midnight in UTC.
DAY = re.compile(r"\d{4}-\d\d-\d\d")
#: The code points NFKC_CF drops (Unicode's Default_Ignorable_Code_Point), which `unicodedata` does not list.
IGNORED = re.compile(
    r"[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164"
    r"\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
#: The paths of an entry that hold a time; a payload's own `timestamp` is text, as Logging stores it.
TIMES = (["timestamp"], ["receiveTimestamp"])
SEVERITIES = ("DEFAULT", "DEBUG", "INFO", "NOTICE", "WARNING", "ERROR", "CRITICAL", "ALERT", "EMERGENCY")


class Unparseable(ValueError):
    """The filter is not one this reader takes; the message names the token it stopped at, as the API's does."""


#: The escapes that stand for another character; any other escaped character stands for itself.
ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


def _folded(text: str) -> str:
    """Text as Logging compares it outside a regular expression: NFKC_CF, so `Straße` is `strasse`
    and a soft hyphen is not there."""
    return unicodedata.normalize("NFKC", IGNORED.sub("", unicodedata.normalize("NFKC", text)).casefold())


def _unescaped(text: str) -> str:
    """A quoted string's content with its backslash escapes read."""
    return re.sub(r"\\(.)", lambda found: ESCAPES.get(found[1], found[1]), text)


def _has(held: Any, value: str) -> bool:
    """`:` over everything under a value: text by any part of it, a number or a boolean only as a whole.
    Logging's page gives `:` to text and is silent on the rest, where equality is the narrowest reading."""
    if isinstance(held, dict):
        return any(_has(inner, value) for inner in held.values())
    if isinstance(held, list):
        return any(_has(inner, value) for inner in held)
    if isinstance(held, str):
        return _folded(value) in _folded(held)
    if isinstance(held, bool):
        return _folded(value) == str(held).lower()
    number = _number(value)
    return held is not None and number is not None and float(held) == number


def instant(text: str) -> tuple[datetime, int] | None:
    """An RFC 3339 time as its whole second and its nanoseconds, or None when the text is not one."""
    cut = FRACTION.search(text)
    try:
        second = datetime.fromisoformat(FRACTION.sub("", text.upper(), count=1))  # RFC 3339 allows `t` and `z`
    except ValueError:
        return None
    return second, int(cut[1].ljust(9, "0")[:9]) if cut else 0


def _ordered(path: list[str], held: Any, operator: str, value: str) -> bool:
    """`<`, `<=`, `>`, `>=` by what the entry holds: a time, a severity's rank, a number, else text without case.
    A value that cannot be read as the held number is no match, as a failed conversion is in Logging."""
    left: Any = _folded(str(held))
    right: Any = _folded(value)
    moments = instant(str(held)), instant(value)
    if path == ["severity"] and left.upper() in SEVERITIES and right.upper() in SEVERITIES:
        left, right = SEVERITIES.index(left.upper()), SEVERITIES.index(right.upper())
    elif (
        path in TIMES
        and moments[0] is not None
        and moments[1] is not None
        and (moments[0][0].tzinfo is None) == (moments[1][0].tzinfo is None)
    ):
        left, right = moments
    elif isinstance(held, int | float) and not isinstance(held, bool):
        number = _number(value)
        if number is None:
            return False
        left, right = float(held), number
    return {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[operator]


def _compare(path: list[str], operator: str, value: str, bare: bool = False) -> Test:
    """One comparison of a field with one value; a field the entry lacks matches nothing, `!=` and `!~` included.
    `bare` says the value stood outside quotes, where `*` asks for presence and `NULL_VALUE` for a null."""
    exists, null = bare and operator == ":" and value == "*", bare and value == "NULL_VALUE"
    text = path not in TIMES and path != ["severity"]  # a time and a severity are JSON strings, not text fields
    if not text and operator == ":" and not exists:
        operator = "="  # `:` finds a part of text; a time or a severity it matches as a whole, as a number
    if path in TIMES and operator in ("=", "!=", "<", "<=", ">", ">=") and DAY.fullmatch(value):
        value += "T00:00:00Z"  # Logging reads a day alone as its midnight in UTC
    with warnings.catch_warnings():
        # Logging's expressions are RE2, where `[[]` is plain; Python reads it the same and only warns.
        # Review (bot, 2026-11-15), not changed: Python's engine stays. RE2 would be a new dependency for
        # forms no recorded filter uses; the contract says a pattern only RE2 or only Python takes can differ.
        warnings.simplefilter("ignore", FutureWarning)
        pattern = re.compile(value) if operator in ("=~", "!~") else None

    def test(entry: Entry) -> bool:
        """Whether the entry's field stands in this relation to the value."""
        reached = _reached(entry, path)
        if exists:  # explicitly there, a null included; a default the entry leaves out is not
            return bool(reached)
        # Review (bot, 2026-11-15), not changed: only `severity` gets its default. Logging gives every
        # omitted `LogEntry` field one (`httpRequest.remoteIp`); the fake holds no schema, and the contract says so.
        if not reached and path == ["severity"]:
            reached = ["DEFAULT"]  # Logging leaves the lowest severity out of an entry's JSON
        return any(found(held) for held in reached)

    def found(held: Any) -> bool:
        """Whether one value the path leads to passes: a list by any member, an object never."""
        if operator == ":":
            return _has(held, value)
        if isinstance(held, list):  # Logging compares each member and takes any that passes
            return any(found(member) for member in held if not isinstance(member, dict))
        return False if isinstance(held, dict) else one(held)

    def one(held: Any) -> bool:
        """Whether one string, number, boolean or null stands in this relation to the value."""
        if held is None or null:  # `=NULL_VALUE` finds a null and nothing else; `!=NULL_VALUE` finds the rest
            return null and operator in ("=", "!=") and (held is None) == (operator == "=")
        if pattern is not None:  # Logging matches an expression against a text field and nothing else
            # Review (OpenCodeReview, 2026-12-05), not changed: Python's regex engine stays per line 123 and
            # `evals/apps/contracts/cloud-logging.md` (RE2 would be a new dependency for forms no recorded filter uses).
            return text and isinstance(held, str) and (pattern.search(held) is not None) == (operator == "=~")
        if not _converts(path, held, value):
            return False
        if operator in ("=", "!="):
            if isinstance(held, int | float) and not isinstance(held, bool):
                number = _number(value)
                return number is not None and (float(held) == number) == (operator == "=")
            same = _folded(str(held)) == _folded(value) or (path in TIMES and _same_time(str(held), value))
            return same == (operator == "=")
        return _ordered(path, held, operator, value)

    return test


def _converts(path: list[str], held: Any, value: str) -> bool:
    """Whether a value can be read as what the field holds, where that is a time, a severity or a boolean.
    Logging fails the comparison, whatever its operator, when the value does not convert."""
    if path in TIMES:  # Logging's page shows no time without a zone or with a space, so one is read as no time
        return MOMENT.fullmatch(value) is not None and instant(value) is not None
    if path == ["severity"]:
        return value.upper() in SEVERITIES
    return not isinstance(held, bool) or _folded(value) in ("true", "false")


def _reached(held: Any, path: list[str]) -> list[Any]:
    """Every value a path leads to in an entry; a list on the way is followed through each of its members."""
    if not path:
        return [held]
    if isinstance(held, list):
        return [found for member in held for found in _reached(member, path)]
    return _reached(held[path[0]], path[1:]) if isinstance(held, dict) and path[0] in held else []


def _number(value: str) -> float | None:
    """A value as a number, or None: a comparison whose conversion fails is false, `!=` included."""
    # Logging types an unquoted payload number as a double, so the value is read as a float and the number
    # an entry holds is compared as one: past 2**53 a whole number is not told from its neighbour.
    try:
        return float(value)
    except ValueError:
        return None


def _same_time(left: str, right: str) -> bool:
    """Whether two texts are one moment."""
    first, second = instant(left), instant(right)
    return first is not None and first == second


class _Reader:
    """A recursive-descent reader over one filter's text."""

    def __init__(self, text: str) -> None:
        """Start at the first character."""
        self.text, self.at = text, 0
        #: Whether the value read last stood in quotes, which makes a `*` a character to search for.
        self.quoted = False

    def fail(self) -> Unparseable:
        """The refusal for where the reader stands, worded as the recorded one is."""
        self.skip()
        found = BARE.match(self.text, self.at)
        token = found[0] if found else self.text[self.at : self.at + 1] or "<EOF>"
        return Unparseable(f"Unparseable filter: syntax error at line 1, token '{token}'")

    def skip(self) -> None:
        """Move past white space."""
        self.at = SPACE.match(self.text, self.at).end()  # type: ignore[union-attr]

    def take(self, pattern: re.Pattern[str]) -> re.Match[str] | None:
        """Read `pattern` here, past any white space, and move on; None when it is not here."""
        self.skip()
        found = pattern.match(self.text, self.at)
        if found is not None:
            self.at = found.end()
        return found

    def literal(self, text: str) -> bool:
        """Read one literal character sequence here, past any white space."""
        self.skip()
        found = self.text.startswith(text, self.at)
        self.at += len(text) if found else 0
        return found

    def word(self, *names: str) -> str | None:
        """Read one of the words `AND`, `OR`, `NOT` here, when it is one of `names`."""
        self.skip()
        found = WORD.match(self.text, self.at)
        if found is None or found[1] not in names:
            return None
        self.at = found.end()
        return found[1]

    def every(self, field: Field | None = None) -> Test:
        """Groups joined by `AND`, or by nothing at all; `AND` binds last, as Logging ranks it.
        With a `field`, what is read is a list of values for that field and operator."""
        tests = [self.either(field)]
        while True:
            if self.word("AND"):
                tests.append(self.either(field))
                continue
            self.skip()
            if self.at == len(self.text) or self.text[self.at] == ")":
                break
            tests.append(self.either(field))
        return lambda entry: all(test(entry) for test in tests)

    def either(self, field: Field | None = None) -> Test:
        """Terms joined by `OR`, which binds before `AND` and after `NOT`."""
        tests = [self.term(field)]
        while self.word("OR"):
            tests.append(self.term(field))
        return lambda entry: any(test(entry) for test in tests)

    def term(self, field: Field | None = None) -> Test:
        """A negation, a group in brackets, a comparison, or text searched for in the whole entry.
        With a `field` it is one value or bracketed list for it, where a `-` belongs to a number."""
        if self.word("NOT") or (field is None and self.literal("-")):
            inner = self.term(field)
            return lambda entry: not inner(entry)
        if field is not None:
            return self.right_side(*field)
        if self.literal("("):
            inner = self.every()
            if not self.literal(")"):
                raise self.fail()
            return inner
        start = self.at
        path = self.take(PATH)
        operator = self.take(OPERATOR) if path is not None else None
        if path is None or operator is None:
            self.at = start
            text = self.value()
            return lambda entry: _has(entry, text)
        names = [_unescaped(part[1]) if part[1] is not None else part[0] for part in SEGMENT.finditer(path[0])]
        return self.right_side(names, operator[0])

    def value(self) -> str:
        """A quoted string or a bare run of characters."""
        self.skip()
        if WORD.match(self.text, self.at):
            raise self.fail()
        quoted = self.take(STRING)
        self.quoted = quoted is not None
        if quoted is not None:
            return _unescaped(quoted[1])
        bare = self.take(BARE)
        if bare is None or SPECIAL.search(bare[0]):
            if bare is not None:
                self.at = bare.start()
            raise self.fail()
        return bare[0]

    def right_side(self, path: list[str], operator: str) -> Test:
        """One value, or a bracketed list read by the filter's own grammar with each value on the same field.
        Values side by side are joined by `AND`, as in Logging's own `textPayload:(unicorn phoenix)`."""
        if not self.literal("("):
            return self.comparison(path, operator, self.value())
        inner = self.every((path, operator))
        if not self.literal(")"):
            raise self.fail()
        return inner

    def comparison(self, path: list[str], operator: str, value: str) -> Test:
        """A comparison of the value just read, refused when a regular expression or an asterisk stands unquoted
        or the expression does not compile."""
        starred = "*" in value and (operator, value) != (":", "*")  # `:*` alone asks for presence
        if not self.quoted and (operator in ("=~", "!~") or starred):  # Logging wants these in double quotes
            raise Unparseable(f"Unparseable filter: syntax error at line 1, token '{value}'")
        try:
            return _compare(path, operator, value, bare=not self.quoted)
        except (re.error, OverflowError):  # a repetition count too large to compile
            raise Unparseable(f"Unparseable filter: syntax error at line 1, token '{value}'") from None


def compiled(text: str) -> Test:
    """A test of one entry against a filter; an empty filter passes every entry. Raises `Unparseable`."""
    reader = _Reader(text)
    reader.skip()
    if reader.at == len(text):
        return lambda entry: True
    # Review (bot, 2026-11-15), not changed: this is no cap of the fake's. The reader recurses, Python
    # stops it at the interpreter's own depth, and without this the call would end unanswered and unlogged.
    try:
        test = reader.every()
    except RecursionError:
        raise Unparseable("Unparseable filter: syntax error at line 1, token '('") from None
    reader.skip()
    if reader.at != len(text):
        raise reader.fail()
    return test
