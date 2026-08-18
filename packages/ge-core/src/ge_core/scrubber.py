"""Shape-based credential scrubbing for captured artifacts (SPEC 8.4j).

**The failure this exists to prevent is documented, not hypothetical.** Harbor's
own scrubber string-replaces sensitive values everywhere they appear, so a
credential whose value is `"1"` rewrites every digit `1` in every trial log,
trajectory, and verifier output the run produced. The artifacts still parse.
They are simply wrong, in a way nobody notices until someone reads a reward
value that used to be `0.15` and is now `0.<redacted>5`.

There are two halves to the fix and both are necessary:

1. **Refuse the credential.** A value under `MIN_CREDENTIAL_LENGTH` characters,
   or one with too few distinct characters to be a token, is rejected at
   *registration* -- the only point at which refusing costs the user a retype
   rather than costing us a corpus. `register_secret` raises; the API turns
   that into a 422 that names the scrubber.
2. **Key on shape, not on substring.** Known provider prefixes and JWT
   structure are matched as *patterns*, so a token appearing in an artifact is
   masked whether or not anyone registered it -- an agent that prints its own
   environment leaks a credential the vault has never seen. Registered secrets
   are additionally masked by exact value, which is safe precisely because
   step 1 guarantees they have credential shape.

The mask is a marker rather than a blank so a reader can tell the difference
between "this field was empty" and "this field held a credential", and so the
kind survives for debugging: `[redacted:anthropic-api-key]` is diagnosable,
`****` is not.

Nothing here logs, echoes, or returns a secret. `fingerprint` and `hint` are
the only functions that take one and produce something safe to store, and both
are one-way.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from importlib.resources import files
from typing import Any

__all__ = [
    "MIN_CREDENTIAL_LENGTH",
    "MIN_DISTINCT_CHARACTERS",
    "SHAPES",
    "CredentialTooShort",
    "Scrubber",
    "fingerprint",
    "has_credential_shape",
    "hint",
    "is_sensitive_key",
    "scrub_keyed_value",
    "scrub",
    "shape_label",
    "credential_shape_in",
]

#: The floor SPEC 8.4j asks for ("must refuse to register a credential value
#: under ~8 characters"). Stated as a constant because the API's 422 message
#: quotes it and a second copy of the number would drift out of the message
#: before it drifted out of the check.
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
    files("ge_core").joinpath("sensitive-key-policy.json").read_text(encoding="utf-8")
)
_SECRET_KEYS = frozenset(_KEY_POLICY["exact"])
_SECRET_KEY_SUFFIXES = tuple(_KEY_POLICY["suffixes"])
_KEY_NORMALIZATION_CONTRACT = (
    "decode-json-unicode-escapes;ascii-lower;non-ascii-delimiters"
)
if _KEY_POLICY.get("key_normalization") != _KEY_NORMALIZATION_CONTRACT:
    raise RuntimeError("unsupported sensitive-key normalization contract")

#: Token shapes we recognise without being told, newest-specific first.
#:
#: This table is loaded from the same policy as the browser/extraction path.
#: Order is load-bearing: `sk-ant-...` also matches the generic `sk-...`
#: pattern, and the first match wins, so the more specific label survives.
SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (shape["name"], re.compile(shape["pattern"])) for shape in _KEY_POLICY["shapes"]
)

# Match a JSON-shaped string value broadly, then consult the shared policy in
# the replacement callback. This keeps Python and JavaScript on one key list
# without turning ordinary prose that mentions `password` into a redaction.
KEY_SHAPE = re.compile(
    r'((?:\\*")((?:[^"\\]|\\+u[0-9a-fA-F]{4})+)(?:\\*")\s*:\s*(?:\\*"))'
    r'(?!\[redacted:)([^"\\]*)((?:\\*"))',
    re.IGNORECASE,
)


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


def require_credential_shape(value: str) -> None:
    """Raise `CredentialTooShort` unless *value* is safe to scrub.

    Called at registration. This is the enforcement point SPEC 8.4j names, and
    it lives here rather than in the API layer so the CLI import path cannot
    take a different view of the same question.
    """
    if len(value) < MIN_CREDENTIAL_LENGTH:
        raise CredentialTooShort(
            f"a credential shorter than {MIN_CREDENTIAL_LENGTH} characters is "
            "refused: the artifact scrubber would replace every occurrence of "
            "it in trial logs, trajectories, and verifier output, corrupting "
            "them (SPEC 8.4j)"
        )
    if len(set(value)) < MIN_DISTINCT_CHARACTERS:
        raise CredentialTooShort(
            f"a credential with fewer than {MIN_DISTINCT_CHARACTERS} distinct "
            "characters is refused for the same reason a short one is: the "
            "artifact scrubber cannot mask it without corrupting output "
            "that legitimately contains it (SPEC 8.4j)"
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
    for _label, pattern in SHAPES:
        match = pattern.search(secret)
        if match:
            token = match.group(0)
            return f"{token[:7]}…{token[-4:]}"
    if len(secret) <= 8:
        return "…"
    return f"{secret[:3]}…{secret[-4:]}"


def shape_label(value: str) -> str:
    """What kind of credential *value* looks like, for the mask marker.

    Falls back to the generic label rather than raising: a vendor format we
    have not catalogued is still a credential, and refusing to name it must not
    mean refusing to mask it.
    """
    for label, pattern in SHAPES:
        if pattern.fullmatch(value):
            return label
    return "credential"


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
    for label, pattern in SHAPES:
        if pattern.search(value):
            return label
    return None


def scrub_keyed_value(key: str, value: str) -> str:
    """Mask an opaque string selected by a credential-bearing object key.

    Structured JSON ingestion sees the key and value separately, so the regex
    used for free text cannot see their relationship. This helper performs no
    substring replacement: it replaces the whole leaf, which is why it is safe
    for a value that would be dangerous as a global search term.
    """
    if is_sensitive_key(key) and not re.fullmatch(r"\[redacted:[^\]]+\]", value):
        label = _normalized_key(key).replace("_", "-")
        return f"[redacted:keyed-{label}]"
    return value


_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _normalized_key(key: str) -> str:
    """Apply the shared, runtime-independent ASCII key contract."""
    decoded = key
    # A key can itself be embedded in repeatedly encoded JSON. Every pass must
    # consume an escape, so this deterministic bound terminates without a
    # recursion/expansion hazard.
    for _ in range(len(key) + 1):
        updated = _UNICODE_ESCAPE.sub(
            lambda match: chr(int(match.group(1), 16)), decoded
        )
        if updated == decoded:
            break
        decoded = updated
    ascii_lowered = re.sub(
        r"[A-Z]", lambda match: chr(ord(match.group(0)) + 32), decoded
    )
    return re.sub(r"[^a-z0-9]+", "_", ascii_lowered).strip("_")


def is_sensitive_key(key: str) -> bool:
    """Whether a structured value is credential material by field name."""
    normalized = _normalized_key(key)
    return normalized in _SECRET_KEYS or normalized.endswith(_SECRET_KEY_SUFFIXES)


def _scrub_keyed_match(match: re.Match[str]) -> str:
    key = match.group(2)
    if not is_sensitive_key(key):
        return match.group(0)
    label = _normalized_key(key).replace("_", "-")
    return f"{match.group(1)}[redacted:keyed-{label}]{match.group(4)}"


def _encoded_secret_forms(secret: str, *, max_length: int) -> tuple[str, ...]:
    """Raw and repeatedly JSON-encoded representations, longest first.

    Agent/shell adapters commonly add one encoding layer and Harbor adds
    another. Matching only the raw credential leaves a composite auth.json
    invisible behind backslashes; generating bounded representations retains
    exact-before-shape semantics without attempting to interpret arbitrary
    artifact prose.
    """
    forms = {secret} if len(secret) <= max_length else set()
    encoded = secret
    while True:
        encoded = json.dumps(encoded, ensure_ascii=False)
        # Shell-escaped JSON usually carries the encoded contents without the
        # outer JSON string quotes.
        shell_encoded = (
            encoded[1:-1]
            if encoded.startswith('"') and encoded.endswith('"')
            else encoded
        )
        if len(shell_encoded) > max_length:
            break
        forms.add(shell_encoded)
        if len(encoded) <= max_length:
            forms.add(encoded)
    return tuple(sorted(forms, key=len, reverse=True))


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
    exact_forms: list[tuple[str, str]] = []
    for secret in set(secrets):
        if not has_credential_shape(secret):
            continue
        exact_forms.extend(
            (form, f"[redacted:{shape_label(secret)}]")
            for form in _encoded_secret_forms(secret, max_length=len(text))
        )
    ordered_forms = sorted(exact_forms, key=lambda item: len(item[0]), reverse=True)
    for form, marker in ordered_forms:
        masked = masked.replace(form, marker)
    for label, pattern in SHAPES:
        masked = pattern.sub(f"[redacted:{label}]", masked)
    # Keyed values last: they are the fallback for what neither an exact value
    # nor a shape could catch. Running after the shape pass is deliberate -- a
    # JWT under `"access_token"` is better labelled `oauth-jwt` than
    # `keyed-access-token`, and by the time we get here it already is.
    masked = KEY_SHAPE.sub(_scrub_keyed_match, masked)
    return masked


class Scrubber:
    """A reusable scrubber over a fixed set of registered secrets.

    Held for the lifetime of an ingest pass rather than rebuilt per artifact:
    a run produces a trajectory, a log, and one verifier output per criterion,
    and they all have to be masked against the same credentials or the leak
    moves to whichever one was missed.
    """

    __slots__ = ("_composites", "_secrets")

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: list[str] = []
        self._composites: list[tuple[str, str]] = []
        for secret in secrets:
            self.register(secret)

    def register(self, secret: str) -> None:
        """Add a secret, refusing anything unsafe to mask."""
        require_credential_shape(secret)
        if secret not in self._secrets:
            self._secrets.append(secret)
            try:
                parsed = json.loads(secret)
            except json.JSONDecodeError:
                return
            if isinstance(parsed, (dict, list)):
                self._composites.append(
                    (_canonical_json(parsed), f"[redacted:{shape_label(secret)}]")
                )

    def __call__(self, text: str) -> str:
        return scrub(text, self._secrets)

    def scrub_composite(self, value: Any) -> str | None:
        """Mask a parsed object/list equal to a registered JSON credential.

        Ingest walks JSON before storage, so an auth.json may already be a
        dictionary rather than a string. Exact matching must happen before
        recursing into its JWT fields for the same reason it does in `scrub`.
        """
        if not isinstance(value, (dict, list)):
            return None
        try:
            canonical = _canonical_json(value)
        except (TypeError, ValueError):
            return None
        for registered, marker in self._composites:
            if registered == canonical:
                return marker
        return None

    def __len__(self) -> int:
        return len(self._secrets)
