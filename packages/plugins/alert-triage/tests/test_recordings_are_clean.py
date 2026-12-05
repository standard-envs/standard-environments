"""Fails on any committed recording that holds a credential, encoded Gmail bodies included."""

import base64
import json
import re
from collections.abc import Iterator
from pathlib import Path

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


def _recordings(path: Path) -> list[object]:
    """A recording file's documents: its one JSON value, or each line of a JSON Lines request log."""
    text = path.read_text()
    return [json.loads(line) for line in text.splitlines() if line] if path.suffix == ".jsonl" else [json.loads(text)]


def test_the_guard_reads_every_line_of_a_json_lines_log(tmp_path):
    """A credential on any line of a request log is caught, not only a whole-file JSON value."""
    log = tmp_path / "calls.jsonl"
    log.write_text('{"note": "fine"}\n{"password": "hunter2"}\n')
    assert [leaks(doc) for doc in _recordings(log)] == [False, True]


@pytest.mark.parametrize(
    "path", sorted([*CASES.rglob("*.json"), *CASES.rglob("*.jsonl")]), ids=lambda p: str(p.relative_to(CASES))
)
def test_a_recording_holds_no_credential(path):
    """A recording holds no credential."""
    assert not any(leaks(doc) for doc in _recordings(path)), "clean it with scripts/redact_recording.py"


@pytest.mark.parametrize("name", ["message-gcp-0.oex726qkyyoz.json", "message-gcp-0.oeyzh6b8vbkd.json"])
def test_sta407_gmail_recordings_scrub_verp_bounce_addresses(name: str) -> None:
    """Google Cloud Alerting VERP bounce local-parts encode the recipient and must be scrubbed in new recordings."""
    text = (CASES / "gmail" / name).read_text(encoding="utf-8")
    bounces = re.findall(r"([A-Za-z0-9._%+-]+)@alertmanager-cloud-prod\.bounces\.google\.com", text, flags=re.I)
    assert bounces and all(local.startswith("scrubbed-bounce-") for local in bounces), bounces
