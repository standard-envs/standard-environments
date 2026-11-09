"""Fails on any committed recording that holds a credential, encoded Gmail bodies included."""

import base64
import json
from collections.abc import Iterator

import pytest
from alert_triage.redact import redact, redact_json
from at_support import DATA

CASES = DATA


def _texts(value: object) -> Iterator[str]:
    """Yield every string in a recording, plus the decoded form of Gmail's base64 fields."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("data", "raw") and isinstance(item, str):
                yield base64.urlsafe_b64decode(item + "=" * (-len(item) % 4)).decode(errors="replace")
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, str):
        yield value


def leaks(recording: object) -> bool:
    """Say whether masking would change the recording, by key name or by shape."""
    return redact_json(recording) != recording or any(redact(text) != text for text in _texts(recording))


def test_the_guard_catches_a_secret_by_key_name_and_by_shape():
    """The guard catches a secret by key name and by shape."""
    assert leaks({"password": "hunter2"})
    assert leaks({"note": "Bearer " + "abcdEFGH1234" * 3})
    assert not leaks({"token": "[redacted]", "note": "fine"})


@pytest.mark.parametrize("path", sorted(CASES.rglob("*.json")), ids=lambda p: str(p.relative_to(CASES)))
def test_a_recording_holds_no_credential(path):
    """A recording holds no credential."""
    assert not leaks(json.loads(path.read_text())), "clean it with scripts/redact_recording.py"
