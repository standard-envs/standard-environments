"""Delivery-deadline checks for services/worker/src/ge_worker/service.py."""

from datetime import UTC, datetime, timedelta

from ge_worker.service import EVENT_DELIVERY_SECONDS, JobService


def test_event_at_delivery_deadline_is_counted_as_missed() -> None:
    """A change at the deadline has exhausted the event delivery window."""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    changed_at = now - timedelta(seconds=EVENT_DELIVERY_SECONDS)
    assert JobService._event_lost(changed_at, now, "batch-events")
