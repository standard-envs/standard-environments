"""Validate checkpoint event payloads before they reach stored sessions."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_api.task_qa_schemas import QaRuntimeEvent


@pytest.mark.parametrize("artifacts", [None, {}, "file", 1, True])
def test_checkpoint_rejects_non_array_artifacts(artifacts: object) -> None:
    """Malformed artifacts cannot reach the session or its history projection."""
    with pytest.raises(ValidationError, match="checkpoint artifacts must be an array"):
        QaRuntimeEvent(
            event_id=uuid4(), kind="checkpoint", payload={"artifacts": artifacts}
        )


@pytest.mark.parametrize(
    "item",
    [
        {},
        "native.jsonl",
        1,
        None,
        {"digest": "sha256:" + "a" * 64, "format": "native", "size_bytes": 128},
        {
            "path": "",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "size_bytes": 128,
        },
        {
            "path": 123,
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "size_bytes": 128,
        },
        {"path": "native.jsonl", "format": "native", "size_bytes": 128},
        {"path": "native.jsonl", "digest": "", "format": "native", "size_bytes": 128},
        {"path": "native.jsonl", "digest": 123, "format": "native", "size_bytes": 128},
        {
            "path": "native.jsonl",
            "digest": "not-a-digest",
            "format": "native",
            "size_bytes": 128,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 63,
            "format": "native",
            "size_bytes": 128,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "g" * 64,
            "format": "native",
            "size_bytes": 128,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "A" * 64,
            "format": "native",
            "size_bytes": 128,
        },
        {"path": "native.jsonl", "digest": "sha256:" + "a" * 64, "size_bytes": 128},
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "",
            "size_bytes": 128,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": 123,
            "size_bytes": 128,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "size_bytes": "128",
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "size_bytes": True,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "size_bytes": -1,
        },
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "size_bytes": 128,
            "atif_status": 123,
        },
    ],
)
def test_checkpoint_rejects_malformed_artifact_items(item: object) -> None:
    """Each checkpoint artifact must provide the fields conversation reads index."""
    with pytest.raises(ValidationError, match="checkpoint artifact"):
        QaRuntimeEvent(
            event_id=uuid4(), kind="checkpoint", payload={"artifacts": [item]}
        )


def test_checkpoint_accepts_omitted_and_ordered_artifacts() -> None:
    """A missing list stays optional and valid descriptors keep their order."""
    omitted = QaRuntimeEvent(event_id=uuid4(), kind="checkpoint")
    files = [
        {
            "path": "native.jsonl",
            "digest": "sha256:" + "a" * 64,
            "format": "native",
            "atif_status": "converted",
            "size_bytes": 128,
        },
        {
            "path": "native.jsonl.atif.json",
            "digest": "sha256:" + "b" * 64,
            "format": "atif",
            "size_bytes": 256,
        },
    ]
    event = QaRuntimeEvent(
        event_id=uuid4(), kind="checkpoint", payload={"artifacts": files}
    )
    assert omitted.payload == {}
    assert event.payload["artifacts"] == files


def test_other_events_keep_their_own_payloads() -> None:
    """The checkpoint constraint does not change other event kinds."""
    event = QaRuntimeEvent(
        event_id=uuid4(), kind="activity", payload={"artifacts": "status"}
    )
    assert event.payload["artifacts"] == "status"
