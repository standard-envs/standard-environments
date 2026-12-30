"""Where each hidden control is turned on: one row per deployment switch (rule 5).
The env templates are tested against these rows, and the API logs a row that is off."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

Scope = Literal["core", "api", "worker"]

#: The settings class each scope names, by its environment prefix.
ENV_PREFIXES: Mapping[Scope, str] = {
    "core": "GE_",
    "api": "GE_API_",
    "worker": "GE_WORKER_",
}


class SwitchIntent(StrEnum):
    """Which deployments set a switch."""

    REQUIRED = "required"
    PROD_ONLY = "prod-only"
    DEV_ONLY = "dev-only"
    #: Set in the hosted dataset worker's own env file; no API report expects it.
    DATASET_WORKER = "dataset-worker"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class DeploymentSwitch:
    """One setting a deployment sets to turn a control on, and where it is on."""

    scope: Scope
    #: Dotted path within the scope's settings, e.g. `runner.allowed_lanes`.
    field: str
    #: What the switch turns on, in plain words for the startup log.
    enables: str
    intent: SwitchIntent
    reason: str | None = None
    #: The exact template value, when it is not a secret or an estate identifier.
    prod_value: str | None = None
    #: How the value reads as on; None keeps the row out of the capability report.
    on: Callable[[Any], bool] | None = bool

    def __post_init__(self) -> None:
        """Refuse a row that is off somewhere without saying why."""
        if self.intent is not SwitchIntent.REQUIRED and not (self.reason or "").strip():
            raise ValueError(f"{self.env} is {self.intent.value} and must say why")

    @property
    def env(self) -> str:
        """The environment variable: the scope's prefix, nested with `__`."""
        return ENV_PREFIXES[self.scope] + "__".join(
            part.upper() for part in self.field.split(".")
        )

    def value(self, settings: Any) -> Any:
        """This row's field, read from its scope's settings object."""
        value = settings
        for part in self.field.split("."):
            value = getattr(value, part)
        return value

    def expected_on(self, *, local: bool) -> bool:
        """Whether a local (laptop) or hosted deployment should have it on."""
        if self.intent is SwitchIntent.REQUIRED:
            return True
        return self.intent is (
            SwitchIntent.DEV_ONLY if local else SwitchIntent.PROD_ONLY
        )


_R = SwitchIntent.REQUIRED

DEPLOYMENT_SWITCHES: tuple[DeploymentSwitch, ...] = (
    DeploymentSwitch(
        "core",
        "harness_versions_enabled",
        "the harness Version picker and launch-time version freeze",
        _R,
        prod_value="true",
    ),
    DeploymentSwitch(
        "core",
        "cheaperinference_byok_enabled",
        "BYOK discovery, custody and route activation",
        _R,
        prod_value="true",
    ),
    DeploymentSwitch(
        "core",
        "gcpbatch.reserve_first",
        "reserve-then-run placement on GCP Batch",
        _R,
        prod_value="true",
    ),
    DeploymentSwitch(
        "core",
        "gcpbatch.external_ip",
        "a temporary public address per GCP Batch VM, so its traffic skips Cloud NAT",
        _R,
        prod_value="true",
    ),
    DeploymentSwitch(
        "api",
        "image_liveness_check",
        "the submit-time image liveness probe",
        _R,
        prod_value="true",
    ),
    DeploymentSwitch(
        "worker",
        "max_launches_per_tick",
        "how many jobs one worker tick may launch",
        _R,
        prod_value="50",
        on=None,
    ),
    DeploymentSwitch(
        "core",
        "runner.allowed_lanes",
        "the lanes this deployment launches trials on",
        SwitchIntent.PROD_ONLY,
        reason="dev leaves it unset so every lane runs, docker included; "
        "the VM runs no trial itself",
        prod_value='["gcpbatch"]',
        on=None,
    ),
    DeploymentSwitch(
        "worker",
        "serves",
        "the task queues this worker polls",
        SwitchIntent.PROD_ONLY,
        reason="dev leaves it unset so one process serves all four; the VM serves "
        "no host queue, whose marker, locks and run trees sit on the worker's disk",
        prod_value='["shared","control","imports"]',
        on=None,
    ),
    DeploymentSwitch(
        "core",
        "cli_model_listing_enabled",
        "the main VM's CLI model listing sweep",
        SwitchIntent.PROD_ONLY,
        reason="vendor CLIs list only on the main VM; a laptop reads the same "
        "Cloud SQL rows and never runs one",
        prod_value="true",
    ),
    DeploymentSwitch(
        "worker",
        "usage_close_enabled",
        "the main VM's usage close sweep, shared usage views and spend alerts",
        SwitchIntent.PROD_ONLY,
        reason="only the main VM reads the lanes' phase reports and drains shared "
        "usage asks so it can alert on committed charges",
        prod_value="true",
    ),
    DeploymentSwitch(
        "core",
        "gcpbatch.events_topic",
        "Batch jobs publishing their state changes to Pub/Sub",
        SwitchIntent.PROD_ONLY,
        reason="only a stack with its own subscription names the topic; unset, "
        "the reconcile finds every Batch job end",
    ),
    DeploymentSwitch(
        "worker",
        "batch_events_subscription",
        "waking jobs from their Batch state-change messages",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages; unset, the reconcile finds every Batch job end",
    ),
    DeploymentSwitch(
        "worker",
        "run_events_subscription",
        "waking plugins, Task QA, trace conversions and Search v2 on Cloud Run ends",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages. Search v2 has a final deadline read, others reconcile",
    ),
    DeploymentSwitch(
        "worker",
        "relay_events_subscription",
        "waking open live trial streams from the relay bucket's object writes",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages; unset, an open stream updates only on job events",
    ),
    DeploymentSwitch(
        "worker",
        "plugin_batch_events_topic",
        "plugin runs on the Batch lane publishing their state changes to Pub/Sub",
        SwitchIntent.PROD_ONLY,
        reason="only a stack with its own subscription names the topic; unset, "
        "the reconcile finds every plugin Batch job end",
    ),
    DeploymentSwitch(
        "worker",
        "plugin_batch_events_subscription",
        "waking plugin runs on the Batch lane from their state-change messages",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages; unset, the reconcile finds every plugin Batch job end",
    ),
    DeploymentSwitch(
        "worker",
        "refinement_events_subscription",
        "ending refinement jobs and booking their machine time from their messages",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages; unset, the reconcile finds every refinement job's end",
    ),
    DeploymentSwitch(
        "worker",
        "gateway_calls_subscription",
        "indexing gateway call records from the call-records bucket's object writes",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages; unset, records stay in GCS unindexed",
    ),
    DeploymentSwitch(
        "worker",
        "plugin_trigger_project",
        "starting plugin runs from their triggers' Pub/Sub messages",
        SwitchIntent.PROD_ONLY,
        reason="a laptop pulling production's subscription would take its "
        "messages and start runs from them; unset, no trigger is consumed",
    ),
    DeploymentSwitch(
        "worker",
        "build_events_recovery_topic",
        "repairing missed runner-build notifications",
        SwitchIntent.PROD_ONLY,
        reason="only the deployment's worker publishes its recovery hints",
    ),
    DeploymentSwitch(
        "api",
        "image_liveness_via_dataset_queue",
        "image liveness probes on beast's dataset worker",
        SwitchIntent.PROD_ONLY,
        reason="the VM has no docker and no ssh to beast; dev probes over ssh",
        prod_value="true",
    ),
    DeploymentSwitch(
        "api",
        "image_build_host",
        "dataset image builds and probes over ssh",
        SwitchIntent.DEV_ONLY,
        reason="an ssh build host; the VM probes through beast's dataset worker",
    ),
    DeploymentSwitch(
        "api",
        "dataset_catalog_root",
        "the local dataset catalog checkout",
        SwitchIntent.DEV_ONLY,
        reason="the catalog checkout lives on beast; the VM never reads it",
        on=None,
    ),
    DeploymentSwitch(
        "core",
        "deployment_name",
        "which job rows this stack owns",
        SwitchIntent.DEV_ONLY,
        reason="names a laptop's own job rows; prod's deployment is its environment",
        on=None,
    ),
    DeploymentSwitch(
        "core",
        "search_v2_build_enabled",
        "requesting Search v2 index builds on Cloud Run",
        SwitchIntent.OFF,
        reason="off until the builder grants and reconciled release image are verified",
    ),
    DeploymentSwitch(
        "core",
        "temporal.dataset_auto_publish_images",
        "automatic dataset image publication",
        SwitchIntent.OFF,
        reason="off until image builds are isolated (ticket 175)",
    ),
    DeploymentSwitch(
        "core",
        "gcpbatch.require_task_runtime_metadata",
        "refusing tasks without indexed runtime facts",
        SwitchIntent.OFF,
        reason="a temporary compatibility gate, on in no deployment",
    ),
    DeploymentSwitch(
        "api",
        "zero_enabled",
        "prepared-read synchronization",
        SwitchIntent.OFF,
        reason="optional prepared-read synchronization; REST remains available "
        "without activation",
    ),
    DeploymentSwitch(
        "api",
        "dataset_reuse_predecessor",
        "reuse of verified predecessor objects on the dataset worker",
        SwitchIntent.DATASET_WORKER,
        reason="added by hand to the dataset worker's env file; the API never reads it",
        prod_value="true",
    ),
    DeploymentSwitch(
        "api",
        "database_echo",
        "SQL echo",
        SwitchIntent.OFF,
        reason="debug output, never deployed",
    ),
)

__all__ = [
    "DEPLOYMENT_SWITCHES",
    "ENV_PREFIXES",
    "DeploymentSwitch",
    "SwitchIntent",
]
