"""Check the evidence boundary using the two shapes written by RewardKit."""

from ge_api.services.history_score import history_score
from ge_cli_core.job_history import job_trials


def test_history_is_limited_to_direct_job_children():
    """A copied result in an artifact must never create another round."""
    paths = [
        "jobs/j/a/result.json",
        "jobs/j/b/verifier/reward.json",
        "jobs/j/a/artifacts/nested/result.json",
        "jobs/j/result.json",
        "jobs/j/a/agent/lead/trajectory.json",
        "jobs/other/t/lock.json",
        "jobs/partial/t/agent/member/trajectory.json",
        "jobs/other/t/verifier/reward-details.json",
        "tests/x/result.json",
    ]
    assert job_trials(paths) == {"j": ("a", "b"), "other": ("t",), "partial": ("t",)}


def test_round_sum():
    """Sum rubric dimensions once, even with several criteria per dimension."""
    values = dict(closeout=1, communication=1, initialization=0, quality=1, shutdown=1)
    details = {
        name: {"score": value, "criteria": [{"value": 1}]}
        for name, value in values.items()
    }
    assert history_score(values, details, None) == (4, 5)
    assert history_score({"reward": 0.3333, "findings": 12}, {}, None) == (0.3333, 1)
    assert history_score({"found": 2, "missed": 3}, {}, None) is None
    assert history_score({"x": 0}, {"x": {"score": 0}}, None) == (0, 1)


def test_weighted_points():
    """Both snapshot and grouped RewardKit evidence carry original point weights."""
    rows = [
        {"group": "quality", "weight": 75, "value": 0.5},
        {"group": "review", "weight": 25, "value": 1},
    ]
    values = {"quality": 0.5, "review": 1, "reward": 0.625}
    details = {
        str(r["group"]): {"components": [{"detail": {"criteria": [r]}}]} for r in rows
    }
    assert history_score(values, {}, rows) == (62.5, 100)
    assert history_score(values, details, None) == (62.5, 100)
    assert history_score({**values, "reward": 0.8}, details, None) is None
    assert history_score({}, details, None) is None
    assert history_score({"quality": 0.5, "review": 1}, details, None) is None


async def test_job_projection_keeps_grade_lineage_and_drops_copied_cost():
    """Two trials in one job must not expose each other's artifacts."""
    import json
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.task_history import read_attempt
    from ge_core.layer_manifest import LayerEntry, decode_layer_manifest, digest_bytes

    source = str(uuid4())
    documents = {
        "result.json": {
            "id": str(uuid4()),
            "agent_result": {"cost_usd": 11.4},
            "verifier_result": {"rewards": {"x": 1}},
        },
        "verifier/reward-details.json": {"x": {"score": 1}},
        "lock.json": {"source_trial": {"action": "regrade", "trial_id": source}},
    }
    storage = AsyncMock()
    blobs = {
        digest_bytes(json.dumps(v).encode()): json.dumps(v).encode()
        for v in documents.values()
    }
    storage.get_prefix.side_effect = lambda key, _size: blobs[key]
    entries = [
        LayerEntry("jobs/j/first/" + path, digest_bytes(data), len(data), mode=0o644)
        for path, value in documents.items()
        if (data := json.dumps(value).encode())
    ]
    entries.append(
        LayerEntry("jobs/j/second/result.json", digest_bytes(b"{}"), 2, mode=0o644)
    )
    attempt = await read_attempt(storage, entries, "j", "first", ("first", "second"))
    assert attempt.evidence.authority == "legacy_unverified"
    assert attempt.evidence.reward_details == {"x": {"score": 1}}
    assert attempt.provenance["parent"] == source
    assert attempt.payload["agent_result"] is None
    assert attempt.payload["verifier_result"]["rewards"] == {"x": 1, "reward": 1}
    assert all(
        e.path.startswith("first") for e in decode_layer_manifest(attempt.manifest)
    )


async def test_history_is_scoped_to_owner_and_version_family():
    """A guessed source UUID from another owner must never target their trial."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import pytest

    from ge_api.db.tables import Task
    from ge_api.services.task_history import _identity, import_history
    from ge_core.ports.identity import Principal, Role

    task = Task(org="team", name="task", contributor_id="one")
    source = str(uuid4())
    assert _identity("one", task, source) != _identity("two", task, source)
    with pytest.raises(ValueError, match="belong"):
        await import_history(
            AsyncMock(),
            AsyncMock(),
            Principal(user_id="two", role=Role.CONTRIBUTOR),
            task,
            [],
        )
