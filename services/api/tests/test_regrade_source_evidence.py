"""Reading a Batch source's retained agent evidence for its regrades: one tree read,
storage outages against missing or malformed files, and failures stored later."""

from __future__ import annotations

import json

import pytest


def test_a_lock_read_outage_propagates_instead_of_reading_as_absent(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a missing, malformed or non-object lock reads as no digest; any other read
    error propagates, so ingest retries instead of storing an errored grade."""
    from ge_api.services import results
    from ge_api.services.results import _read_lock_digest

    lock = tmp_path / "lock.json"
    assert _read_lock_digest(lock) is None
    for malformed in ("{", "[]", "null", '{"task": []}'):
        lock.write_text(malformed)
        assert _read_lock_digest(lock) is None, malformed
    digest = "sha256:" + "a" * 64
    lock.write_text(json.dumps({"task": {"digest": digest}}))
    assert _read_lock_digest(lock) == digest

    def _dropped(*_args, **_kwargs) -> str:
        """Fail the read as a dropped storage connection does."""
        raise ConnectionError("tree store connection dropped")

    monkeypatch.setattr(results, "read_confined_text", _dropped)
    with pytest.raises(ConnectionError):
        _read_lock_digest(lock)


def test_a_multi_trial_sources_gateway_usage_proves_nothing() -> None:
    """The gateway logs per job key, so only a job that ran exactly one trial can own
    the calls that prove its agent ran."""
    from ge_api.services.regrade import source_agent_requests

    payload = {
        "_ge_gateway_usage": {"requests": 3, "failed_requests": 1, "scope": "job"}
    }

    assert source_agent_requests(payload, 1) == 2
    assert source_agent_requests(payload, 2) is None
    assert source_agent_requests(payload, None) is None


def test_a_single_trial_from_a_multi_trial_job_proves_nothing() -> None:
    """A one-element payload list is not proof of a one-trial job: only the caller's
    trial count admits a zero-counter source."""
    from ge_api.services.regrade import source_agent_trial_failure
    from ge_core.harbor.regrade_policy import SOURCE_AGENT_OUTCOME_UNKNOWN

    payload = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 3, "failed_requests": 1, "scope": "job"},
    }

    failure = source_agent_trial_failure([payload])

    assert failure is not None and failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN
    assert source_agent_trial_failure([payload], gateway_requests=2) is None
