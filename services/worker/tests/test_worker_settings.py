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


def test_the_plugin_run_job_defaults_are_the_ones_terraform_creates() -> None:
    """The job name and region are not passed to the VM, so the defaults must be
    what infra/control-plane/dev creates."""
    import re
    from pathlib import Path

    dev = Path(__file__).resolve().parents[3] / "infra" / "control-plane" / "dev"
    job = re.search(
        r'resource "google_cloud_run_v2_job" "plugin_run" \{\s*name\s*=\s*"([^"]+)"\s*'
        r"location\s*=\s*var\.region",
        (dev / "plugin_run.tf").read_text(),
    )
    region = re.search(
        r'^region\s*=\s*"([^"]+)"', (dev / "dev.auto.tfvars").read_text(), re.M
    )
    assert job and region
    defaults = WorkerSettings.model_fields
    assert defaults["plugin_run_job"].default == job.group(1)
    assert defaults["plugin_run_region"].default == region.group(1)


def test_an_empty_plugin_run_job_or_region_keeps_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (PR 854): compose passes an empty value when the VM has no metadata
    for them; the worker then keeps its defaults instead of naming no job."""
    monkeypatch.setenv("GE_WORKER_PLUGIN_RUN_JOB", "")
    monkeypatch.setenv("GE_WORKER_PLUGIN_RUN_REGION", "")

    settings = WorkerSettings(_env_file=None)

    assert settings.plugin_run_job == "ge-plugin-run"
    assert settings.plugin_run_region == "us-east1"
