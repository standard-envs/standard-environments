"""Focused API tests for streamed ATIF trajectory downloads."""

from __future__ import annotations

import json
import os

from test_trial_artifacts_api import _private

import ge_api.services.trial_artifacts as trial_artifacts
from ge_api.services.trial_artifacts import (
    _LocalFile,
    _scrubbed_json_file_chunks,
)


def test_trajectory_json_stream_preserves_a_large_tool_free_document(
    tmp_path, monkeypatch
) -> None:
    """A large tool-free trajectory stays intact through the structured scrub, its
    size, read and flush cut by 256 so it still spans nine reads."""
    from ge_cli_core.scrubber import Scrubber

    scale = 256
    reads = trial_artifacts._DOWNLOAD_READ_BYTES // scale
    monkeypatch.setattr(trial_artifacts, "_DOWNLOAD_READ_BYTES", reads)
    monkeypatch.setattr(
        trial_artifacts, "_FLUSH_CHARS", trial_artifacts._FLUSH_CHARS // scale
    )
    target_size = 8_469_464 // scale
    steps = [
        {"step_id": index, "source": "agent", "message": "x" * 1_000}
        for index in range(8_000 // scale)
    ]
    document = {"agent": {"tool_definitions": []}, "steps": steps}
    encoded = json.dumps(document, separators=(",", ":")).encode()
    steps[-1]["message"] += "x" * (target_size - len(encoded))
    expected = json.dumps(document, separators=(",", ":")).encode()
    assert len(expected) == target_size
    path = tmp_path / "trajectory.json"
    path.write_bytes(expected)
    _private(path)
    descriptor = os.open(path, os.O_RDONLY)
    opened = _LocalFile(descriptor, os.fstat(descriptor))
    credential = json.dumps(
        {
            "refresh_token": "saved-composite-token",
            "account": "acct-1",
            "email": "someone@example.com",
        }
    )
    stream = _scrubbed_json_file_chunks(
        opened, Scrubber([credential]), preserve_atif_structure=True
    )
    result = "".join(stream)
    assert json.loads(result) == document


def test_parameter_schema_pre_scan_accepts_fragmentless_uri_and_rejects_duplicates(
    tmp_path,
) -> None:
    """The pre-scan accepts either Draft 3 URI but rejects duplicate declarations."""
    document = (
        '{"agent":{"tool_definitions":['
        '{"type":"function","function":{"parameters":'
        '{"$schema":"http://json-schema.org/draft-03/schema"}}},'
        '{"type":"function","function":{"parameters":'
        '{"$schema":"http://json-schema.org/draft-03/schema#",'
        '"$schema":"http://json-schema.org/draft-07/schema#"}}}'
        ']},"steps":[]}'
    )
    path = tmp_path / "trajectory.json"
    path.write_text(document)
    descriptor = os.open(path, os.O_RDONLY)
    opened = _LocalFile(descriptor, os.fstat(descriptor))

    try:
        assert trial_artifacts._draft3_schema_flags(opened) == [True, False]
    finally:
        opened.close()
