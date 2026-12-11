from __future__ import annotations

import json
import os
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_cli_core.scrubber import scrub as platform_scrub
from ge_cli_core.scrubber import scrub_keyed_value
from ge_criteria import _scrub as scrub_module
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


def test_redaction_file_rejects_symlink_without_leaking_value(tmp_path) -> None:
    secret = "symlinked-redaction-value-884412"
    target = tmp_path / "target.json"
    target.write_text(json.dumps([secret]))
    target.chmod(0o600)
    source = tmp_path / "redactions.json"
    source.symlink_to(target)

    with pytest.raises(ValueError, match="readable regular file") as error:
        load_redaction_values(source)

    assert secret not in str(error.value)


def test_redaction_file_rejects_path_swap_after_open_without_leaking_values(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened_secret = "opened-redaction-value-884412"
    replacement_secret = "replacement-redaction-value-775523"
    source = tmp_path / "redactions.json"
    source.write_text(json.dumps([opened_secret]))
    source.chmod(0o600)
    replacement = tmp_path / "replacement.json"
    replacement.write_text(json.dumps([replacement_secret]))
    replacement.chmod(0o600)
    real_open = os.open

    def open_then_replace(path, flags):
        descriptor = real_open(path, flags)
        replacement.replace(source)
        return descriptor

    monkeypatch.setattr(scrub_module.os, "open", open_then_replace)

    with pytest.raises(ValueError, match="changed while opening") as error:
        load_redaction_values(source)

    message = str(error.value)
    assert opened_secret not in message
    assert replacement_secret not in message


def test_redaction_file_reads_validated_descriptor_without_reopening_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in scrub_module._PROVIDER_VALUE_KEYS:
        monkeypatch.delenv(key, raising=False)
    secret = "descriptor-redaction-value-663301"
    source = tmp_path / "redactions.json"
    source.write_text(json.dumps([secret]))
    source.chmod(0o600)
    original_read_text = Path.read_text

    def reject_path_reopen(path: Path, *args, **kwargs):
        if path == source:
            raise AssertionError("validated redaction path was reopened")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_path_reopen)

    assert load_redaction_values(source) == (secret,)


def test_redaction_file_rejects_oversize_payload_without_leaking_value(
    tmp_path,
) -> None:
    secret_prefix = "oversize-redaction-value-884412"
    source = tmp_path / "redactions.json"
    source.write_text(json.dumps([secret_prefix + ("x" * 1024 * 1024)]))
    source.chmod(0o600)

    with pytest.raises(ValueError, match="too large") as error:
        load_redaction_values(source)

    assert secret_prefix not in str(error.value)


def test_redaction_file_rejects_foreign_owner_without_leaking_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "foreign-owner-redaction-value-552190"
    source = tmp_path / "redactions.json"
    source.write_text(json.dumps([secret]))
    source.chmod(0o600)
    real_fstat = os.fstat

    def foreign_owner(descriptor: int) -> SimpleNamespace:
        metadata = real_fstat(descriptor)
        return SimpleNamespace(
            st_mode=metadata.st_mode,
            st_uid=os.getuid() + 1,
            st_size=metadata.st_size,
            st_dev=metadata.st_dev,
            st_ino=metadata.st_ino,
        )

    monkeypatch.setattr(scrub_module.os, "fstat", foreign_owner)

    with pytest.raises(PermissionError, match="current user") as error:
        load_redaction_values(source)

    assert secret not in str(error.value)


def test_redaction_file_invalid_json_error_does_not_echo_value(tmp_path: Path) -> None:
    secret = "malformed-redaction-value-441089"
    source = tmp_path / "redactions.json"
    source.write_text(f'["{secret}"')
    source.chmod(0o600)

    with pytest.raises(ValueError, match="not valid JSON") as error:
        load_redaction_values(source)

    assert secret not in str(error.value)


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
        files("ge_cli_core")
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
