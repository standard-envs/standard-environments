"""Public scrubber composition preserves the canonical union's credential policy."""

import json

import pytest
from secret_scan_support import BLOB_TOKENS, blob_around, rollout_line

from ge_core.scrubber import Scrubber, scrub, scrub_structure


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


#: The blob tokens the shared policy names; `github_pat_` is an upload-scan shape only.
POLICY_TOKENS = [t for t in BLOB_TOKENS if not t.startswith("github_pat_")]


@pytest.mark.parametrize("token", POLICY_TOKENS)
def test_a_token_shape_inside_an_opaque_blob_is_left_alone(token):
    """Scrubbing a run file keeps a Codex reasoning blob whole: a token's characters
    inside base64url are not redacted, while the same token after `=` is."""
    line = rollout_line(blob_around(token))
    assert scrub(line) == line
    assert token not in scrub("HF_TOKEN=" + token + " rest")
