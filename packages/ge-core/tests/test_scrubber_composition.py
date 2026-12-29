"""Public scrubber composition preserves the canonical union's credential policy."""

import json
import re
import time
import tracemalloc

import pytest
from secret_scan_support import BLOB_TOKENS, grows_linearly

from ge_cli_core import scrubber
from ge_cli_core.scrubber import Scrubber, nested_secrets, scrub, scrub_structure
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for


def test_canonical_json_length_counts_strings_without_serializing(monkeypatch):
    """Escaped control characters and Unicode keep their canonical JSON lengths."""
    value = 'quote" slash\\ backspace\b formfeed\f newline\n return\r tab\t nul\x00 é'
    expected = len(json.dumps(value, ensure_ascii=False))
    dumps = json.dumps

    def reject_string(value, *args, **kwargs):
        """Ensure counting a string never creates the serialized copy."""
        if isinstance(value, str):
            raise AssertionError("canonical length serialized a string")
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(scrubber.json, "dumps", reject_string)

    assert scrubber.canonical_json_length(value) == expected


def _materials():
    """Overlap provider shapes with opaque leaves inside one composite auth.json."""
    shaped = "sk-proj-" + "A7b8C9d0E1f2G3h4" * 4
    opaque = "fixtureIndependentOpaque-Q8w7E6r5T4y3U2"
    auth = json.dumps(
        {
            "tokens": {"access_token": shaped, "refresh_token": opaque},
            "account_id": "fixture-account-private",
        }
    )
    return shaped, opaque, auth


@pytest.mark.parametrize("reverse", [False, True])
def test_combined_scrubbers_preserve_composite_exact_before_shape(reverse):
    """A foreign shape pass cannot shred another context's registered composite."""
    shaped, opaque, auth = _materials()
    members = [Scrubber([shaped]), Scrubber([auth, opaque])]
    if reverse:
        members.reverse()
    combined = Scrubber.combine(members)
    canonical = Scrubber([shaped, auth, opaque])
    text = "auth=" + auth + "; independent=" + opaque
    assert combined(text) == canonical(text)
    assert "fixture-account-private" not in combined(text)
    assert opaque not in combined(text) and shaped not in combined(text)
    document = {"copied_auth": json.loads(auth), "explanation": opaque}
    assert scrub_structure(document, combined) == scrub_structure(document, canonical)


def test_combination_deduplicates_and_is_independent_of_input_order():
    """Repeated contributors produce the same canonical mask and registered union."""
    shaped, opaque, auth = _materials()
    first, second = Scrubber([auth, opaque]), Scrubber([shaped, opaque])
    forward = Scrubber.combine([first, second, first])
    backward = Scrubber.combine([second, first])
    assert len(forward) == len(backward) == 3
    for text in (auth, opaque, shaped, "ordinary safe control"):
        assert forward(text) == backward(text) == Scrubber([shaped, opaque, auth])(text)


def test_combination_keeps_opaque_leaf_and_empty_union_controls():
    """Independent unknown token formats remain exact masks, and no-context is valid."""
    opaque = "fixtureOtherOpaque-Z9x8C7v6B5n4M3"
    combined = Scrubber.combine([Scrubber([opaque]), Scrubber()])
    assert opaque not in combined("Safe control " + opaque)
    assert "Safe control" in combined("Safe control " + opaque)
    assert Scrubber.combine([])("ordinary safe control") == "ordinary safe control"


#: Every blob token is now covered by the shared sensitive-key-policy.json registry.
POLICY_TOKENS = list(BLOB_TOKENS)


def test_github_pat_and_real_ya29_mask_while_lowercase_ya29_placeholder_stays() -> None:
    """Shared policy masks github_pat_ and real ya29 tokens, not lowercase stubs."""
    gh_pat = "github_pat_" + "A1b2C3d4E5" * 4
    google = "ya29.a0AfB_byC7xQ9kL2mN4pR6"
    placeholder = "ya29.not-a-real-antigravity-oauth-token"
    masked = scrub(f"{gh_pat} {google} {placeholder}")
    assert "[redacted:github-fine-grained-token]" in masked
    assert "[redacted:google-oauth]" in masked
    assert placeholder in masked
    assert gh_pat not in masked and google not in masked


@pytest.mark.parametrize("token", POLICY_TOKENS)
def test_a_key_right_after_a_dash_is_still_masked(token):
    """Only the upload scan skips a token glued to a `-`; masking keeps the policy's
    `\\b`, so a key in a hyphenated label never shows where run files are read."""
    assert token not in scrub(f"label-{token} rest")


def test_a_key_that_is_a_whole_json_string_leaves_the_json_valid() -> None:
    """The quotes around a masked JSON string stay, at every encoding depth, so a
    document served as text still parses."""
    import json

    key = "opaque-provider-key-0123456789abcdef"
    scrubber = Scrubber([key])
    document = json.dumps({"message": key, "nested": json.dumps({"inner": key})})

    served = json.loads(scrubber(document))

    assert served["message"] == "[redacted:credential]"
    assert json.loads(served["nested"]) == {"inner": "[redacted:credential]"}


def test_a_tail_window_that_opens_on_the_end_of_a_key_says_where_it_ends() -> None:
    """A preview cut through a key holds only its end, which no exact match sees;
    `cut_head` returns how much of the window's start is that end."""
    key = "opaque-provider-key-0123456789abcdef"
    scrubber = Scrubber([key])

    assert scrubber.cut_head(key[20:] + " then text") == len(key) - 20
    assert scrubber.cut_head("ordinary text " + key) == 0
    assert scrubber.cut_head(key + " whole keys are the scrub's job") == 0


NON_ASCII_KEY = "opaque-é-provider-0123456789"


def test_a_non_ascii_key_in_binary_bytes_is_masked() -> None:
    """A binary file is scrubbed as its bytes read in latin-1, where
    a key's UTF-8 bytes are other characters; that reading of the key is masked too."""
    scrubber = Scrubber([NON_ASCII_KEY])
    body = b"\x00\xff" + NON_ASCII_KEY.encode() + b"\x01"

    served = scrubber(body.decode("latin-1")).encode("latin-1")

    assert NON_ASCII_KEY.encode() not in served
    assert served.startswith(b"\x00\xff") and served.endswith(b"\x01")


def test_a_non_ascii_key_json_escaped_to_ascii_is_masked() -> None:
    """`json.dumps` writes `é` as `\\u00e9` unless told otherwise; that spelling of the
    key, encoded once and twice, is still the key."""
    scrubber = Scrubber([NON_ASCII_KEY])
    once = json.dumps({"token": NON_ASCII_KEY})
    twice = json.dumps({"log": once})

    for document in (once, twice):
        masked = scrubber(document)
        assert "provider-0123456789" not in masked
        json.loads(masked)


def test_a_non_ascii_key_escaped_with_uppercase_hex_is_masked() -> None:
    """JSON allows `\\u00E9` as well as `\\u00e9`; a key is masked in both spellings,
    at one encoding depth and at two."""
    scrubber = Scrubber([NON_ASCII_KEY])
    for depth in (1, 2):
        encoded = NON_ASCII_KEY
        for _ in range(depth):
            encoded = json.dumps(encoded)
        upper = encoded.replace("u00e9", "u00E9")
        assert upper != encoded
        assert "provider-0123456789" not in scrubber(f"said {upper} then")


def test_a_json_credential_embedded_as_an_object_leaves_the_document_valid() -> None:
    """A document holding a registered JSON credential as an object still parses once
    masked, with the marker as a string where the object stood."""
    secret = json.dumps(
        {"refresh_token": "rt-opaque-0123456789abcdef", "account": "acct-1"}
    )
    document = json.dumps({"auth": json.loads(secret), "n": 1})
    for masked in (Scrubber([secret])(document), scrub(document, [secret])):
        assert json.loads(masked) == {"auth": "[redacted:credential]", "n": 1}
    # Inside a JSON string the marker stays bare, so that string still closes.
    quoted = json.dumps({"auth": secret})
    assert json.loads(Scrubber([secret])(quoted)) == {"auth": "[redacted:credential]"}


def test_a_long_key_with_a_repeated_prefix_is_located_in_linear_time() -> None:
    """A window that repeats the opening of a long saved key costs one pass to check
    for a split, and the split it finds is the earliest one."""

    def locate(size: int) -> int | None:
        """Where a key of about *size* characters is cut short in a window of *size*."""
        form = "ab" * (size // 4) + "Z" + "q9" * (size // 4)
        text = "ab" * (size // 2)
        return scrubber._split_start(text, len(text), form)

    assert locate(4096) == 2048
    assert grows_linearly(locate, 32 * 1024)


def test_a_stall_does_not_decide_whether_work_grows_linearly() -> None:
    """Linear work whose larger runs are each held up, as a loaded machine holds a
    process, still reads as linear, and quadratic work still does not."""

    def held_up(size: int) -> None:
        """Linear work, with every run at the larger size paused for 50 ms."""
        sum(range(size))
        if size > 200_000:
            time.sleep(0.05)

    assert grows_linearly(held_up, 200_000)
    assert not grows_linearly(lambda n: [0 for _ in range(n) for _ in range(n)], 300)


def test_the_split_table_takes_four_bytes_a_character() -> None:
    """Locating a split in a window that repeats a key's opening holds no more than a
    packed table: under five bytes for each character compared."""
    size = 200_000
    form = "ab" * (size // 2) + "Z" + "q9" * (size // 2)
    text = "ab" * (size // 2)

    tracemalloc.start()
    try:
        assert scrubber._head_overlap(text, 0, form) == size
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 5 * size


def test_a_repeated_embedded_json_credential_is_masked_in_linear_time() -> None:
    """A document that repeats a saved JSON credential as a member is masked in one
    pass, every copy as a JSON string."""
    secret = json.dumps(
        {"refresh_token": "rt-opaque-0123456789abcdef", "account": "acct-1"}
    )

    def mask(count: int) -> str:
        """A list of *count* objects holding the credential, masked."""
        document = json.dumps([{"auth": json.loads(secret)}] * count)
        return scrubber._mask_json_text(document, secret, "[masked]")

    assert json.loads(mask(3)) == [{"auth": "[masked]"}] * 3
    assert grows_linearly(mask, 2000)


def test_a_key_cut_short_where_its_opening_first_appears_needs_no_table(
    monkeypatch,
) -> None:
    """The usual split, at the first place the key's opening appears, is found by
    one comparison; the table pass is for a window that repeats the opening."""
    form = "opaque-key-" + "0123456789abcdef" * 8
    text = "log line\n" + form[:70]
    monkeypatch.setattr(scrubber, "_head_overlap", None)

    assert scrubber._split_start(text, len(text), form) == len("log line\n")


def test_a_value_nested_past_the_stack_is_no_registered_credential() -> None:
    """A parsed value too deep to canonicalise equals no saved JSON credential: it is
    answered as no match, so the caller goes on to its contents."""
    credential = json.dumps({"access_token": BLOB_TOKENS[2]})
    nested: list = []
    for _ in range(2000):
        nested = [nested]

    assert Scrubber([credential]).scrub_composite(nested) is None


@pytest.mark.parametrize(
    ("run", "depth"), [(0, 0), (1, 1), (2, 2), (3, 2), (64, 7), (127, 7), (4096, 13)]
)
def test_text_builds_no_form_encoded_deeper_than_its_backslashes(
    monkeypatch, run, depth
) -> None:
    """A megabyte builds a JSON key's forms only as deep as its longest backslash run
    allows, one deeper in a `Scrubber`: a cut may leave a form's first backslashes."""
    depths = []
    build = scrubber._encoded_secret_forms

    def recorded(
        secret: str, *, max_length: int, max_depth: int | None = None
    ) -> tuple[str, ...]:
        """Note the deepest form asked for, then build as usual."""
        depths.append(max_depth)
        return build(secret, max_length=max_length, max_depth=max_depth)

    monkeypatch.setattr(scrubber, "_encoded_secret_forms", recorded)
    credential = json.dumps({"access_token": BLOB_TOKENS[2]}, indent=2)
    text = "\\" * run + "ordinary tool output 0123456789\n" * 32768

    assert Scrubber([credential])(text) == text
    assert scrub(text, [credential]) == text
    assert Scrubber([credential]).straddle(text, len(text)) is None
    assert Scrubber([credential]).cut_head(text) == 0
    assert depths == [depth + 1, depth, depth + 1, depth + 1]


#: Keys whose every character is escaped by some JSON encoding.
ESCAPED_KEYS = [
    '{"k": "caf\u00e9 \U0001f600 \x01"}',
    'opaque\\key"with\nlines',
    "\U0001f600\U0001f601\U0001f602\U0001f603\U0001f604" * 2,
    "\x01\x02\x03\x04\x05\x06\x07\x0e",
    '"a"b"c"d"e"',
    "\\a\\b\\c\\d\\e\\",
]


@pytest.mark.parametrize("secret", ESCAPED_KEYS)
def test_a_form_the_window_cuts_short_is_held_back_whatever_its_depth(secret) -> None:
    """A window that ends inside an encoded form is cut before it, though the window's
    own backslashes rule out that form's full length."""
    run = Scrubber([secret])
    for form in scrubber._encoded_secret_forms(secret, max_length=1 << 12):
        for kept in {1, 2, 3, 5, 8, 13, len(form) // 2, len(form) - 1}:
            if 0 < kept < len(form):
                text = "~" * len(form) + form[:kept]
                assert run.straddle(text, len(text)) == len(form), (form, kept)


@pytest.mark.parametrize("secret", ESCAPED_KEYS)
def test_a_cut_at_any_character_of_a_form_is_seen_with_nothing_cached(secret) -> None:
    """A window as long as an encoded form that ends or opens at any character of it is
    cut before it, or loses its end, by a `Scrubber` that built forms for no other."""
    for form in scrubber._encoded_secret_forms(secret, max_length=160):
        pad = "~" * len(form)
        for cut in range(1, len(form)):
            head, tail = pad + form[:cut], form[cut:] + pad
            assert Scrubber([secret]).straddle(head, len(head)) == len(pad), (form, cut)
            assert Scrubber([secret]).cut_head(tail) == len(form) - cut, (form, cut)


@pytest.mark.parametrize("secret", ESCAPED_KEYS)
def test_no_form_is_built_past_the_depth_asked_for(secret) -> None:
    """Each extra encoding depth adds forms, so a build stopped at one depth returns
    none of the forms only a deeper build has."""
    every = set(scrubber._encoded_secret_forms(secret, max_length=1 << 12))
    depths = [
        set(scrubber._encoded_secret_forms(secret, max_length=1 << 12, max_depth=depth))
        for depth in range(5)
    ]
    for depth in range(4):
        assert depths[depth] < depths[depth + 1] <= every, depth


def test_a_scrubber_used_on_plain_text_masks_a_deeper_form_in_a_shorter_one() -> None:
    """A `Scrubber` whose forms were built for a long plain text builds the deeper ones
    a later, shorter text needs, and masks a key JSON-encoded three times in it."""
    secret = ESCAPED_KEYS[1]
    run = Scrubber([secret])
    plain = "ordinary tool output 0123456789\n" * 64
    encoded = json.dumps(json.dumps(json.dumps(secret)))
    assert len(encoded) < len(plain) and run(plain) == plain

    masked = run(encoded)

    assert "opaque" not in masked
    assert json.loads(json.loads(json.loads(masked))).startswith("[redacted:")


#: One synthetic match for each policy shape.
SHAPE_FIXTURES = {
    "anthropic-oauth": "sk-ant-oat01-" + "A" * 16,
    "anthropic-api-key": "sk-ant-api03-" + "A" * 16,
    "se-api-key": "ge-sk-0123456789ab." + "aB3_-" * 6,
    "openai-api-key": "sk-proj-" + "A1b2" * 6,
    "gradiated-api-key": "grad_" + "A" * 16,
    "github-token": "ghp_" + "a1B2c3D4e5F6g7H8",
    "github-fine-grained-token": "github_pat_" + "a1B2c3D4e5" * 3,
    "google-oauth": "ya29." + "A" * 20,
    "huggingface-token": "hf_" + "a1B2c3D4e5" * 3,
    "aws-access-key": "AKIA" + "IOSFODNN7EXAMPLE",
    "google-api-key": "AIza" + "D5e6F7g8" * 4,
    "slack-token": "xoxb-" + "1234abcd" * 3,
    "oauth-jwt": "eyJ" + "abcdefgh" + "." + "abcdefgh" + "." + "abcdefgh",
    "bearer": "Bearer " + "A" * 20,
    "private-key": "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----",
}

EXPECTED_SHAPE_LITERALS = {
    "anthropic-oauth": ("sk-ant-o",),
    "anthropic-api-key": ("sk-ant-",),
    "se-api-key": ("ge-sk-",),
    "openai-api-key": ("sk-",),
    "gradiated-api-key": ("grad_",),
    "github-token": ("gh",),
    "github-fine-grained-token": ("github_pat_",),
    "google-oauth": ("ya29.",),
    "huggingface-token": ("hf_",),
    "aws-access-key": ("KIA", "SIA"),
    "google-api-key": ("AIza",),
    "slack-token": ("xox",),
    "oauth-jwt": ("eyJ",),
    "bearer": None,
    "private-key": ("PRIVATE KEY-----",),
}


def test_every_policy_shape_has_a_proved_literal_and_shared_minimum():
    """The shape plan proves each policy shape's required literal and a 20-char floor,
    leaving shapes with only case classes unfiltered."""
    plans = {label: scrubber._shape_plan(pattern) for label, pattern in scrubber.SHAPES}
    assert plans["github-token"][0] == 20
    assert min(min_len for min_len, _lits in plans.values()) == 20
    assert {label: lits for label, (_min, lits) in plans.items()} == (
        EXPECTED_SHAPE_LITERALS
    )


def test_shape_helpers_keep_finding_every_policy_shape():
    """shape_label, hint and credential_shape_in agree with the policy shapes after
    the literal and length prefilter, and short text finds none of them."""
    for label, token in SHAPE_FIXTURES.items():
        assert scrubber.shape_label(token) == label
        assert scrubber.credential_shape_in(f"pre {token} post") == label
        assert scrubber.hint(token) == f"{token[:7]}…{token[-4:]}"
    assert scrubber.shape_label("short") == "credential"
    assert scrubber.credential_shape_in("ghp_" + "a1B2c3D4e5F6g7H") is None
    assert scrubber.hint("short") == "…"


def test_shape_plan_respects_flags_alternation_escapes_and_unknown_ops():
    """The analyzer proves literals from Python's regex AST only, and falls through
    to no prefilter for case-insensitive or unhandled constructs."""
    plan = scrubber._shape_plan
    assert plan(re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}", re.ASCII)) == (
        20,
        ("KIA", "SIA"),
    )
    assert plan(re.compile(r"\.v1", re.ASCII)) == (3, (".v1",))
    assert plan(re.compile(r"abc", re.IGNORECASE))[1] is None
    assert plan(re.compile(r"(a)\1", re.ASCII)) == (0, None)
    assert plan(re.compile(r"(?=abc)a", re.ASCII)) == (3, ("a",))


def test_scrubbing_stays_byte_identical_when_parser_internals_are_absent(monkeypatch):
    """With the private parser absent or its opcode constants raising, plans fall
    through to no prefilter and scrubbing keeps every policy output."""
    real_parser, real_constants = scrubber._parser, scrubber._constants
    monkeypatch.setattr(scrubber, "_parser", None)
    monkeypatch.setattr(scrubber, "_constants", None)
    assert scrubber._shape_plan(re.compile(r"abc", re.ASCII)) == (0, None)
    fallback = tuple(
        (label, pattern, replacement, *scrubber._shape_plan(pattern))
        for label, pattern, replacement, _min, _lits in scrubber._SHAPE_RULES
    )
    assert all(min_len == 0 and lits is None for _l, _p, _r, min_len, lits in fallback)
    monkeypatch.setattr(scrubber, "_SHAPE_RULES", fallback)
    monkeypatch.setattr(scrubber, "_SHAPE_MIN_LENGTH", 0)
    for label, token in SHAPE_FIXTURES.items():
        assert scrub(token) == f"[redacted:{label}]"
    text = (
        'prefix {"access_token": "opaque-secret-value"} and '
        + SHAPE_FIXTURES["github-token"]
    )
    assert scrub(text) == (
        'prefix {"access_token": "[redacted:keyed-secret]"} and [redacted:github-token]'
    )
    monkeypatch.setattr(scrubber, "_parser", real_parser)
    monkeypatch.setattr(scrubber, "_constants", None)
    assert scrubber._shape_plan(re.compile(r"abc", re.ASCII)) == (0, None)
    monkeypatch.setattr(scrubber, "_constants", real_constants)


def test_scrubbing_stays_byte_identical_when_parser_raises_attribute_error(monkeypatch):
    """A parser raising AttributeError or opcode constants missing names falls through
    to no prefilter and keeps every scrubbed output byte-identical."""

    class BrokenParser:
        """Parser raising AttributeError as a changed private parser would."""

        def parse(self, pattern: str, flags: int) -> None:
            """Raise AttributeError from parse."""
            raise AttributeError(pattern)

    class MissingOpcodes:
        """Opcode constants object missing the analyzer's private names."""

    real_parser, real_constants = scrubber._parser, scrubber._constants
    monkeypatch.setattr(scrubber, "_parser", BrokenParser())
    assert scrubber._shape_plan(re.compile(r"abc", re.ASCII)) == (0, None)
    fallback = tuple(
        (label, pattern, replacement, *scrubber._shape_plan(pattern))
        for label, pattern, replacement, _min, _lits in scrubber._SHAPE_RULES
    )
    assert all(min_len == 0 and lits is None for _l, _p, _r, min_len, lits in fallback)
    monkeypatch.setattr(scrubber, "_SHAPE_RULES", fallback)
    monkeypatch.setattr(scrubber, "_SHAPE_MIN_LENGTH", 0)
    for label, token in SHAPE_FIXTURES.items():
        assert scrub(token) == f"[redacted:{label}]"
    assert scrub('{"access_token": "opaque-secret-value"}') == (
        '{"access_token": "[redacted:keyed-secret]"}'
    )
    monkeypatch.setattr(scrubber, "_parser", real_parser)
    monkeypatch.setattr(scrubber, "_constants", MissingOpcodes())
    assert scrubber._shape_plan(re.compile(r"abc", re.ASCII)) == (0, None)
    monkeypatch.setattr(scrubber, "_constants", real_constants)


def test_shape_fast_paths_skip_short_text_and_absent_literals(monkeypatch):
    """Short strings skip every shape, and a shape whose proved literal is absent
    never calls its regex; a shape without a proof always runs."""

    class Pattern:
        """A shape whose sub counts calls."""

        def __init__(self) -> None:
            """Start with no recorded substitution calls."""
            self.calls = 0

        def sub(self, repl: str, text: str) -> str:
            """Record the call and replace HIT."""
            self.calls += 1
            return text.replace("HIT", repl)

    short, absent, present, unproved = Pattern(), Pattern(), Pattern(), Pattern()
    monkeypatch.setattr(
        scrubber,
        "_SHAPE_RULES",
        (
            ("short", short, "[redacted:short]", 30, ("HIT",)),
            ("absent", absent, "[redacted:absent]", 1, ("needle",)),
            ("present", present, "[redacted:present]", 1, ("HIT",)),
            ("unproved", unproved, "[redacted:unproved]", 1, None),
        ),
    )
    monkeypatch.setattr(scrubber, "_SHAPE_MIN_LENGTH", 20)

    assert scrubber._scrub_shapes("x" * 19) == "x" * 19
    assert [p.calls for p in (short, absent, present, unproved)] == [0, 0, 0, 0]

    assert scrubber._scrub_shapes("this text has HIT in it") == (
        "this text has [redacted:present] in it"
    )
    assert [p.calls for p in (short, absent, present, unproved)] == [0, 0, 1, 1]


def test_keyed_json_gate_skips_text_without_quote_and_colon(monkeypatch):
    """A string missing either delimiter cannot hold a keyed JSON pair, so the
    scanner does not pair quotes in it."""
    calls = []

    def spy(text: str, key_open: int):
        """Record a pairing attempt the gate should have skipped."""
        calls.append(key_open)
        raise AssertionError("json_pair was called")

    monkeypatch.setattr(scrubber, "json_pair", spy)
    for text in ("plain text", 'has "quote" only', "has : colon only"):
        assert scrubber._scrub_keyed_json_strings(text) == text
    assert calls == []


def test_is_sensitive_key_caches_short_keys_and_skips_long_ones():
    """Classification keeps the policy results, short keys hit the bounded cache,
    and keys past its length bound are classified without being retained."""
    cached = scrubber._cached_sensitive_key
    assert cached.cache_parameters()["maxsize"] == scrubber._SENSITIVE_KEY_CACHE_SIZE
    cached.cache_clear()
    assert scrubber.is_sensitive_key("access_token")
    assert not scrubber.is_sensitive_key("step_id")
    info = cached.cache_info()
    assert info.misses == 2 and info.hits == 0 and info.currsize == 2
    assert scrubber.is_sensitive_key("access_token")
    assert cached.cache_info().hits == 1
    long_key = "field_name" * 20
    assert scrubber.is_sensitive_key(long_key + "_token")
    assert not scrubber.is_sensitive_key(long_key)
    assert cached.cache_info().currsize == 2


def _reference_label(value: str) -> str:
    """The slow shape label: every policy shape's fullmatch in order."""
    for label, pattern in scrubber.SHAPES:
        if pattern.fullmatch(value):
            return label
    return "credential"


def _reference_scrub(text: str, secrets=()) -> str:
    """The slow pipeline: exact forms, every policy shape, then the keyed scan."""
    masked = text
    exact_forms: list[tuple[str, str, bool]] = []
    depth: int | None = None
    for secret in set(secrets):
        if not scrubber.has_credential_shape(secret):
            continue
        if depth is None:
            depth = scrubber._holdable_depth(text)
        json_text = scrubber._json_container_text(secret)
        exact_forms.extend(
            (
                form,
                f"[redacted:{_reference_label(secret)}]",
                json_text and form == secret,
            )
            for form in scrubber._encoded_secret_forms(
                secret, max_length=len(text), max_depth=depth
            )
        )
    masked = scrubber._mask_exact_forms(masked, exact_forms)
    for label, pattern in scrubber.SHAPES:
        masked = pattern.sub(f"[redacted:{label}]", masked)
    return scrubber._scrub_keyed_json_strings(masked)


def test_fast_paths_are_byte_identical_on_policy_and_edge_corpora():
    """The optimized shape and keyed gates match the unconditional pipeline on every
    policy shape, boundary, Unicode, mixed case and escaped JSON corpus."""
    opaque = "opaque-provider-key-0123456789abcdef"
    auth = json.dumps({"access_token": opaque, "account_id": "acct-1"})
    nested = json.dumps({"log": json.dumps({"refresh_token": "opaque-refresh-123456"})})
    corpus = [
        *SHAPE_FIXTURES.values(),
        *(f"before {token} after" for token in SHAPE_FIXTURES.values()),
        *(f"é{token}é" for token in SHAPE_FIXTURES.values()),
        "ghp_" + "a1B2c3D4e5F6g7H",
        "ghp_" + "a1B2c3D4e5F6g7H8",
        "bEaReR " + "A" * 20,
        "GHP_" + "a1B2c3D4e5F6g7H8",
        "ordinary text with no credential",
        f"registered {opaque} and {auth}",
        auth,
        nested,
        '{"access\\u005ftoken": "opaque-secret-value"}',
        '{"api_key": "opaque-secret-value"}',
        '{"api_key" : "opaque-secret-value"}',
        '{"step_id": "step-1", "source": "llm"}',
        'has "quote" only',
        "has : colon only",
        opaque,
    ]
    for text in corpus:
        for secrets in ((), (opaque,), (opaque, auth)):
            reference = _reference_scrub(text, secrets)
            assert scrub(text, secrets) == reference, (text, secrets)
            assert Scrubber(secrets)(text) == reference, (text, secrets)


def test_scrub_structure_stays_byte_identical_under_the_fast_paths():
    """Structured scrubbing keeps its output for nested sensitive keys, Unicode keys,
    shape values and collision handling while the fast paths run."""
    opaque = "opaque-provider-key-0123456789abcdef"
    value = {
        "step_id": "step-1",
        "message": f"token {SHAPE_FIXTURES['github-token']} inside",
        "access_token": "opaque-secret-value",
        "nested": [
            {"refresh_token": {"part": "opaque-nested-value"}},
            {"access\\u005ftoken": "opaque-escaped-key"},
        ],
        "é": SHAPE_FIXTURES["github-token"],
        '"quote"': "plain",
    }
    for scrubber_callable in (scrub, Scrubber([opaque])):
        assert scrub_structure(value, scrubber_callable) == {
            "step_id": "step-1",
            "message": "token [redacted:github-token] inside",
            "access_token": "[redacted:keyed-secret]",
            "nested": [
                {"refresh_token": {"part": "[redacted:keyed-secret]"}},
                {"access\\u005ftoken": "[redacted:keyed-secret]"},
            ],
            "é": "[redacted:github-token]",
            '"quote"': "plain",
        }


def test_a_long_text_and_a_deep_one_build_no_form_for_both_at_once(monkeypatch) -> None:
    """One `Scrubber` given a long plain text, then a short one with a long backslash
    run, builds each text's own forms and none both that long and that deep."""
    built = []
    build = scrubber._encoded_secret_forms

    def recorded(
        secret: str, *, max_length: int, max_depth: int | None = None
    ) -> tuple[str, ...]:
        """Note the length and depth asked for, then build as usual."""
        built.append((max_length, max_depth))
        return build(secret, max_length=max_length, max_depth=max_depth)

    monkeypatch.setattr(scrubber, "_encoded_secret_forms", recorded)
    credential = json.dumps({"access_token": BLOB_TOKENS[2]}, indent=2)
    long_plain = "ordinary tool output 0123456789\n" * 2048
    short_deep = "\\" * 64
    run = Scrubber([credential])

    assert run(long_plain) == long_plain and run(short_deep) == short_deep
    assert run(long_plain) == long_plain and run(short_deep) == short_deep
    assert built == [(len(long_plain), 1), (len(short_deep), 8)]
    assert set(run._forms[credential]) == set(
        build(credential, max_length=1 << 16, max_depth=1)
    )


def test_a_scrub_with_no_credential_reads_no_backslash_run(monkeypatch) -> None:
    """With no key to match, no scrub or boundary check reads the text's backslashes."""

    def probed(text: str) -> int:
        """Fail the test: nothing here has a form for the run to bound."""
        raise AssertionError("the text was probed")

    monkeypatch.setattr(scrubber, "_holdable_depth", probed)
    text = "a\\\\b ordinary text"
    assert not scrubber.has_credential_shape("x")
    assert Scrubber([])(text) == text
    assert Scrubber([]).straddle(text, len(text)) is None
    assert Scrubber([]).cut_head(text) == 0
    assert scrub(text, []) == text
    assert scrub(text, ["x"]) == text


@pytest.mark.parametrize("secret", ESCAPED_KEYS)
def test_every_encoded_form_is_within_the_depth_its_backslashes_allow(secret) -> None:
    """The depth a scrub builds forms to drops none a text could hold."""
    forms = scrubber._encoded_secret_forms(secret, max_length=1 << 16)
    assert len(forms) > 8
    for form in forms:
        assert form in scrubber._encoded_secret_forms(
            secret, max_length=len(form), max_depth=scrubber._holdable_depth(form)
        )
        for masked in (
            Scrubber([secret])(f"x {form} y"),
            scrub(f"x {form} y", [secret]),
        ):
            assert masked.startswith("x [redacted:") and masked.endswith("] y")


def _codex_base64_copy(auth: str) -> str:
    """The base64 copy of a Codex sign-in that `env_for` hands a run."""
    env = env_for(
        CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, auth
    ).env
    return env["CODEX_AUTH_JSON_B64"]


@pytest.mark.parametrize(
    "mask",
    [
        lambda auth, text: Scrubber([auth, *nested_secrets(auth)])(text),
        lambda auth, text: scrub(text, [auth]),
    ],
    ids=["scrubber", "scrub"],
)
def test_a_sign_in_file_is_masked_in_the_base64_copy_a_run_is_handed(mask) -> None:
    """A task that prints its environment shows the base64 copy of its sign-in, which
    decodes to the whole file; registering the file masks that copy too."""
    _, _, auth = _materials()
    copy = _codex_base64_copy(auth)
    printed = f"CODEX_AUTH_JSON_B64={copy}\n"

    for text in (printed, json.dumps({"stdout": printed})):
        masked = mask(auth, text)
        assert copy not in masked
        assert "CODEX_AUTH_JSON_B64=[redacted:" in masked


def test_a_window_cut_inside_a_sign_in_files_base64_copy_holds_it_back() -> None:
    """A streamed window never splits the base64 copy, at its end or its start."""
    _, _, auth = _materials()
    copy = _codex_base64_copy(auth)
    run = Scrubber([auth])
    # A window is at least as long as a form it holds back (1 MiB as streamed).
    pad = "~" * len(copy)
    head = pad + copy[: len(copy) // 2]
    tail = copy[len(copy) // 2 :] + pad

    assert run.straddle(head, len(head)) == len(pad)
    assert run.cut_head(tail) == len(copy) - len(copy) // 2


def test_a_plain_key_gets_no_base64_form() -> None:
    """Only a sign-in file is handed out in base64, so a plain key adds no form."""
    shaped, opaque, _ = _materials()
    for key in (shaped, opaque):
        forms = scrubber._encoded_secret_forms(key, max_length=1 << 12)
        assert forms == (key,)


def _runtime_se_api_key() -> str:
    """Build a synthetic default-prefix SE API key at run time."""
    return "".join(("ge", "-", "sk", "-", "0123456789ab", ".", "aB3_-" * 8, "xyz"))


def test_se_api_key_is_masked_in_all_placements_while_safe_prefixes_stay() -> None:
    """Default-prefix SE keys mask across placements; id-only and route names stay."""
    key = _runtime_se_api_key()
    placements = {
        "bare": (key, "[redacted:se-api-key]"),
        "sentence": (f"found {key} in notes", "found [redacted:se-api-key] in notes"),
        "env": (f"SE_API_KEY={key}", "SE_API_KEY=[redacted:se-api-key]"),
        "numbered_read": (f"     1\u2192{key}", "     1\u2192[redacted:se-api-key]"),
        "after_dash": (f"label-{key} rest", "label-[redacted:se-api-key] rest"),
    }
    for name, (raw, expected) in placements.items():
        masked = scrub(raw)
        is_masked = key not in masked and masked == expected
        assert is_masked, f"{name} masked={is_masked}"

    label = scrubber.shape_label(key)
    assert label == "se-api-key", f"shape_label={label}"
    detected = scrubber.credential_shape_in(f"prefix {key} suffix")
    assert detected == "se-api-key", f"credential_shape_in={detected}"

    safe_values = (
        "ge-sk-0123456789ab",
        "ge-sk-anthropic",
        "ge-sk-cred-1",
        "ge-sk-cred-0123456789ab",
    )
    for safe in safe_values:
        assert scrub(safe) == safe
        assert scrubber.credential_shape_in(safe) is None
