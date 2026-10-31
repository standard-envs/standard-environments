"""Retained authority JSON safety, encoding and valid-value parity contracts."""

import json

import pytest
from human_review_artifact_fixtures import bundle, descriptor, digest, resolved

from ge_api.services import human_review_artifacts as review

_RECORDS = ("edits.json", "proof.json", "finished.json", "result.json", "manifest.json")
_ENCODINGS = (
    "utf-8",
    "utf-8-sig",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "utf-32",
    "utf-32-le",
    "utf-32-be",
)


def _record_path(trial, output, record):
    """Select the same native authority records the preparation path consumes."""
    if record == "result.json":
        return trial / record
    if record == "manifest.json":
        return trial / "artifacts" / record
    return output / record


def _replace_record(trial, output, record, fragment):
    """Append one optional JSON member and repair the authored raw completion proof."""
    target = _record_path(trial, output, record)
    value = json.loads(target.read_bytes())
    member = value[0] if isinstance(value, list) else value
    member.update(json.loads(fragment))
    target.write_bytes(json.dumps(value, ensure_ascii=True).encode())
    if record in {"edits.json", "finished.json"}:
        proof_path = output / "proof.json"
        proof = json.loads(proof_path.read_bytes())
        proof["output_sha256"][record] = digest(target.read_bytes())
        proof_path.write_bytes(json.dumps(proof).encode())


@pytest.mark.parametrize("record", _RECORDS)
@pytest.mark.parametrize(
    "fragment",
    [
        b'{"optional":"\\ud800"}',
        b'{"optional":"\\udfff"}',
        b'{"\\ud800":"value"}',
        b'{"\\udfff":"value"}',
    ],
)
def test_surrogates_are_named_refusals_in_every_authority_record(
    tmp_path, record, fragment
):
    """An escaped lone surrogate cannot become a late UTF-8 serialization failure."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    _replace_record(trial, output, record, fragment)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_json"


@pytest.mark.parametrize("record", _RECORDS)
def test_scalar_unicode_and_literal_escape_survive_authority_records(tmp_path, record):
    """Paired escapes and literal backslash-u prose retain decoded values."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    _replace_record(
        trial,
        output,
        record,
        b'{"unicode":{"astral":"\\ud83d\\ude42","literal":"\\\\ud800"}}',
    )
    prepared = review.prepare_review_artifacts(source, descriptor())
    if record == "edits.json":
        assert prepared.changes["unicode"] == {
            "astral": "\U0001f642",
            "literal": "\\ud800",
        }
    assert prepared.boundary_evidence["result_sha256"] == digest(
        (trial / "result.json").read_bytes()
    )


def test_shallow_node_limit_refuses_before_json_materialization(monkeypatch):
    """A small byte payload cannot allocate an unbounded shallow Python graph."""
    payload = b"[" + b",".join([b"0"] * 17) + b"]"
    monkeypatch.setattr(review, "MAX_JSON_STRUCTURE", 16, raising=False)

    def refuse_decode(*args, **kwargs):
        """Distinguish a predecode refusal from a postallocation node check."""
        raise AssertionError("over-budget source reached json.loads")

    monkeypatch.setattr(review.json, "loads", refuse_decode)
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(payload, "Changes")
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("record", _RECORDS)
def test_shallow_structure_limit_applies_to_every_authority_record(
    tmp_path, monkeypatch, record
):
    """Native result, mapping and authored proof records share one structure cap."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    fragment = b'{"wide":[' + b",".join([b"0"] * 2000) + b"]}"
    _replace_record(trial, output, record, fragment)
    monkeypatch.setattr(review, "MAX_JSON_STRUCTURE", 1024, raising=False)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


def test_structure_preflight_ignores_punctuation_and_escaped_quotes_in_strings(
    monkeypatch,
):
    """Quoted punctuation cannot consume a structural budget or change decoded JSON."""
    value = {"text": '{[,:]} "quoted" \\ escaped ' * 50, "nested": [1, True, None]}
    payload = json.dumps(value).encode()
    monkeypatch.setattr(review, "MAX_JSON_STRUCTURE", 16, raising=False)
    assert review._json(payload, "Changes") == value


@pytest.mark.parametrize("encoding", _ENCODINGS)
def test_preflight_preserves_stdlib_scalar_json_encoding_policy(monkeypatch, encoding):
    """Preflight retains the authority decoder's accepted source encodings."""
    value = {"text": 'braces [,] and quote " and snowman \u2603', "values": [1, 2]}
    payload = json.dumps(value, ensure_ascii=False).encode(encoding)
    monkeypatch.setattr(review, "MAX_JSON_STRUCTURE", 16, raising=False)
    assert review._json(payload, "Authority") == value


@pytest.mark.parametrize(
    "encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"]
)
def test_explicit_endian_boms_preserve_authority_decoding(encoding):
    """Both byte orders retain BOM detection and quoted punctuation handling."""
    value = {"text": '{[,:]} "☃"', "values": [1, 2]}
    payload = ("\ufeff" + json.dumps(value, ensure_ascii=False)).encode(encoding)
    assert review._json(payload, "Authority") == value


@pytest.mark.parametrize("encoding", _ENCODINGS)
@pytest.mark.parametrize("kind", ["array", "object"])
def test_encoded_wide_records_refuse_before_materialization(
    monkeypatch, encoding, kind
):
    """Both shallow container kinds are bounded after source encoding detection."""
    value = [0] * 17 if kind == "array" else {str(index): 0 for index in range(9)}
    payload = json.dumps(value).encode(encoding)
    monkeypatch.setattr(review, "MAX_JSON_STRUCTURE", 16, raising=False)

    def refuse_decode(*args, **kwargs):
        """Fail if the authoritative decoder starts allocating the JSON graph."""
        raise AssertionError("over-budget source reached json.loads")

    monkeypatch.setattr(review.json, "loads", refuse_decode)
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(payload, "Authority")
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("value", [[0] * 16, {str(index): 0 for index in range(8)}])
def test_structure_budget_accepts_exact_boundary(monkeypatch, value):
    """An authority record at the configured structural proxy cap stays valid."""
    monkeypatch.setattr(review, "MAX_JSON_STRUCTURE", 16, raising=False)
    assert review._json(json.dumps(value).encode(), "Authority") == value


@pytest.mark.parametrize("encoding", _ENCODINGS)
@pytest.mark.parametrize("fragment", ['"\\ud800"', '"\\udfff"', '{"\\ud800":0}'])
def test_surrogate_refusals_preserve_encoding_parity(encoding, fragment):
    """Lone decoded code units are refused identically for every source encoding."""
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(fragment.encode(encoding), "Authority")
    assert error.value.code == "invalid_json"
    assert str(error.value) == "Authority contains invalid Unicode"


@pytest.mark.parametrize("encoding", _ENCODINGS)
def test_paired_escapes_and_scalar_keys_keep_decoded_values(encoding):
    """Scalar keys, valid paired escapes and literal escape prose survive decoding."""
    payload = '{"\\ud83d\\ude42":{"literal":"\\\\ud800","scalar":"☃"}}'
    assert review._json(payload.encode(encoding), "Authority") == {
        "🙂": {"literal": "\\ud800", "scalar": "☃"}
    }


@pytest.mark.parametrize(
    "payload",
    [b'{"same":1,"same":2}', b'{"nested":{"a":1,"\\u0061":2}}'],
)
def test_duplicate_members_remain_invalid(payload):
    """Plain and escape-equivalent duplicate members retain their existing refusal."""
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(payload, "Authority")
    assert error.value.code == "invalid_json"


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
def test_nonfinite_numbers_remain_invalid(number):
    """Both nonstandard constants and overflowing valid literals remain refused."""
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(('{"nested":[' + number + "]}").encode(), "Authority")
    assert error.value.code == "invalid_json"


@pytest.mark.parametrize("containers,leaf", [(0, "0"), (64, "0"), (65, "")])
def test_root_zero_depth_boundary_is_preserved(containers, leaf):
    """Depth 64 values and empty containers at that depth preserve existing validity."""
    payload = ("[" * containers + leaf + "]" * containers).encode()
    value = review._json(payload, "Authority")
    for _ in range(containers - (not leaf)):
        assert isinstance(value, list) and len(value) == 1
        value = value[0]
    assert value == (0 if leaf else [])


@pytest.mark.parametrize("containers,leaf", [(65, "0"), (66, "")])
def test_values_past_depth_boundary_remain_refused(containers, leaf):
    """Nonempty and empty container nesting retain the root-depth-zero refusal."""
    payload = ("[" * containers + leaf + "]" * containers).encode()
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(payload, "Authority")
    assert error.value.code == "resource_limit"


def test_excessive_container_depth_refuses_before_materialization(monkeypatch):
    """The source nesting bound also applies before the JSON graph is allocated."""
    payload = b"[" * 66 + b"]" * 66

    def refuse_decode(*args, **kwargs):
        """Fail if excessive source nesting reaches the JSON decoder."""
        raise AssertionError("over-depth source reached json.loads")

    monkeypatch.setattr(review.json, "loads", refuse_decode)
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(payload, "Authority")
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("payload", [b'"\xff"', b'"\xe2\x98"', b'{"bad":'])
def test_invalid_encoding_and_json_use_safe_refusals(payload):
    """Malformed source bytes and JSON keep a fixed public invalid-JSON reason."""
    with pytest.raises(review.ReviewArtifactError) as error:
        review._json(payload, "Authority")
    assert error.value.code == "invalid_json"
    assert str(error.value) == "Authority is not valid JSON"
