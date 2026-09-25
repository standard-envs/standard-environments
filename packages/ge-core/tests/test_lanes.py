"""Lane facts are rows, and every runner environment has exactly one."""

from __future__ import annotations

import importlib
from enum import StrEnum

import pytest

import ge_core.config
import ge_core.lanes
from ge_core.config import RunnerEnvironment, TemporalSettings
from ge_core.lanes import (
    LANES,
    REMOTE_PHASE_LANES,
    VM_LANES,
    WORKER_LOCAL_ENVIRONMENTS,
    QueueScope,
    lane,
    task_queue_for,
)


def test_every_runner_environment_has_one_lane_row() -> None:
    assert set(LANES) == set(RunnerEnvironment)
    assert all(spec.environment is key for key, spec in LANES.items())


def test_a_runner_environment_without_a_row_refuses_at_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Extended(StrEnum):
        DOCKER = "docker"
        GKE = "gke"
        GCPBATCH = "gcpbatch"
        AWSBATCH = "awsbatch"
        MODAL = "modal"

    monkeypatch.setattr(ge_core.config, "RunnerEnvironment", Extended)
    try:
        with pytest.raises(RuntimeError, match="modal"):
            importlib.reload(ge_core.lanes)
    finally:
        monkeypatch.undo()
        importlib.reload(ge_core.lanes)


def test_local_lanes_run_on_their_host_and_hold_no_vm() -> None:
    for environment in ("docker", "gke"):
        spec = lane(environment)
        assert spec.queue_scope == QueueScope.HOST
        assert not spec.uses_vm
    assert {"docker", "gke"} == WORKER_LOCAL_ENVIRONMENTS


def test_batch_lanes_are_shared_and_count_against_the_vm_ceiling() -> None:
    for environment in ("gcpbatch", "awsbatch"):
        spec = lane(environment)
        assert spec.queue_scope == QueueScope.SHARED
        assert spec.uses_vm
    assert VM_LANES == REMOTE_PHASE_LANES == {"gcpbatch", "awsbatch"}


def test_only_aws_acquires_capacity_per_run_group() -> None:
    assert [spec.environment for spec in LANES.values() if spec.group_admission] == [
        RunnerEnvironment.AWSBATCH
    ]


def test_an_unknown_environment_is_refused() -> None:
    with pytest.raises(KeyError, match="modal"):
        lane("modal")


def test_host_lanes_run_on_this_hosts_queue_and_batch_lanes_share_one() -> None:
    temporal = TemporalSettings(local_task_queue="ge-runs-local-beast")
    assert task_queue_for("docker", temporal) == "ge-runs-local-beast"
    assert task_queue_for("gke", temporal) == "ge-runs-local-beast"
    assert task_queue_for("gcpbatch", temporal) == "ge-runs"
    assert task_queue_for("awsbatch", temporal) == "ge-runs"
    assert task_queue_for("docker", TemporalSettings()).startswith("ge-runs-local-")
