"""Complete JSON transport keeps compact byte parity and private bounded spools."""

import json
import os
import stat

import pytest
from human_review_artifact_fixtures import bundle, descriptor, resolved
from starlette.responses import JSONResponse

from ge_api.services import human_review_delivery as delivery
from ge_api.services.human_review_artifacts import prepare_review_artifacts


@pytest.mark.parametrize(
    "value",
    [
        {"srcdoc": ""},
        {"srcdoc": '"\\\b\f\n\r\t\x00é😀\u2028</script>' * 3000},
        {
            "changes": [None, True, False, 1, -7, 1.25, {"é😀": '\\"'}],
            "provenance": {"nested": [{"control": "\x1f"}]},
            "completion": {},
        },
    ],
)
def test_spool_preserves_exact_json_bytes_and_private_file_lifetime(tmp_path, value):
    """Unicode, escaping and nested values match the complete old JSON envelope."""
    expected = JSONResponse(value).body
    with delivery.json_spool(tmp_path) as handle:
        assert stat.S_IMODE(os.fstat(handle.fileno()).st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "review-delivery").stat().st_mode) == 0o700
        assert os.fstat(handle.fileno()).st_nlink == 0
        size = delivery.encode_json(value, handle, len(expected))
        assert size == len(expected)
        assert handle.read() == expected
        assert not list((tmp_path / "review-delivery").iterdir())
    assert handle.closed
    assert not list((tmp_path / "review-delivery").iterdir())


@pytest.mark.parametrize("minimal", [True, False])
def test_native_document_and_evidence_envelopes_fit_retained_size(tmp_path, minimal):
    """Actual producer fields dominate every complete selected response envelope."""
    source = tmp_path / "native/trial"
    changes = {"nested": ['é😀\x00\\"', {"host_evidence": "recorded"}]}
    bundle(
        source,
        original="" if minimal else "<p>Before</p>",
        revised="" if minimal else "<title>é😀'\"</title><p>After</p>",
        extras={"edits.json": json.dumps(changes).encode()},
    )
    prepared = prepare_review_artifacts(resolved(source), descriptor())
    payload = prepared.model_dump(mode="json")
    retained = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    responses = [
        *({"srcdoc": document} for document in payload["documents"].values()),
        {key: payload[key] for key in ("changes", "provenance", "completion")},
    ]
    assert set(payload["documents"]) == {"original", "revised", "redline"}
    assert payload["provenance"]["task_id"] == "generic/task"
    for response in responses:
        with delivery.json_spool(tmp_path) as handle:
            size = delivery.encode_json(response, handle, len(retained))
            assert size == len(JSONResponse(response).body) <= len(retained)
            assert handle.read() == JSONResponse(response).body


def test_encoding_slices_large_scalar_before_escaping(tmp_path, monkeypatch):
    """A worker never gives the JSON encoder an unbounded scalar string."""
    value = {"srcdoc": '😀"\\\n' * delivery.ENCODING_CHARS}
    expected = JSONResponse(value).body
    encode = delivery.json.JSONEncoder.encode
    lengths = []

    def bounded(encoder, item):
        """Observe real encoder arguments without replacing its escaping rules."""
        if isinstance(item, str):
            lengths.append(len(item))
        return encode(encoder, item)

    monkeypatch.setattr(delivery.json.JSONEncoder, "encode", bounded)
    with delivery.json_spool(tmp_path) as handle:
        delivery.encode_json(value, handle, len(expected))
        assert handle.read() == expected
    assert len(lengths) > 2
    assert max(lengths) <= delivery.ENCODING_CHARS


def test_encoding_refuses_excess_bytes_without_clipping(tmp_path):
    """An encoded-size violation is an explicit refusal with no excess spool bytes."""
    value = {"srcdoc": '"' * 20_000}
    limit = len(JSONResponse(value).body) - 1
    with delivery.json_spool(tmp_path) as handle:
        with pytest.raises(
            delivery.HumanReviewConflict, match="retained evidence size"
        ):
            delivery.encode_json(value, handle, limit)
        assert handle.tell() <= limit
