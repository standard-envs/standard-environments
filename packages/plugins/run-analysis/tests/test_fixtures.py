"""The recorded responses the other tests stand on keep the platform's shape and hold no key."""

from __future__ import annotations

import json
import re

from ra_test_support import DATASET, EARLY, TRIAL_PASSED_ONCE, WORLD

#: Keys the 2026-10-07 probe note lists per route, the ones this plugin reads.
EXPECTED = {
    f"/run-groups?dataset_id={DATASET}&limit=100&offset=0": {"items", "total", "limit", "offset"},
    f"/run-groups/{EARLY}": {"group_id", "dataset_id", "custom_benchmark_id", "created_at", "targets", "children"},
    f"/run-groups/{EARLY}/lineage?limit=200": {"items", "total", "limit", "next_cursor"},
    f"/trials/{TRIAL_PASSED_ONCE}": {
        "trial_id",
        "job_id",
        "task_id",
        "task_name",
        "agent_name",
        "model_name",
        "exception_type",
        "reward",
        "rewards",
        "attempt_outcome",
        "score_reason",
        "started_at",
    },
    f"/trials/{TRIAL_PASSED_ONCE}/files": {"files", "truncated", "directories"},
}


def test_recorded_responses_keep_the_keys_the_plugin_reads():
    """Recorded responses keep the keys the plugin reads."""
    for route, keys in EXPECTED.items():
        assert keys <= set(WORLD[route]), route
    lineage_row = WORLD[f"/run-groups/{EARLY}/lineage?limit=200"]["items"][0]
    assert {
        "task_id",
        "target_ordinal",
        "sample_ordinal",
        "attempt_number",
        "job_id",
        "status",
        "failure_reason",
    } <= set(lineage_row)
    job = next(value for key, value in WORLD.items() if key.startswith("/jobs/"))
    assert {"job_id", "task_id", "status", "trial_ids", "failure_reason", "last_error", "started_at"} <= set(job)
    file_row = WORLD[f"/trials/{TRIAL_PASSED_ONCE}/files"]["files"][0]
    assert set(file_row) == {"path", "media_type", "size_bytes", "modified_at", "previewable", "downloadable"}
    task = next(value for key, value in WORLD.items() if key.startswith("/tasks/"))
    assert {"task_id", "org", "name", "capabilities"} <= set(task)
    assert {"key", "label", "primary"} <= set(task["capabilities"][0])


def test_recorded_responses_hold_no_key_and_no_home_path():
    """Recorded responses hold no key and no home path."""
    text = json.dumps(WORLD)
    assert not re.search(r"ge-sk-[A-Za-z0-9_-]{8,}", text)
    assert "/Users/" not in text
