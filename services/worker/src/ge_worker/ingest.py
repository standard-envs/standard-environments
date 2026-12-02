"""Results ingestion -- moved to `ge_api.services.results`.

The implementation is unchanged; only its address is. It imports nothing from
the worker and everything from `ge_api.db.tables`, so it was already an API
concern living in the worker's package, and that placement had started to cost
something real: the corpus ingest (SPEC 8.6) needs to write the same trial and
job rows from `ge_api`, and `ge-worker` depends on `ge-api`, so importing back
the other way would have made a cycle. The alternative was a second
implementation of trial ingest, which is the outcome this codebase spends most
of its comments avoiding.

This module stays as a re-export because the worker is the primary caller and
`from ge_worker.ingest import ingest_job_result` reads correctly at its call
site in `service.py`. Nothing here should grow; new results-ingestion code goes
in `ge_api.services.results`.
"""

from __future__ import annotations

from ge_api.services.results import (
    IngestSummary,
    ingest_job_result,
    ingest_trial_result,
    read_trial_results,
    record_job_spend_without_result,
)

__all__ = [
    "IngestSummary",
    "ingest_job_result",
    "ingest_trial_result",
    "read_trial_results",
    "record_job_spend_without_result",
]
