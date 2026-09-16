"""The Studio lane reservation key on `harbor_job_config` (ticket 415 layer 3):
shared by the API's submit/retry/clone paths and the worker's admission."""

from __future__ import annotations

from typing import Any

#: The worker stamps this at claim time (`ge_worker.studio_admission.reserve_lanes`);
#: it is never routing intent a caller states or a retry inherits.
LANE_RESERVATION_KEY = "n_concurrent_trials"


def strip_lane_reservation(config: dict[str, Any]) -> dict[str, Any]:
    """A retry/regrade clone gets its own admission decision; the source
    job's reservation is not routing intent to inherit."""
    return {key: value for key, value in config.items() if key != LANE_RESERVATION_KEY}
