from __future__ import annotations

import json
from importlib.resources import files

import pytest

from ge_core.scrubber import scrub as platform_scrub
from ge_core.scrubber import scrub_keyed_value
from ge_criteria._scrub import load_redaction_values, scrub_text, scrub_value


def test_scrub_matches_platform_shape_key_and_composite_markers(tmp_path) -> None:
    composite = '{"refresh_token":"opaque-refresh-abcdef","account_id":"acct-123456"}'
    value = {
        "error": f"echoed {composite}",
        "access_token": "opaque-access-abcdef",
        "account_id": "acct-direct-abcdef",
        "reasoning": (
            "saw sk-ant-api03-abcdefghijklmnopqrstuvwxyz and "
            '"refresh_token": "another-opaque-refresh" and '
            '"account_id": "acct-in-text-abcdef"'
        ),
        "score": 1.0,
    }

    scrubbed = scrub_value(value, (composite,))

    assert scrubbed["error"] == "echoed [redacted:credential]"
    assert scrubbed["access_token"] == "[redacted:keyed-secret]"
    assert scrubbed["account_id"] == "[redacted:keyed-secret]"
    assert "[redacted:anthropic-api-key]" in scrubbed["reasoning"]
    assert '"refresh_token": "[redacted:keyed-secret]"' in scrubbed["reasoning"]
    assert '"account_id": "[redacted:keyed-secret]"' in scrubbed["reasoning"]
    assert scrubbed["score"] == 1.0


def test_sensitive_parent_context_masks_every_nested_string_leaf() -> None:
    value = {
        "access_token": {
            "part": "opaque-renewable",
            "pieces": ["opaque-first", {"tail": "opaque-second"}],
        },
        "ordinary": {"part": "visible"},
    }

    scrubbed = scrub_value(value)

    assert scrubbed["access_token"] == {
        "part": "[redacted:keyed-secret]",
        "pieces": [
            "[redacted:keyed-secret]",
            {"tail": "[redacted:keyed-secret]"},
        ],
    }
    assert scrubbed["ordinary"] == {"part": "visible"}


def test_redaction_file_must_be_private_and_credential_shaped(tmp_path) -> None:
    source = tmp_path / "redactions.json"
    source.write_text(json.dumps(["long-enough-secret-value"]))
    source.chmod(0o644)
    with pytest.raises(PermissionError, match="0600"):
        load_redaction_values(source)

    source.chmod(0o600)
    source.write_text(json.dumps(["1"]))
    with pytest.raises(ValueError, match="credential-shaped"):
        load_redaction_values(source)


def test_only_safe_provider_environment_values_become_exact_redactions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = '{"refresh_token":"opaque-refresh-abcdef","account":"acct-123"}'
    monkeypatch.setenv("CODEX_AUTH_JSON", credential)
    monkeypatch.setenv("CLAUDE_FORCE_OAUTH", "true")
    monkeypatch.setenv("UNRELATED_SECRET", "long-unrelated-secret-value")

    values = load_redaction_values()

    assert credential in values
    assert "true" not in values
    assert "long-unrelated-secret-value" not in values


def test_scrub_matches_platform_for_repeated_encoding_and_escaped_account_id() -> None:
    composite = '{"refresh_token":"opaque-refresh-abcdef","account_id":"acct-123456"}'
    encoded = composite
    for _ in range(6):
        assert scrub_text(encoded, (composite,)) == platform_scrub(
            encoded, (composite,)
        )
        encoded = json.dumps(encoded)

    account = json.dumps({"account_id": "acct-not-real-884412"})
    for _ in range(6):
        scrubbed = scrub_text(account)
        assert scrubbed == platform_scrub(account)
        assert "acct-not-real-884412" not in scrubbed
        assert "[redacted:keyed-secret]" in scrubbed
        account = json.dumps(account)


def test_every_platform_sensitive_key_has_structured_and_text_parity() -> None:
    policy = json.loads(
        files("ge_core")
        .joinpath("sensitive-key-policy.json")
        .read_text(encoding="utf-8")
    )
    keys = [*policy["exact"], *(f"vendor{suffix}" for suffix in policy["suffixes"])]

    for key in keys:
        value = "opaque-value-884412"
        expected = scrub_keyed_value(key, value)
        assert scrub_value({key: value}) == {key: expected}, key
        text = json.dumps({key: value})
        assert scrub_text(text) == platform_scrub(text), key


@pytest.mark.parametrize("key", ["password_policy", "secretary", "token_count"])
def test_ordinary_keys_have_platform_parity_without_redaction(key: str) -> None:
    value = "ordinary-value-884412"
    assert scrub_value({key: value}) == {key: scrub_keyed_value(key, value)}
    text = json.dumps({key: value})
    assert scrub_text(text) == platform_scrub(text) == text
