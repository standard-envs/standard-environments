import json
import time

from alert_triage.redact import redact, redact_json

GITHUB = "ghp_" + "a1B2c3D4" * 5
ANTHROPIC = "sk-ant-api03-" + "x7Y8z9W0" * 6
GOOGLE = "ya29." + "a0Ae4lvC" * 6
BEARER = "Authorization: Bearer " + "abcDEF123456" * 3


def test_known_shapes_are_masked_and_prose_survives():
    """Known shapes are masked and prose survives."""
    text = f"failed with {GITHUB} then {ANTHROPIC} and {GOOGLE} after the refresh_token docs"
    masked = redact(text)
    assert GITHUB not in masked
    assert ANTHROPIC not in masked
    assert GOOGLE not in masked
    assert "after the refresh_token docs" in masked


def test_a_jwt_after_a_non_ascii_letter_is_masked_as_the_plain_pattern_masks_it():
    """2026-11-21 (pre-push review): the linear JWT search skipped this token, which
    the plugin's Unicode `\\b` lets match after `é-`."""
    token = "eyJ" + "a" * 8 + ".bbbbbbbb.cccccccc"
    assert token not in redact(f"éeyJ-{token}")


def test_hostile_text_redacts_in_linear_time():
    """Repeated `eyJ-` makes the plain JWT pattern rescan the rest of the text from each
    start; four times the text must cost under 8x the CPU time (linear 4x, quadratic 16x)."""

    def best(size: int) -> float:
        """The least CPU time of three redactions of *size* bytes of `eyJ-`."""
        runs = []
        for _ in range(3):
            started = time.process_time()
            redact("eyJ-" * (size // 4))
            runs.append(time.process_time() - started)
        return min(runs)

    assert best(4 * 32 * 1024) < 8 * best(32 * 1024)


def test_a_bearer_header_is_masked():
    """A bearer header is masked."""
    assert "abcDEF123456" not in redact(BEARER)


def test_a_tracked_email_link_and_a_link_token_are_masked():
    """A tracked email link and a link token are masked."""
    tracked = "https://u123.ct.sendgrid.net/ls/click?upn=" + "abc123DEF" * 8
    linked = "https://example.com/unsubscribe?token=" + "qwe456RTY" * 4
    assert "abc123DEF" not in redact(f"see {tracked} now")
    assert "qwe456RTY" not in redact(linked)


def test_an_alert_link_that_names_the_issue_survives():
    """An alert link that names the issue survives."""
    link = "https://app.aikido.dev/issues/52083655/detail?groupId=143358"
    assert redact(link) == link


def test_json_values_keep_their_structure():
    """Json values keep their structure."""
    assert redact_json({"a": [GITHUB, 1], "b": {"c": None}}) == {
        "a": ["[redacted:github-token]", 1],
        "b": {"c": None},
    }


def test_a_list_already_masked_under_a_sensitive_key_keeps_its_shape():
    """A list whose items are all masked stays a list, as a masked string stays itself; a raw list goes whole."""
    masked = {"refresh_token": ["[redacted:keyed]", "[redacted]"]}
    assert redact_json(masked) == masked
    assert redact_json({"refresh_token": ["0a1b2c3d", "[redacted]"]}) == {"refresh_token": "[redacted:keyed]"}


def test_a_value_is_masked_by_its_key_name_when_its_shape_is_unknown():
    """A value is masked by its key name when its shape is unknown."""
    assert redact("password=hunter2hunter next") == "password=[redacted:keyed] next"
    assert redact('"api_key": "0a1b2c3d"') == '"api_key": "[redacted:keyed]"'
    assert redact("clientSecret: 0a1b2c3d") == "clientSecret: [redacted:keyed]"


def test_a_keyed_value_inside_json_text_leaves_the_json_valid():
    """A keyed value inside json text leaves the json valid."""
    line = json.dumps({"message": 'failed with {"refresh_token": "0a1b2c3d"} at step 2'})
    out = redact(line)
    assert "0a1b2c3d" not in out
    assert json.loads(out)["message"].endswith("at step 2")


def test_a_shape_keeps_its_name_under_a_sensitive_key():
    """A shape keeps its name under a sensitive key."""
    out = redact("Authorization: Bearer " + "abcdEFGH1234" * 3)
    assert out == "Authorization: [redacted:bearer]"
    assert redact("Authorization: Basic dXNlcjpwYXNzd29yZHBhc3N3b3Jk") == ("Authorization: [redacted:basic-auth]")


def test_names_that_only_look_sensitive_stay():
    """Names that only look sensitive stay."""
    assert redact("pad_token: x, max_tokens: 100, status=open") == ("pad_token: x, max_tokens: 100, status=open")


def test_json_values_are_masked_by_key_name():
    """Json values are masked by key name."""
    assert redact_json({"refreshToken": "0a1b", "note": "ok", "n": 3}) == {
        "refreshToken": "[redacted:keyed]",
        "note": "ok",
        "n": 3,
    }


def test_an_escaped_quote_inside_a_value_masks_the_whole_value():
    """An escaped quote inside a value masks the whole value."""
    line = json.dumps({"password": 'prefix"secret-tail'})
    out = redact(line)
    assert "secret-tail" not in out
    assert json.loads(out) == {"password": "[redacted:keyed]"}


def test_a_value_inside_json_encoded_twice_is_masked():
    """A value inside json encoded twice is masked."""
    line = json.dumps({"message": json.dumps({"refresh_token": 'a"b-secret-tail'})})
    out = redact(line)
    assert "secret-tail" not in out
    assert json.loads(json.loads(out)["message"]) == {"refresh_token": "[redacted:keyed]"}


def test_a_unicode_escaped_key_is_still_a_key():
    """A unicode escaped key is still a key."""
    assert "abc12345" not in redact('{"\\u0070assword": "abc12345"}')


def test_a_single_quoted_value_with_an_escape_is_masked_whole():
    """A single quoted value with an escape is masked whole."""
    assert redact("{'api_key': 'abc\\'secret-tail'}") == "{'api_key': '[redacted:keyed]'}"


def test_a_fine_grained_github_token_is_masked():
    """A fine grained github token is masked."""
    token = "github_pat_" + "11ABCDEFG0" * 8
    assert redact(f"cloned with {token} ok") == "cloned with [redacted:github-fine-grained-token] ok"


def test_a_short_token_after_its_scheme_is_masked_with_it():
    """A short token after its scheme is masked with it."""
    assert redact("Authorization: Bearer abc") == "Authorization: [redacted:keyed]"
    assert redact("authorization=token xyz9 next") == "authorization=[redacted:keyed] next"


def test_a_password_inside_a_url_is_masked_and_the_host_kept():
    # The job's database URL carries its password; an `env` dump or a hook could print it.
    """A password inside a url is masked and the host kept."""
    pw = "Zq8xv2LmNp4Rt7Ws9Kd3Hy6Bc1Fg5Ja0"
    line = f"ALERT_TRIAGE_DATABASE_URL=postgresql://alert_triage:{pw}@10.1.2.3:5432/alert_triage"
    out = redact(line)
    assert pw not in out
    assert "@10.1.2.3:5432/alert_triage" in out


def test_a_url_without_a_password_is_unchanged():
    """A url without a password is unchanged."""
    for text in ["https://github.com/davidbzyk/ge-smoke-target", "ssh://git@github.com/x.git"]:
        assert redact(text) == text


def test_a_long_unbroken_token_is_masked_in_linear_time():
    # Measured 2026-11-06: an unbounded name took 8.7 s on 32,000 word characters.
    """A long unbroken token is masked in linear time."""
    import time

    token = "".join(chr(ord("a") + i % 26) for i in range(100_000))
    started = time.perf_counter()
    assert redact(token) == token
    assert time.perf_counter() - started < 2


def test_a_long_name_ending_in_a_secret_suffix_is_still_masked():
    """A long name ending in a secret suffix is still masked."""
    name = "x" * 200 + "_api_key"
    assert "s3cr3t-value-1234" not in redact(f"{name}=s3cr3t-value-1234")


def test_a_private_key_cut_off_before_its_end_is_masked():
    """A private key cut off before its end is masked."""
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
    masked = redact(f"key follows\n-----BEGIN PRIVATE KEY-----\n{body}\n{body}\n")
    assert body not in masked
    assert masked.startswith("key follows\n")


def test_policy_shapes_after_a_non_ascii_letter_are_masked():
    """Policy shapes use ASCII boundaries after é and linear_shape keeps re.ASCII."""
    import re

    from alert_triage.redact import SHAPES

    se_key = "".join(("ge", "-", "sk", "-", "0123456789ab", ".", "aB3_-" * 8, "xyz"))
    jwt = "eyJ" + "a" * 8 + ".bbbbbbbb.cccccccc"
    cases = (
        ("se-api-key", se_key),
        ("github-token", GITHUB),
        ("anthropic-api-key", ANTHROPIC),
        ("oauth-jwt", jwt),
    )
    for label, token in cases:
        masked = redact(f"caf\u00e9{token} end")
        ok = token not in masked and masked == f"caf\u00e9[redacted:{label}] end"
        assert ok, f"{label} masked_after_accent={ok}"
    by_name = dict(SHAPES)
    assert bool(by_name["oauth-jwt"].flags & re.ASCII)
    assert bool(by_name["se-api-key"].flags & re.ASCII)
