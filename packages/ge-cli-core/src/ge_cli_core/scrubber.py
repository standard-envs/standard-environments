"""Scrub credential-shaped values from artifacts without corrupting their content."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from array import array
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from importlib.resources import files
from typing import Any, NamedTuple

try:
    from re import _constants, _parser  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - private parser may move between Pythons
    _constants = _parser = None

from ge_cli_core.linear_shapes import LinearShape, linear_shape

__all__ = [
    "MIN_CREDENTIAL_LENGTH",
    "MIN_DISTINCT_CHARACTERS",
    "SHAPES",
    "CredentialTooShort",
    "Scrubber",
    "fingerprint",
    "has_credential_shape",
    "hint",
    "hint_tail",
    "is_sensitive_key",
    "nested_secrets",
    "scrub_keyed_value",
    "scrub_structure",
    "scrub",
    "shape_label",
    "credential_shape_in",
]

#: The minimum length is shared with the API refusal message.
MIN_CREDENTIAL_LENGTH = 8

#: A second floor, on variety rather than length. `11111111` clears the length
#: check and is still a value whose substring appears in half the artifacts a
#: run produces. Eight characters of five distinct symbols is well below any
#: real token and well above anything that occurs by accident.
MIN_DISTINCT_CHARACTERS = 5

#: Keys whose JSON *value* is a secret regardless of what it looks like.
#:
#: The shape table above asks "does this look like a credential". That question
#: has no answer for an opaque token: `rt_live_9f8e...` is one vendor's
#: convention, not a standard, and a pattern loose enough to catch it would
#: redact half of every legitimate payload. But it is not shapeless -- it
#: arrives under a key that says what it is.
#:
#: This matters more than the JWT beside it. An access token expires within the
#: hour; a refresh token mints new ones until someone revokes it, so it is the
#: half worth having and the half the shape pass silently left behind.
#:
#: Bound to JSON syntax (`"key": "value"`) rather than to the bare word, so
#: prose that merely mentions `refresh_token` -- an agent reading vendor docs, a
#: rubric describing an auth flow -- survives intact. Redacting a trajectory
#: because it discusses authentication would make the artifact useless for the
#: diagnostics that are the product.
_KEY_POLICY = json.loads(
    files("ge_cli_core")
    .joinpath("sensitive-key-policy.json")
    .read_text(encoding="utf-8")
)
_SECRET_KEYS = frozenset(_KEY_POLICY["exact"])
_SECRET_KEY_SUFFIXES = tuple(_KEY_POLICY["suffixes"])
_SAFE_KEYS = frozenset(_KEY_POLICY["safe_exact"])
_KEY_NORMALIZATION_CONTRACT = (
    "decode-json-unicode-escapes;ascii-acronym-boundaries;"
    "ascii-camel-boundaries;ascii-lower;non-ascii-delimiters"
)
if _KEY_POLICY.get("key_normalization") != _KEY_NORMALIZATION_CONTRACT:
    raise RuntimeError("unsupported sensitive-key normalization contract")


#: Token shapes we recognise without being told, newest-specific first.
#:
#: This table is loaded from the same policy as the browser/extraction path.
#: Order is load-bearing: `sk-ant-...` also matches the generic `sk-...`
#: pattern, and the first match wins, so the more specific label survives.
SHAPES: tuple[tuple[str, re.Pattern[str] | LinearShape], ...] = tuple(
    # ASCII: a binary file decodes as latin-1, where a `\b` before a key would not fall
    # after a byte that reads as a letter. Review (#1320), shown invalid: `\s` in
    # the bearer shape stops taking a non-breaking space, held by 0 of 16,562 production
    # run files, and a known vendor's key after one still matches its own shape.
    (shape["name"], linear_shape(shape["name"], re.compile(shape["pattern"], re.ASCII)))
    for shape in _KEY_POLICY["shapes"]
)

_ANALYZED_FLAGS = re.ASCII | re.UNICODE | re.DOTALL | re.MULTILINE


class _Unprovable(Exception):
    """A regex AST construct the shape analyzer does not prove."""


def _analyze_node(op: Any, av: Any) -> tuple[int, int, frozenset[str] | None]:
    """Consumed length, text needed and literals of one regex AST node."""
    if op in (_constants.AT, _constants.ASSERT_NOT):
        return 0, 0, None
    if op == _constants.ASSERT and isinstance(av, tuple) and len(av) == 2:
        direction, body = av
        if direction == 1:
            _consumed, needed, _literals = _analyze_seq(body)
            return 0, needed, None
        return 0, 0, None
    if op in (_constants.ANY, _constants.IN, _constants.NOT_LITERAL):
        return 1, 1, None
    if op == _constants.BRANCH and isinstance(av, tuple) and len(av) == 2 and av[1]:
        plans = [_analyze_seq(branch) for branch in av[1]]
        consumed = min(plan[0] for plan in plans)
        needed = min(plan[1] for plan in plans)
        branch_literals: frozenset[str] = frozenset()
        for plan in plans:
            if plan[2] is None:
                return consumed, needed, None
            branch_literals |= plan[2]
        return consumed, needed, branch_literals
    if op in (
        _constants.MAX_REPEAT,
        _constants.MIN_REPEAT,
        _constants.POSSESSIVE_REPEAT,
    ):
        low, _high, body = av
        sub_consumed, sub_needed, sub_literals = _analyze_seq(body)
        if not low:
            return 0, 0, None
        return (
            low * sub_consumed,
            (low - 1) * sub_consumed + sub_needed,
            sub_literals,
        )
    if op == _constants.SUBPATTERN and isinstance(av, tuple) and len(av) == 4:
        _group, add_flags, _del_flags, body = av
        sub_consumed, sub_needed, sub_literals = _analyze_seq(body)
        blocked = add_flags & ~_ANALYZED_FLAGS
        return sub_consumed, sub_needed, None if blocked else sub_literals
    raise _Unprovable


def _analyze_seq(data: Any) -> tuple[int, int, frozenset[str] | None]:
    """Consumed length, text needed and required literals of one AST sequence."""
    consumed = 0
    needed = 0
    literals: frozenset[str] | None = None
    run: list[str] = []

    def add(length: int, span: int, candidates: frozenset[str] | None) -> None:
        """Add one planned part, keeping the longest required literal set."""
        nonlocal consumed, needed, literals
        needed = max(needed, consumed + span)
        consumed += length
        if candidates is not None and (
            literals is None or min(map(len, candidates)) > min(map(len, literals))
        ):
            literals = candidates

    for op, av in data:
        if op == _constants.LITERAL:
            run.append(chr(av))
            continue
        if run:
            literal = "".join(run)
            add(len(literal), len(literal), frozenset((literal,)))
            run.clear()
        add(*_analyze_node(op, av))
    if run:
        literal = "".join(run)
        add(len(literal), len(literal), frozenset((literal,)))
    return consumed, needed, literals


def _shape_plan(pattern: Any) -> tuple[int, tuple[str, ...] | None]:
    """Minimum text length a match needs and proved required literals for *pattern*."""
    flags = pattern.flags
    try:
        if _parser is None or _constants is None or flags & ~_ANALYZED_FLAGS:
            return 0, None
        parsed = _parser.parse(pattern.pattern, flags)
        _consumed, needed, literals = _analyze_seq(parsed)
    except (_Unprovable, re.error, ValueError, TypeError, AttributeError):
        return 0, None
    return needed, None if literals is None else tuple(sorted(literals))


_SHAPE_RULES: tuple[
    tuple[str, re.Pattern[str] | LinearShape, str, int, tuple[str, ...] | None], ...
] = tuple(
    (label, pattern, f"[redacted:{label}]", *_shape_plan(pattern))
    for label, pattern in SHAPES
)
#: The shortest text span that can hold a policy shape (20 ASCII characters now).
_SHAPE_MIN_LENGTH = min(rule[3] for rule in _SHAPE_RULES)


def _has_any_literal(text: str, literals: tuple[str, ...]) -> bool:
    """Whether any of *literals* occurs in *text*, without a generator for one."""
    if len(literals) == 1:
        return literals[0] in text
    return any(literal in text for literal in literals)


def _matching_shape(text: str, *, full: bool) -> tuple[str, Any] | None:
    """The first policy shape and match in *text*, skipping unreachable shapes."""
    if len(text) < _SHAPE_MIN_LENGTH:
        return None
    for label, pattern, _replacement, min_len, literals in _SHAPE_RULES:
        if len(text) < min_len:
            continue
        if literals is not None and not _has_any_literal(text, literals):
            continue
        match = pattern.fullmatch(text) if full else pattern.search(text)
        if match:
            return label, match
    return None


def _scrub_shapes(text: str) -> str:
    """Mask every policy shape in *text*, skipping shapes that cannot match it."""
    if len(text) < _SHAPE_MIN_LENGTH:
        return text
    for _label, pattern, replacement, min_len, literals in _SHAPE_RULES:
        if len(text) < min_len:
            continue
        if literals is not None and not _has_any_literal(text, literals):
            continue
        text = pattern.sub(replacement, text)
    return text


class CredentialTooShort(ValueError):
    """A value too short or too uniform to be scrubbed safely.

    Carries the reason as prose because it reaches a contributor who has just
    pasted something and needs to know why we would rather refuse than accept.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def has_credential_shape(value: str) -> bool:
    """Whether *value* is safe to mask by exact substring replacement.

    The question is not "is this a real credential" -- we cannot know that --
    but "would replacing every occurrence of this string in an artifact damage
    the artifact". A long, varied string occurs where it was put; a short or
    uniform one occurs everywhere.
    """
    return (
        len(value) >= MIN_CREDENTIAL_LENGTH
        and len(set(value)) >= MIN_DISTINCT_CHARACTERS
    )


#: Every code point `str.isspace` accepts. `translate` fills one buffer, where `split`
#: would build a string per fragment and cost 20 times the value's size.
_WHITESPACE = str.maketrans(
    "",
    "",
    "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0                　",
)


def without_stray_whitespace(secret: str) -> str:
    """Drop a paste's whitespace: all of it in a token, the ends of a JSON blob."""
    trimmed = secret.strip()
    return trimmed if trimmed.startswith("{") else trimmed.translate(_WHITESPACE)


def require_credential_shape(value: str) -> None:
    """Reject credentials too short or repetitive for safe artifact scrubbing."""
    if len(value) < MIN_CREDENTIAL_LENGTH:
        raise CredentialTooShort(
            f"a credential shorter than {MIN_CREDENTIAL_LENGTH} characters is "
            "refused: the artifact scrubber would replace every occurrence of "
            "it in trial logs, trajectories, and verifier output, corrupting "
            "them"
        )
    if len(set(value)) < MIN_DISTINCT_CHARACTERS:
        raise CredentialTooShort(
            f"a credential with fewer than {MIN_DISTINCT_CHARACTERS} distinct "
            "characters is refused for the same reason a short one is: the "
            "artifact scrubber cannot mask it without corrupting output "
            "that legitimately contains it"
        )


def fingerprint(secret: str, *, salt: str) -> str:
    """A salted, truncated digest -- the only durable trace of a secret.

    Salted so the stored value is not a rainbow-table lookup of a short API
    key, and truncated because its two jobs -- "is this the same credential the
    user already registered" and "which credential produced this run" -- both
    need equality, not preimage resistance at full width.

    Never reversible, never logged alongside the secret, and deliberately not
    derived from `hint`: a fingerprint that contained the visible characters
    would leak them into every place a fingerprint is safe to store.
    """
    digest = hashlib.sha256(f"{salt}\x00{secret}".encode())
    return digest.hexdigest()[:32]


def hint(secret: str) -> str:
    """The bit of a credential a human can safely see, OpenRouter-style.

    `sk-ant-…4f2a` is enough to answer "which of my three keys is this?"
    without being enough to use. A Codex `auth.json` has no meaningful prefix
    to show -- its first characters are JSON punctuation -- so it is named
    rather than excerpted, which is more useful anyway.
    """
    if secret.lstrip().startswith("{"):
        return "auth.json"
    found = _matching_shape(secret, full=False)
    if found is not None:
        token = found[1].group(0)
        return f"{token[:7]}…{token[-4:]}"
    if len(secret) <= 8:
        return "…"
    return f"{secret[:3]}…{secret[-4:]}"


def hint_tail(stored: str) -> str | None:
    """The last four characters a `hint` kept, or None when it kept none."""
    _head, mark, tail = stored.rpartition("…")
    return tail if mark and len(tail) == 4 else None


def shape_label(value: str) -> str:
    """What kind of credential *value* looks like, for the mask marker.

    Falls back to the generic label rather than raising: a vendor format we
    have not catalogued is still a credential, and refusing to name it must not
    mean refusing to mask it.
    """
    found = _matching_shape(value, full=True)
    return found[0] if found is not None else "credential"


def credential_shape_in(value: str) -> str | None:
    """The name of the credential shape *inside* `value`, or None.

    `shape_label` asks "is this whole string a token"; this asks "does this
    string contain one anywhere", which is the question an untrusted field
    needs answered. An OAuth `auth.json` is not itself token-shaped -- it is a
    JSON document -- but the JWTs inside it are, and pasting the document into
    a field is exactly how a credential ends up somewhere it should not be.

    Deliberately *not* an entropy heuristic. Shape patterns refuse
    `sk-ant-...` and pass `openai/gpt-5-mini`, a log level, and a file path;
    an entropy floor would refuse a digest, a UUID, and half the legitimate
    configuration anyone would want to set. A precise check that misses an
    unrecognised vendor format is better than a vague one that blocks ordinary
    use, because the vague one gets switched off.
    """
    found = _matching_shape(value, full=False)
    return found[0] if found is not None else None


#: A value that is already one whole mask, so it is left as it is.
_MASK = re.compile(r"\A\[redacted:[^\]]+\]\Z")


def scrub_keyed_value(key: str, value: str) -> str:
    """Mask an opaque string selected by a credential-bearing object key.

    Structured JSON ingestion sees the key and value separately, so the regex
    used for free text cannot see their relationship. This helper performs no
    substring replacement: it replaces the whole leaf, which is why it is safe
    for a value that would be dangerous as a global search term.
    """
    if value.strip() and is_sensitive_key(key) and not _MASK.match(value):
        return "[redacted:keyed-secret]"
    return value


_HEX = frozenset("0123456789abcdefABCDEF")


def _unescaped(key: str) -> str:
    """*key* with every `\\uXXXX` decoded, including escapes that decoding forms (a
    key can sit in repeatedly encoded JSON), in one linear pass."""
    if "\\u" not in key:
        return key
    out: list[str] = []
    for char in key:
        out.append(char)
        # Escapes never overlap, so decoding at the tail reaches the one result.
        while (
            len(out) >= 6
            and out[-6] == "\\"
            and out[-5] == "u"
            and all(digit in _HEX for digit in out[-4:])
        ):
            code = chr(int("".join(out[-4:]), 16))
            del out[-6:]
            out.append(code)
    return "".join(out)


def _normalized_key(key: str) -> str:
    """Apply the shared, runtime-independent ASCII key contract."""
    decoded = _unescaped(key)
    # Lookarounds, not `([A-Z]+)([A-Z][a-z])`, which retries an uppercase run at
    # every offset; the split points are the same.
    acronym_split = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", decoded)
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", acronym_split)
    ascii_lowered = re.sub(
        r"[A-Z]", lambda match: chr(ord(match.group(0)) + 32), camel_split
    )
    return re.sub(r"[^a-z0-9]+", "_", ascii_lowered).strip("_")


#: Cache bound (Code rule 12), 2026-12-29: untrusted keys can be huge, so only keys
#: of at most 64 chars are cached; 256 such keys keep a small bounded footprint.
_SENSITIVE_KEY_CACHE_SIZE = 256
_CACHED_KEY_LENGTH = 64


def _sensitive_key_value(key: str) -> bool:
    """Whether a structured value is credential material by field name."""
    normalized = _normalized_key(key)
    return normalized not in _SAFE_KEYS and (
        normalized in _SECRET_KEYS or normalized.endswith(_SECRET_KEY_SUFFIXES)
    )


@lru_cache(maxsize=_SENSITIVE_KEY_CACHE_SIZE)
def _cached_sensitive_key(key: str) -> bool:
    """Memoize *key*'s classification for keys within the cache length bound."""
    return _sensitive_key_value(key)


def is_sensitive_key(key: str) -> bool:
    """Whether a structured value is credential material by field name."""
    if len(key) > _CACHED_KEY_LENGTH:
        return _sensitive_key_value(key)
    return _cached_sensitive_key(key)


def credential_key_name(rank: int) -> str:
    """The opaque name given to the *rank*-th colliding key in one object."""
    return f"[redacted:credential-key-{rank}]"


def scrub_structure(
    value: Any,
    scrubber: Callable[[str], str],
    *,
    containing_key: str | None = None,
) -> Any:
    """Mask credentials throughout a parsed JSON-compatible value.

    Structured artifacts need key context and parsed-composite matching; a
    scrub over ``json.dumps`` cannot safely provide either. Object keys are
    scrubbed too, and collisions receive deterministic opaque names so one
    credential-shaped key cannot overwrite another during masking.
    """
    if isinstance(value, (dict, list)):
        scrub_composite = getattr(scrubber, "scrub_composite", None)
        if callable(scrub_composite):
            marker = scrub_composite(value)
            if marker is not None:
                return marker
    keyed_context = containing_key is not None and is_sensitive_key(containing_key)
    if isinstance(value, str):
        if keyed_context:
            assert containing_key is not None
            return scrub_keyed_value(containing_key, value)
        return scrubber(value)
    if isinstance(value, dict):
        prepared = [
            (
                child_key,
                child,
                scrubber(child_key) if isinstance(child_key, str) else child_key,
            )
            for child_key, child in value.items()
        ]
        groups: dict[Any, list[Any]] = {}
        for child_key, _child, safe_key in prepared:
            groups.setdefault(safe_key, []).append(child_key)
        occupied_keys = set(groups)
        collision_names: dict[tuple[Any, Any], str] = {}
        next_rank = 1
        colliding_keys = sorted(
            (
                (safe_key, raw_key)
                for safe_key, raw_keys in groups.items()
                if len(raw_keys) > 1
                for raw_key in raw_keys
            ),
            key=lambda pair: (str(pair[0]), str(pair[1])),
        )
        for safe_key, raw_key in colliding_keys:
            while True:
                candidate = credential_key_name(next_rank)
                next_rank += 1
                if candidate not in occupied_keys:
                    break
            collision_names[(safe_key, raw_key)] = candidate
            occupied_keys.add(candidate)
        scrubbed: dict[Any, Any] = {}
        for child_key, child, safe_key in prepared:
            safe_key = collision_names.get((safe_key, child_key), safe_key)
            scrubbed[safe_key] = scrub_structure(
                child,
                scrubber,
                containing_key=containing_key if keyed_context else child_key,
            )
        return scrubbed
    if isinstance(value, list):
        return [
            scrub_structure(child, scrubber, containing_key=containing_key)
            for child in value
        ]
    return value


def _preceding_backslashes(text: str, index: int) -> int:
    count = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        count += 1
        cursor -= 1
    return count


def _closing_quote(text: str, start: int, depth: int) -> int | None:
    span = depth + 1
    if span & (span - 1):
        return None
    cursor = start
    while True:
        cursor = text.find('"', cursor)
        if cursor < 0:
            return None
        backslashes = _preceding_backslashes(text, cursor)
        if backslashes >= depth and (backslashes - depth) % (2 * span) == 0:
            return cursor
        cursor += 1


class JsonPair(NamedTuple):
    """The quoted string at a quote and the value a colon pairs it with; a missing
    close is None, and an offset at the text's end is one the text has not reached."""

    depth: int
    key_close: int | None
    separator: int
    value_open: int
    value_close: int | None


def json_pair(text: str, key_open: int) -> JsonPair:
    """The key opened at *key_open* and its string value, at that quote's encoding
    depth; the keyed scrub and the window cuts both pair keys with it."""
    end = len(text)
    depth = _preceding_backslashes(text, key_open)
    key_close = _closing_quote(text, key_open + 1, depth)
    if key_close is None:
        return JsonPair(depth, None, end, end, None)
    separator = key_close + 1
    while separator < end and text[separator].isspace():
        separator += 1
    value_open = separator + 1
    while value_open < end and text[value_open].isspace():
        value_open += 1
    value_open += depth
    value_close = None
    pairs = separator < end and text[separator] == ":" and value_open < end
    if pairs and text[value_open] == '"':
        value_close = _closing_quote(text, value_open + 1, depth)
    return JsonPair(depth, key_close, separator, value_open, value_close)


def _scrub_keyed_json_strings(text: str) -> str:
    """Mask JSON string values in one bounded scan, including encoded JSON.

    Delimiters at each JSON encoding depth have the same number of immediately
    preceding backslashes. Pairing on that depth avoids the ambiguous nested
    regex that became quadratic on backslash-heavy logs.
    """
    if '"' not in text or ":" not in text:
        return text
    out: list[str] = []
    copied = 0
    cursor = 0
    while True:
        key_open = text.find('"', cursor)
        if key_open < 0:
            break
        pair = json_pair(text, key_open)
        depth, key_close, value_open, value_close = (
            pair.depth,
            pair.key_close,
            pair.value_open,
            pair.value_close,
        )
        if key_close is None or value_close is None:
            # Not a whole key and string value, or a quote after a noncanonical escape
            # run; skip it without abandoning later valid keyed JSON in the same line.
            cursor = key_open + 1
            continue
        value_end = value_close - depth
        key = text[key_open + 1 : key_close - depth]
        value = text[value_open + 1 : value_end]
        if value.strip() and is_sensitive_key(key) and not _MASK.match(value):
            out.extend((text[copied : value_open + 1], "[redacted:keyed-secret]"))
            copied = value_end
            cursor = value_close + 1
        elif '\\"' in value:
            # An innocuous key can carry a JSON document as its string value,
            # and that document has its own keys. Resume inside the value so
            # the deeper encoding level is paired rather than skipped.
            cursor = value_open + 1
        else:
            cursor = value_close + 1
    out.append(text[copied:])
    return "".join(out)


#: A JSON unicode escape as `json.dumps` writes it, in lowercase hex.
_UNICODE_ESCAPE = re.compile(r"\\u[0-9a-f]{4}")


def _upper_hex(escape: re.Match[str]) -> str:
    """The same `\\uXXXX` escape with its hex digits in uppercase."""
    return escape[0][:2] + escape[0][2:].upper()


def _encoded_secret_forms(
    secret: str, *, max_length: int, max_depth: int | None = None
) -> tuple[str, ...]:
    """Raw and repeatedly JSON-encoded forms within the bounds, longest first, and a
    sign-in file's base64 copy.

    Agent/shell adapters commonly add one encoding layer and Harbor adds
    another. Matching only the raw credential leaves a composite auth.json
    invisible behind backslashes; generating bounded representations retains
    exact-before-shape semantics without attempting to interpret arbitrary
    artifact prose.
    """
    forms: set[str] = set()
    layer = {secret} if len(secret) <= max_length else set()
    depth = 0
    while layer:
        forms |= layer
        if depth == max_depth:
            break
        depth += 1
        # Each layer escapes the contents and leaves the quotes around them in the
        # text, so a JSON string masked whole is still a JSON string at every depth.
        layer = {
            escaped
            for form in layer
            # A writer may keep a non-ASCII character or spell it `\uXXXX`.
            for ascii_only in (False, True)
            if (escaped := json.dumps(form, ensure_ascii=ascii_only)[1:-1]) != form
            and len(escaped) <= max_length
        } - forms
        # Review (PR 1899), shown invalid: only the all-lowercase and all-uppercase hex
        # spellings of a `\\uXXXX` escape are forms. An encoder writes every escape in
        # one case, so a per-digit mix is in no file an encoder wrote, and text
        # re-spelled on purpose is outside what exact matching can see.
        layer |= {_UNICODE_ESCAPE.sub(_upper_hex, form) for form in layer} - forms
    # `env_for` hands a run a sign-in file in base64 too; that copy has no JSON escapes.
    if _json_container_text(secret):
        copy = base64.b64encode(secret.encode("utf-8", "surrogatepass")).decode()
        if len(copy) <= max_length:
            forms.add(copy)
    # A binary file is scrubbed as its bytes read in latin-1, where a non-ASCII key's
    # UTF-8 bytes are other characters; that reading of each form is a form too.
    forms |= {
        binary
        for form in forms
        if not form.isascii()
        and len(binary := form.encode("utf-8", "surrogatepass").decode("latin-1"))
        <= max_length
    }
    return tuple(sorted(forms, key=len, reverse=True))


def _holdable_depth(text: str) -> int:
    """The most JSON encodings a form whole in *text* can have, from the text's longest
    run of backslashes: a form encoded d times holds a run of 2^(d-1) or more."""
    # Review (PR 1899), shown invalid: the run is read from the whole window, not the
    # text at a cut. The scrub of that window must match a deep form anywhere in it, so
    # it builds these forms whatever `straddle` reads, and both share one cached set.
    run = 1
    while "\\" * run in text:
        run *= 2
    # Each encoding doubles every backslash, and the first writes one: `run` is the
    # first power of two the text's longest run falls short of.
    return run.bit_length() - 1


#: The leading characters of a form that `_split_start` searches a window for.
_FORM_SEED_CHARS = 32


def _head_overlap(text: str, first: int, form: str) -> int:
    """How many of *text*'s last characters, from *first* on, are the head of *form*:
    one pass over both (a Knuth-Morris-Pratt table), however often a prefix repeats."""
    size = min(len(form), len(text) - first)
    # Four bytes an entry: a list of numbers is ten times that on a megabyte-long form.
    table = array("I", [0]) * size
    matched = 0
    for index in range(1, size):
        while matched and form[index] != form[matched]:
            matched = table[matched - 1]
        if form[index] == form[matched]:
            matched += 1
        table[index] = matched
    matched = 0
    for index in range(first, len(text)):
        while matched and (matched == size or form[matched] != text[index]):
            matched = table[matched - 1]
        if form[matched] == text[index]:
            matched += 1
    return matched


def _split_start(text: str, cut: int, form: str) -> int | None:
    """Where *form* starts before *cut* and runs past it, whole or cut short by the end
    of *text*; None when it does neither. One search per form, not one per offset."""
    first = max(0, cut - len(form) + 1)
    whole = text.find(form, first, cut - 1 + len(form))
    if whole >= 0:
        return whole
    # Cut short: the text ends inside the form, so its tail is the form's head.
    first = max(first, len(text) - len(form) + 1)
    seed = form[:_FORM_SEED_CHARS]
    start = text.find(seed, first, cut - 1 + len(seed))
    if start >= 0:
        # The usual split is where the opening first appears; a miss there means the
        # window repeats the opening, which one pass over the table settles.
        if not form.startswith(text[start:]):
            start = len(text) - _head_overlap(text, first, form)
        return start if start < cut else None
    # A tail shorter than the seed is compared whole.
    for start in range(max(first, len(text) - len(seed) + 1), cut):
        if form.startswith(text[start:]):
            return start
    return None


def _json_container_text(secret: str) -> bool:
    """Whether *secret* is the text of a JSON object or array with a quote in it, which
    no JSON string holds unescaped."""
    if secret.lstrip()[:1] not in ("{", "[") or '"' not in secret:
        return False
    try:
        return isinstance(json.loads(secret), (dict, list))
    except (json.JSONDecodeError, RecursionError):
        return False


def _mask_json_text(text: str, secret: str, marker: str) -> str:
    """Replace each copy of *secret*, a JSON object's or array's own text: by a JSON
    string where it stands as a member or element, so the document still parses."""
    parts: list[str] = []
    end = 0
    while (start := text.find(secret, end)) >= 0:
        at = start
        while at and text[at - 1].isspace():
            at -= 1
        previous = text[at - 1 : at]
        name_end = at - 2
        while name_end >= 0 and text[name_end].isspace():
            name_end -= 1
        member = previous == ":" and name_end >= 0 and text[name_end] == '"'
        after = start + len(secret)
        while after < len(text) and text[after].isspace():
            after += 1
        # A streamed window can open on the secret, so what follows it is checked too.
        value = (
            member
            or previous in ("[", ",")
            or text[after : after + 1] in (",", "}", "]")
        )
        # Review (PR 1899), shown invalid: text that is only the secret keeps the bare
        # marker. Nothing there tells a JSON document from a line of text that is the
        # key, and no other content is left to keep parseable.
        parts += (text[end:start], f'"{marker}"' if value else marker)
        end = start + len(secret)
    return "".join((*parts, text[end:]))


# Review finding shown invalid: a switch point keeps its measurement date and timings
# beside it, as a cap does under Code rule 12; Git does not tell a reader why 1,000.
# Measured 2026-11-23 on 256 KiB, one key length: 800 forms took 28.5 ms plain and
# 30.7 ms keyed, 1,000 took 35.5 against 32.4, so the keyed scan runs above 1,000.
_PREFILTER_FORMS = 1_000
# A form is keyed by this many of its leading characters.
# Review finding shown invalid: this limits no output, as every keyed form is masked
# in full. Measured 2026-11-23, 256 KiB, 17,500 forms: 4 to 64 took 39 to 49 ms.
_GRAM_CHARS = 16


def _key_size(form: str) -> int:
    """How many leading characters of *form* key it."""
    return min(len(form), _GRAM_CHARS)


# Review finding shown invalid: no file-length rule exists in CLAUDE.md, ruff or the
# pre-push checks, and the five longest ge-core modules run 2,078 to 5,163 lines;
# moving this unit out of a 994-line module is a refactor outside this change.
def _forms_in(text: str, forms: list[str]) -> set[str]:
    """The *forms* whose first `_GRAM_CHARS` characters, or all of a shorter form, occur
    in *text*, one scan per key length; every form *text* holds is among them."""
    keyed: dict[int, dict[str, list[str]]] = {}
    for form in set(forms):
        size = _key_size(form)
        keyed.setdefault(size, {}).setdefault(form[:size], []).append(form)
    held: set[str] = set()
    for size, by_key in keyed.items():
        grams = map(
            text.__getitem__,
            map(slice, range(len(text) - size + 1), range(size, len(text) + 1)),
        )
        # A prefix many forms share is added once, not at each place the text holds it.
        for gram in set(filter(by_key.__contains__, grams)):
            held.update(by_key[gram])
    return held


def _mask_exact_forms(text: str, forms: list[tuple[str, str, bool]]) -> str:
    """*text* with each (form, marker, is JSON text) masked, longest form first; with
    many forms, only the forms whose first characters occur in it are tried."""
    # Review finding shown invalid: `scrub` and `Scrubber` both call this; the one form
    # the prefilter skips (a secret holding `[redacted:`) is named in run-submission.md.
    # Review finding shown invalid: the index adds 2.3 ms to a 39.6 ms scrub of a
    # 60-character field at 17,500 secrets (2026-11-23); `Scrubber` rebuilds its form
    # list on each call (33.9 ms), so a length gate would save under 6 percent.
    # Review finding shown invalid: a JWT's marker is written by the shape pass after
    # this one on both paths, so no form meets it; both give the same output.
    # Review finding shown invalid: a form found only in marker text hides nothing, as
    # `shape_label` fixes the label and anyone may read it; the plain loop printed
    # `[[redacted:credential]]` there and the prefilter prints `[redacted:credential]`.
    if len(forms) > _PREFILTER_FORMS * len({_key_size(form) for form, _, _ in forms}):
        held = _forms_in(text, [form for form, _, _ in forms])
        forms = [item for item in forms if item[0] in held]
    for form, marker, json_text in sorted(
        forms, key=lambda item: len(item[0]), reverse=True
    ):
        if json_text:
            text = _mask_json_text(text, form, marker)
        else:
            text = text.replace(form, marker)
    return text


def _canonical_json(value: Any) -> str:
    """Canonical JSON with booleans kept distinct from numeric 0/1.

    Python's container equality treats ``True == 1`` and ``False == 0``.
    Credential matching must use JSON's type system instead, while retaining
    object-order independence and JavaScript's single numeric type.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return f"[{','.join(_canonical_json(child) for child in value)}]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        fields = sorted(value.items())
        return (
            "{"
            + ",".join(
                f"{json.dumps(key, ensure_ascii=False)}:{_canonical_json(child)}"
                for key, child in fields
            )
            + "}"
        )
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def canonical_json_length(value: Any) -> int:
    """The length of *value*'s canonical JSON, the text `Scrubber.scrub_composite`
    compares; ``ValueError`` or ``TypeError`` where it has none."""
    if isinstance(value, str):
        length = 2
        for character in value:
            if character in '"\\\b\f\n\r\t':
                length += 2
            elif ord(character) < 0x20:
                length += 6
            else:
                length += 1
        return length
    return len(_canonical_json(value))


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask credentials in *text*: registered values first, then shapes.

    **The order is the whole correctness of this function, and getting it
    backwards is a real leak rather than a stylistic point.** Shape patterns
    rewrite the text; a *composite* secret -- a Codex `auth.json`, which is a
    JSON document containing two JWTs -- stops matching its own registered
    value the moment those JWTs are masked. Masking by shape first therefore
    redacted the two tokens and left the refresh token, the account id, and the
    surrounding structure verbatim, which is most of what leaks.

    So exact values go first, labelled by what they look like (`shape_label`)
    so specificity is not lost by running early, and the shape pass then
    catches everything nobody registered -- an agent echoing its own
    environment leaks a token the vault has never seen.

    A secret that fails `has_credential_shape` is skipped rather than raising:
    this runs over artifacts in the ingest path, and a store that has somehow
    acquired a bad value must degrade to "not masked" rather than to "artifact
    lost". Longest first, so a secret that contains another (an `auth.json`
    holding an access token registered separately) is masked as the whole
    document rather than being shredded into fragments around it.
    """
    masked = text
    exact_forms: list[tuple[str, str, bool]] = []
    depth: int | None = None
    for secret in set(secrets):
        if not has_credential_shape(secret):
            continue
        if depth is None:
            depth = _holdable_depth(text)
        json_text = _json_container_text(secret)
        exact_forms.extend(
            (form, f"[redacted:{shape_label(secret)}]", json_text and form == secret)
            for form in _encoded_secret_forms(
                secret, max_length=len(text), max_depth=depth
            )
        )
    masked = _mask_exact_forms(masked, exact_forms)
    masked = _scrub_shapes(masked)
    # Keyed values last: they are the fallback for what neither an exact value
    # nor a shape could catch. Running after the shape pass is deliberate -- a
    # JWT under `"access_token"` is better labelled `oauth-jwt` than
    # `keyed-access-token`, and by the time we get here it already is.
    masked = _scrub_keyed_json_strings(masked)
    return masked


def nested_secrets(material: str) -> list[str]:
    """The credential-shaped strings held directly as the value, or a list item, of a
    sensitive or token-named key in JSON *material*; none for unreadable JSON."""
    try:
        parsed = json.loads(material)
    except (ValueError, RecursionError):
        return []
    found: list[str] = []
    pending: list[tuple[str | None, object]] = [(None, parsed)]
    while pending:
        key, value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.items())
        elif isinstance(value, list):
            pending.extend((key, item) for item in value)
        elif (
            isinstance(value, str)
            and key
            and (
                is_sensitive_key(key)
                or ("token" in key.lower() and _normalized_key(key) not in _SAFE_KEYS)
            )
            and has_credential_shape(value)
        ):
            found.append(value)
    return found


def scrub_materials(spec: Any) -> list[str]:
    """Every value a job spec or VM secret payload carries that clears the scrubber's
    length and variety floor (matching `live_secrets` / `Scrubber.register`)."""
    materials: list[str] = []
    for credential in (
        getattr(spec, "credential", None),
        getattr(spec, "judge_credential", None),
    ):
        env = getattr(credential, "env", None)
        if isinstance(env, dict):
            for value in env.values():
                if has_credential_shape(value):
                    materials.append(value)
                    materials.extend(nested_secrets(value))
    for runtime in (
        getattr(spec, "gateway_runtime", None),
        getattr(spec, "judge_gateway_runtime", None),
    ):
        key = getattr(runtime, "key", None)
        if isinstance(key, str) and has_credential_shape(key):
            materials.append(key)
    litellm_key = getattr(spec, "litellm_key", None)
    if isinstance(litellm_key, str) and has_credential_shape(litellm_key):
        materials.append(litellm_key)
    task_secrets = getattr(spec, "task_secrets", None)
    if isinstance(task_secrets, Mapping):
        for value in task_secrets.values():
            if isinstance(value, str) and has_credential_shape(value):
                materials.append(value)
                materials.extend(nested_secrets(value))
    roles = getattr(spec, "team_roles", None)
    if roles is not None:
        for seat in roles.seats.values():
            materials.extend(scrub_materials(seat))
        return list(dict.fromkeys(materials))
    return materials


class Scrubber:
    """A reusable scrubber over a fixed set of registered secrets.

    Held for the lifetime of an ingest pass rather than rebuilt per artifact:
    a run produces a trajectory, a log, and one verifier output per criterion,
    and they all have to be masked against the same credentials or the leak
    moves to whichever one was missed.
    """

    __slots__ = (
        "_composites",
        "_form_bounds",
        "_forms",
        "_json_texts",
        "_markers",
        "_secrets",
    )

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: dict[str, None] = {}
        self._composites: list[tuple[str, str]] = []
        self._json_texts: set[str] = set()
        self._forms: dict[str, tuple[str, ...]] = {}
        self._markers: dict[str, str] = {}
        self._form_bounds: dict[str, list[tuple[int, int]]] = {}
        for secret in secrets:
            self.register(secret)

    @classmethod
    def combine(cls, scrubbers: Iterable[Scrubber]) -> Scrubber:
        """Rebuild a canonical union with exact matches before every shape pass."""
        return cls(secret for scrubber in scrubbers for secret in scrubber._secrets)

    def register(self, secret: str) -> None:
        """Add a secret, refusing anything unsafe to mask."""
        require_credential_shape(secret)
        if secret not in self._secrets:
            self._secrets[secret] = None
            marker = f"[redacted:{shape_label(secret)}]"
            self._markers[secret] = marker
            self._forms.pop(secret, None)
            self._form_bounds.pop(secret, None)
            if _json_container_text(secret):
                self._json_texts.add(secret)
            try:
                parsed = json.loads(secret)
            except (json.JSONDecodeError, RecursionError):
                return
            if not isinstance(parsed, (dict, list)):
                return
            try:
                canonical = _canonical_json(parsed)
            except (TypeError, ValueError, RecursionError):
                # `json.loads` accepts `NaN`/`Infinity`, which have no
                # canonical form. Registration still masks the secret by its
                # exact text; only the parsed-object match is unavailable.
                return
            self._composites.append((canonical, marker))

    def _known_forms(self, secret: str, limit: int, depth: int) -> tuple[str, ...]:
        """*secret*'s encoded forms, at least those up to *limit* long and encoded
        *depth* times: each text adds the forms its own length and depth allow."""
        # Review (pre-push), shown invalid: a deeper window rebuilds the shallower
        # layers too. Fourteen rebuilds of a 4 KiB key, one per depth, take 7.4 ms.
        built = self._form_bounds.setdefault(secret, [])
        if not any(limit <= length and depth <= deep for length, deep in built):
            forms = _encoded_secret_forms(secret, max_length=limit, max_depth=depth)
            kept = {*self._forms.get(secret, ()), *forms}
            self._forms[secret] = tuple(sorted(kept, key=len, reverse=True))
            # A bound this one covers is dropped: the list holds one at most per depth.
            built[:] = [b for b in built if b[0] > limit or b[1] > depth]
            built.append((limit, depth))
        return self._forms[secret]

    def _depth(self, text: str) -> int:
        """The encoding depth to build forms to for *text*: one past any form whole in
        it, as a cut can leave part of a backslash run; no probe with no secret."""
        return _holdable_depth(text) + 1 if self._secrets else 0

    def __call__(self, text: str) -> str:
        masked = text
        exact_forms: list[tuple[str, str, bool]] = []
        # Review (pre-push), shown invalid: the extra level and the probe's repeat in
        # `straddle` stay. On a 16 MiB window the scrub takes 727 ms with the level and
        # 729 without, the probe 0.5 to 12 ms, and one set shared by the calls saves a
        # second 20 M character build on a megabyte backslash run.
        depth = self._depth(text)
        for secret in self._secrets:
            marker = self._markers[secret]
            json_text = secret in self._json_texts
            exact_forms.extend(
                (form, marker, json_text and form == secret)
                for form in self._known_forms(secret, len(text), depth)
                if len(form) <= len(text)
            )
        masked = _mask_exact_forms(masked, exact_forms)
        masked = _scrub_shapes(masked)
        return _scrub_keyed_json_strings(masked)

    def straddle(self, text: str, cut: int) -> int | None:
        """Where the earliest registered secret that *cut* would split starts, so a
        windowed scrub can cut before it; None when no secret spans *cut*."""
        # Review (PR 1899), shown invalid: a form longer than the window and the secret
        # is not held back. A streamed window is 1 MiB or more (`FLUSH_CHARS`), so that
        # takes a megabyte-long form: 16 nested JSON encodings of a 4 KiB key file.
        starts = []
        # A cut can leave only a form's first backslashes in the window, and a form
        # deeper than `_depth` gives starts like one within it.
        depth = self._depth(text)
        for secret in self._secrets:
            # Up to the secret's own length too: a short window holds a form's start.
            limit = max(len(secret), len(text))
            for form in self._known_forms(secret, limit, depth):
                start = _split_start(text, cut, form)
                if start is not None:
                    starts.append(start)
        return min(starts, default=None)

    def cut_head(self, text: str) -> int:
        """How much of *text*'s start is the end of a registered secret whose start
        was cut off before it; 0 when it opens on none. A tail window drops that end."""
        backwards = text[::-1]
        starts = []
        # The window can open inside a form's backslash run, or on the letter after it,
        # and then ends like a form within `_depth`.
        depth = self._depth(text)
        for secret in self._secrets:
            # Review (PR 1899), shown invalid: a form longer than the 4 MiB preview is
            # not built, as that is a 4 KiB key file JSON-encoded 18 times over.
            limit = max(len(text), len(secret))
            for form in self._known_forms(secret, limit, depth):
                start = _split_start(backwards, len(text), form[::-1])
                if start is not None:
                    starts.append(start)
        return len(text) - min(starts, default=len(text))

    def scrub_composite(self, value: Any) -> str | None:
        """Mask a parsed object/list equal to a registered JSON credential.

        Ingest walks JSON before storage, so an auth.json may already be a
        dictionary rather than a string. Exact matching must happen before
        recursing into its JWT fields for the same reason it does in `scrub`.
        """
        if not self._composites or not isinstance(value, (dict, list)):
            # Ingest walks every node of a payload, so canonicalising before
            # knowing there is anything to compare against is the common case.
            return None
        try:
            canonical = _canonical_json(value)
        except (TypeError, ValueError, RecursionError):
            # Nested past the stack is no credential: each was canonicalised when saved.
            return None
        for registered, marker in self._composites:
            if registered == canonical:
                return marker
        return None

    def composite_lengths(self) -> frozenset[int]:
        """Each registered JSON credential's canonical length in characters: a streamed
        reader holds at most the longest and tests only a container of one of them."""
        return frozenset(len(canonical) for canonical, _ in self._composites)

    def __len__(self) -> int:
        return len(self._secrets)
