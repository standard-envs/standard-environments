"""Time budgets for the calls the API waits on over the dataset queue (D7); the
orchestrator's workflows import them, so each is stated here once."""

from __future__ import annotations

from datetime import timedelta

#: The catalog-sync activity's bound; the caller waits 10 s longer, under the
#: tunnel's 100 s request limit.
CATALOG_SYNC_ACTIVITY_TIMEOUT = timedelta(seconds=80)
CATALOG_SYNC_TIMEOUT = CATALOG_SYNC_ACTIVITY_TIMEOUT + timedelta(seconds=10)
#: A full local sync of the 2026-12-05 extract (89 stored, 4 refused) took 7.6 s cold;
#: its 16,270,799 archive bytes uploaded from beast to the CAS bucket in 1.8 s
#: (9.2 MB/s), so 9.4 s end to end. Two minutes leaves about 12.7x.
MCP_CATALOG_SYNC_ACTIVITY_TIMEOUT = timedelta(minutes=2)
MCP_CATALOG_SYNC_TIMEOUT = MCP_CATALOG_SYNC_ACTIVITY_TIMEOUT + timedelta(seconds=10)
#: The submit-time registry probe, local or on the dataset worker; past it the
#: caller fails open.
IMAGE_LIVENESS_TIMEOUT = timedelta(seconds=30)

__all__ = [
    "CATALOG_SYNC_ACTIVITY_TIMEOUT",
    "CATALOG_SYNC_TIMEOUT",
    "MCP_CATALOG_SYNC_ACTIVITY_TIMEOUT",
    "MCP_CATALOG_SYNC_TIMEOUT",
    "IMAGE_LIVENESS_TIMEOUT",
]
