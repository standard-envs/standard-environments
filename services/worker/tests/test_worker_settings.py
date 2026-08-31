"""Worker retry configuration keeps durable schedules operationally bounded."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ge_worker.settings import WorkerSettings


def test_retry_backoff_defaults_to_thirty_seconds() -> None:
    assert WorkerSettings().retry_backoff_seconds == 30


def test_retry_backoff_accepts_immediate_and_one_day_boundaries() -> None:
    assert WorkerSettings(retry_backoff_seconds=0).retry_backoff_seconds == 0
    assert WorkerSettings(retry_backoff_seconds=86_400).retry_backoff_seconds == 86_400


def test_retry_backoff_rejects_negative_values() -> None:
    with pytest.raises(ValidationError) as caught:
        WorkerSettings(retry_backoff_seconds=-1)
    assert caught.value.errors()[0]["loc"] == ("retry_backoff_seconds",)
    assert caught.value.errors()[0]["msg"] == (
        "Input should be greater than or equal to 0"
    )


@pytest.mark.parametrize("retry_backoff_seconds", [86_401, 10**20])
def test_retry_backoff_rejects_values_above_one_day(
    retry_backoff_seconds: int,
) -> None:
    with pytest.raises(ValidationError) as caught:
        WorkerSettings(retry_backoff_seconds=retry_backoff_seconds)
    assert caught.value.errors()[0]["loc"] == ("retry_backoff_seconds",)
    assert caught.value.errors()[0]["msg"] == (
        "Input should be less than or equal to 86400"
    )
