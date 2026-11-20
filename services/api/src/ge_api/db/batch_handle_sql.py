"""SQL predicates for the stored Batch handle contract."""

from typing import Any

import sqlalchemy as sa

from ge_core.gcp_batch.handle import GcpBatchHandle

_PARKED_FIELD = "user_paused_at"
_PARKED_KEY = (
    GcpBatchHandle.model_fields[_PARKED_FIELD].serialization_alias or _PARKED_FIELD
)


def batch_handle_parked(handle: sa.ColumnElement[Any]) -> sa.ColumnElement[bool]:
    """A Batch handle has confirmed that the trial is parked."""
    return handle[_PARKED_KEY].astext.is_not(None)
