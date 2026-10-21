"""Bound complete prompt listings and share admission across all service callers."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException

MAX_TASK_MANIFESTS = 1_000
MAX_MANIFEST_READ_BYTES = 128 * 1024 * 1024 + 8
MAX_INSTRUCTION_PATH_JSON_BYTES = MAX_MANIFEST_READ_BYTES
MAX_LISTINGS_PER_USER = 2
MAX_LISTINGS_PER_PROCESS = 4
LISTING_ADMISSION_RESPONSES: dict[int | str, dict[str, str]] = {
    429: {"description": "Prompt listing is busy; retry shortly"},
}
FILE_ADMISSION_RESPONSES: dict[int | str, dict[str, str]] = {
    429: {"description": "Prompt preparation is busy; retry shortly"},
}
_listings_in_flight: dict[str, int] = {}


@contextmanager
def listing_slot(user_id: str) -> Iterator[None]:
    """Reject excess process-local work and retain admission until the caller exits."""
    held = _listings_in_flight.get(user_id, 0)
    if (
        held >= MAX_LISTINGS_PER_USER
        or sum(_listings_in_flight.values()) >= MAX_LISTINGS_PER_PROCESS
    ):
        raise HTTPException(
            429, "Prompt listing is busy; retry shortly", headers={"Retry-After": "30"}
        )
    _listings_in_flight[user_id] = held + 1
    try:
        yield
    finally:
        left = _listings_in_flight[user_id] - 1
        if left:
            _listings_in_flight[user_id] = left
        else:
            del _listings_in_flight[user_id]
