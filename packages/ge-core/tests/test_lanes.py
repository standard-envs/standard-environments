"""Lane facts are rows, and every runner environment has exactly one."""

from __future__ import annotations

import importlib
import json
from enum import StrEnum

import pytest
from pydantic import ValidationError

import ge_core.config
import ge_core.lanes
from ge_core.config import (
    RunnerEnvironment,
    RunnerSettings,
    Settings,
    TemporalSettings,
)
from ge_core.deployment_switches import DEPLOYMENT_SWITCHES
from ge_core.lanes import (
    LANES,
    REMOTE_PHASE_LANES,
    VM_LANES,
    WORKER_LOCAL_ENVIRONMENTS,
    QueueScope,
    finish_queue_for,
    host_task_queue,
    lane,
    task_queue_for,
)


def test_every_runner_environment_has_one_lane_row() -> None:
    assert set(LANES) == set(RunnerEnvironment)
    assert all(spec.environment is key for key, spec in LANES.items())


def test_a_runner_environment_without_a_row_refuses_at_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new `RunnerEnvironment` member with no `LaneSpec` row fails the import."""

    class Extended(StrEnum):
        DOCKER = "docker"
        GKE = "gke"
        GCPBATCH = "gcpbatch"
        MODAL = "modal"

    monkeypatch.setattr(ge_core.config, "RunnerEnvironment", Extended)
    try:
        with pytest.raises(RuntimeError, match="modal"):
            importlib.reload(ge_core.lanes)
    finally:
        monkeypatch.undo()
        importlib.reload(ge_core.lanes)


def test_local_lanes_run_on_their_host_and_hold_no_vm() -> None:
    """docker and gke are the host lanes: Harbor runs on the worker, with no VM."""
    for environment in ("docker", "gke"):
        spec = lane(environment)
        assert spec.queue_scope == QueueScope.HOST
        assert not spec.uses_vm
    assert {"docker", "gke"} == WORKER_LOCAL_ENVIRONMENTS


def test_batch_lanes_are_shared_and_count_against_the_vm_ceiling() -> None:
    """gcpbatch is the one shared lane: it holds a VM and ships its phase output."""
    spec = lane("gcpbatch")
    assert spec.queue_scope == QueueScope.SHARED
    assert spec.uses_vm
    assert VM_LANES == REMOTE_PHASE_LANES == {"gcpbatch"}


def test_the_retired_aws_batch_lane_is_no_runner_environment() -> None:
    """Retired 2026-10-02: a stale `awsbatch` selection is refused by name."""
    assert "awsbatch" not in {member.value for member in RunnerEnvironment}
    with pytest.raises(KeyError, match="awsbatch"):
        lane("awsbatch")


def test_the_retired_ec2_lane_is_no_runner_environment() -> None:
    """Retired 2026-10-05: it ran Harbor and kept each run's files on the worker."""
    assert "ec2" not in {member.value for member in RunnerEnvironment}
    with pytest.raises(KeyError, match="ec2"):
        lane("ec2")


def test_a_stale_ec2_lane_setting_is_refused_by_name() -> None:
    """A deployment still allowing `ec2` fails at startup, naming the value."""
    with pytest.raises(ValidationError, match="ec2"):
        RunnerSettings(allowed_lanes=["gcpbatch", "ec2"])
    assert "ec2" not in Settings.model_fields


@pytest.mark.parametrize("allowed", [None, ["gcpbatch"], ["docker", "gcpbatch"]])
def test_a_stored_retired_lane_is_refused_by_name_on_every_deployment(allowed) -> None:
    """A retry or regrade of an old `ec2` or `awsbatch` row asks here before it
    launches; unrestricted deployments accepted it and queued a job nothing ran."""
    runner = RunnerSettings(allowed_lanes=allowed)
    for retired in ("ec2", "awsbatch"):
        assert runner.lane_refusal(retired) == (
            f"the {retired} lane is retired: no worker runs it"
        )
    assert runner.lane_refusal("gcpbatch") is None


def test_an_unknown_environment_is_refused() -> None:
    with pytest.raises(KeyError, match="modal"):
        lane("modal")


def test_host_lanes_run_on_this_hosts_queue_and_batch_lanes_share_one() -> None:
    temporal = TemporalSettings()
    host = "ge-runs-local-beast"
    assert task_queue_for("docker", temporal, host) == host
    assert task_queue_for("gke", temporal, host) == host
    assert task_queue_for("gcpbatch", temporal, host) == "ge-runs"


def test_batch_lanes_finish_apart_and_host_lanes_stay_on_their_host() -> None:
    """A host lane's run tree is on that host's disk, so only its queue can read it."""
    temporal = TemporalSettings()
    assert finish_queue_for("gcpbatch", temporal) == "ge-finish"
    assert finish_queue_for("docker", temporal) is None


def test_a_host_lane_job_cannot_be_routed_without_a_host_queue() -> None:
    """A process that serves no host scope (the hosted control plane) has no host
    queue: routing a host-lane job there fails naming the lane, shared lanes route."""
    temporal = TemporalSettings()
    assert task_queue_for("gcpbatch", temporal, None) == "ge-runs"
    with pytest.raises(KeyError, match="docker.*host"):
        task_queue_for("docker", temporal, None)


def test_the_host_queue_follows_the_work_dir_not_the_hostname(
    tmp_path, monkeypatch
) -> None:
    """A laptop's hostname follows its network; a queue named after it strands
    every docker job the moment the next start polls a different name."""
    import socket

    temporal = TemporalSettings()
    monkeypatch.setattr(socket, "gethostname", lambda: "cafe-wifi")
    first = host_task_queue(temporal, tmp_path / "work")
    monkeypatch.setattr(socket, "gethostname", lambda: "home-wifi")

    assert host_task_queue(temporal, tmp_path / "work") == first
    assert first.startswith("ge-runs-local-")
    assert host_task_queue(temporal, tmp_path / "other") != first
    pinned = TemporalSettings(local_task_queue="ge-runs-local-beast")
    assert host_task_queue(pinned, tmp_path / "work") == "ge-runs-local-beast"


def lanes_run_on_the_worker(allowed: str) -> list[str]:
    """Lanes in a `GE_RUNNER__ALLOWED_LANES` value whose Harbor process, handle and
    output tree sit on the worker's own host."""
    return [
        name
        for name in json.loads(allowed)
        if lane(name).queue_scope != QueueScope.SHARED
    ]


def test_production_allows_no_lane_that_runs_on_the_control_plane() -> None:
    """The hosted worker only launches and polls: every lane production allows runs
    Harbor on a machine the lane starts. A host lane in that list is named."""
    row = next(
        row for row in DEPLOYMENT_SWITCHES if row.env == "GE_RUNNER__ALLOWED_LANES"
    )
    assert row.prod_value is not None

    assert lanes_run_on_the_worker(row.prod_value) == []
    assert lanes_run_on_the_worker('["gcpbatch","docker"]') == ["docker"]
