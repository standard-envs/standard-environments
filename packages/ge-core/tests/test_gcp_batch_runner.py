"""`GcpBatchRunner` against in-memory Batch and Secret Manager fakes.

No cloud credentials: the fakes record every request so the tests can assert
on the exact job spec the estate would receive.
"""

from __future__ import annotations

import asyncio
import errno
import importlib
import json
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from ge_core.adapters.factory import build_gcp_batch_runner
from ge_core.adapters.gcp_batch_runner import (
    JOB_LABEL,
    MANAGED_LABEL,
    PHASE_LABEL,
    GcpBatchClients,
    GcpBatchRefused,
    GcpBatchRunner,
    ReconcileReport,
    preflight_reasons,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import skill_reference, task_reference
from ge_core.config import GcpBatchSettings, Settings, StorageBackend, StorageSettings
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    FAILED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    GoogleBatchClient,
    GoogleSecretClient,
    ReservationHold,
)
from ge_core.gcp_batch.handle import (
    HANDLE_SCHEMA_VERSION,
    GcpBatchHandle,
    batch_job_id,
)
from ge_core.gcp_batch.manifest import (
    BUILT_AT_LABEL,
    GRADED_IN_PLACE,
    SOURCE_BRANCH_LABEL,
    SOURCE_COMMIT_LABEL,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseManifest,
    SecretPayload,
    manifest_object,
    usage_object,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore, NamedObjectMissing
from ge_core.gcp_batch.placement import (
    GLOBAL_CPUS_METRIC,
)
from ge_core.gcp_batch.registry import ImageMetadata
from ge_core.gcp_batch.testing import (
    CODE_WHEEL_NAME,
    DIGEST,
    IMAGE_PIN,
    PROJECT,
    REGION,
    SAME_PIN,
    WORKER_PIN,
    FakeBatch,
    FakeImages,
    FakeReservations,
    FakeSecrets,
    Harness,
    MemoryHandleStore,
    batch_settings,
    contract_for,
    image_labels,
)
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.harbor.batch_evidence import inspect_batch_runs
from ge_core.harbor.evidence import FilesystemEvidence
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import (
    LaunchRecord,
    RunHandle,
    RunStatus,
    RuntimeState,
    SettledPlacement,
)
from ge_core.retry_policy import retry_policy_row
from ge_core.runner_bootstrap import CODE_STORE_ENV, CODE_WHEELS_ENV
from ge_core.runner_code import CodeBundleUnavailable, CodeWheel, RunnerCode
from ge_core.runner_contract import (
    HARBOR_COMMIT_LABEL,
    REQUIREMENTS_LABEL,
)
from ge_core.runner_images import expected_entrypoint


class FreshFakeImages(FakeImages):
    """Model the registry resolver's fresh tag and exact-pin checks."""

    async def fresh_digest_for(self, reference: str) -> str:
        """Read a tag anew or confirm that an exact digest still exists."""
        if "@sha256:" in reference:
            await self.confirm(reference)
            return reference
        return await self.digest_for(reference)


class RecordingFreshImages(FreshFakeImages):
    """Record each registry operation under the launch task that made it."""

    def __init__(self, digest: str) -> None:
        """Initialize operation records and the standard compatible image."""
        super().__init__(digest)
        self.calls: dict[str, list[tuple[str, str]]] = defaultdict(list)

    def _record(self, operation: str, reference: str) -> None:
        """Associate a registry operation with its current launch task."""
        task = asyncio.current_task()
        name = task.get_name() if task is not None else "main"
        self.calls[name].append((operation, reference))

    async def fresh_digest_for(self, reference: str) -> str:
        """Record explicit fresh inspection before using the normal fake."""
        self._record("fresh_digest_for", reference)
        return await super().fresh_digest_for(reference)

    async def digest_for(self, reference: str) -> str:
        """Record mutable tag resolution on the adapter launch path."""
        self._record("digest_for", reference)
        return await super().digest_for(reference)

    async def confirm(self, reference: str) -> None:
        """Record an exact digest manifest check."""
        self._record("confirm", reference)
        await super().confirm(reference)

    async def metadata_for(self, reference: str) -> ImageMetadata:
        """Record the config read that returns OCI labels and entrypoint."""
        self._record("metadata_for", reference)
        return await super().metadata_for(reference)


async def _inspect_reason(
    runner: GcpBatchRunner, reference: str | None = None
) -> tuple[str | None, str | None]:
    """Expose one reason and the verified digest from the public probe result."""
    reasons, digest = await runner.inspect_runner_image(reference)
    return (reasons[0] if reasons else None), digest


class SimultaneousFailureBatch(FakeBatch):
    def __init__(self) -> None:
        super().__init__()
        self.fail_together = False
        self.arrived = 0
        self.release = asyncio.Event()

    async def get_job(self, name: str) -> BatchJobView:
        if not self.fail_together:
            return await super().get_job(name)
        self.arrived += 1
        if self.arrived == 2:
            self.release.set()
        await self.release.wait()
        raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")


class UnavailableChannelError(Exception):
    def code(self) -> object:
        return type("Status", (), {"name": "UNAVAILABLE"})()


class FailingNamedStore:
    def __init__(self, delegate: LocalNamedObjectStore) -> None:
        self.delegate = delegate
        self.read_error: Exception | None = None

    async def read(self, name: str) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        return await self.delegate.read(name)

    async def write(self, name: str, data: bytes) -> None:
        await self.delegate.write(name, data)

    async def exists(self, name: str) -> bool:
        return await self.delegate.exists(name)

    async def delete_prefix(self, prefix: str) -> int:
        return await self.delegate.delete_prefix(prefix)


def _as_settled(answer: int | SettledPlacement) -> SettledPlacement:
    return answer if isinstance(answer, SettledPlacement) else SettledPlacement(answer)


class RecordingObserver:
    def __init__(self, *, cancel: bool = False) -> None:
        self.cancel = cancel
        self.cancel_checks = 0
        self.events: list[tuple[object, ...]] = []
        #: (kind, phase) per event; the phase rides beside the tuple form above.
        self.phases: list[tuple[str, str]] = []
        #: `next_candidate_index` per ended event, in order.
        self.next_candidates: list[int | None] = []
        #: The (zone, machine_type) each ended event names, in order.
        self.ended_where: list[tuple[str | None, str | None]] = []
        #: What a shared group decision answers back, when it differs.
        self.answer: int | SettledPlacement | None = None
        #: What the group already sits at when a start is behind it.
        self.started_answer: int | SettledPlacement | None = None
        #: What a pre-create re-read of the decision returns.
        self.current_answer: int | SettledPlacement | None = None
        #: A confirmed zero wave `attempt_started` must return outright,
        #: same index or not — the real observer's fpFEQ veto contract.
        self.zero_wave_answer: SettledPlacement | None = None

    async def group_cancelled_at(self) -> datetime | None:
        """Keep group cancellation off by default."""
        return None

    async def group_paused_at(self) -> datetime | None:
        """Keep the test group unpaused."""
        return None

    async def cancel_requested(self) -> bool:
        self.cancel_checks += 1
        return self.cancel

    async def attempt_started(
        self,
        candidate_index: int,
        region: str,
        zone: str | None,
        machine_type: str,
        attempt: int,
        *,
        phase: str,
    ) -> None:
        self.events.append(
            ("started", candidate_index, region, zone, machine_type, attempt)
        )
        self.phases.append(("started", phase))
        if self.zero_wave_answer is not None:
            return self.zero_wave_answer
        if self.started_answer is None:
            return None
        settled = _as_settled(self.started_answer)
        reshaped = settled.candidate_index == candidate_index and (
            settled.machine_type not in (None, machine_type)
        )
        return (
            settled if settled.candidate_index > candidate_index or reshaped else None
        )

    async def attempt_ended(
        self,
        candidate_index: int,
        attempt: int,
        outcome: str,
        reason_code: str | None,
        *,
        phase: str,
        next_candidate_index: int | None = None,
        zone: str | None = None,
        machine_type: str | None = None,
    ) -> None:
        self.events.append(("ended", candidate_index, attempt, outcome, reason_code))
        self.phases.append(("ended", phase))
        self.next_candidates.append(next_candidate_index)
        self.ended_where.append((zone, machine_type))
        return None if self.answer is None else _as_settled(self.answer)

    async def current_placement(self) -> SettledPlacement | None:
        return None if self.current_answer is None else _as_settled(self.current_answer)

    def ended(self) -> list[tuple[object, ...]]:
        return [e for e in self.events if e[0] == "ended"]


class RecoveryHarness:
    """Two runners over one handle store: a stale worker and its replacement."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        clock: Callable[[], datetime] = lambda: datetime(2026, 8, 28, tzinfo=UTC),
    ) -> None:
        """Both runners rooted at *tmp_path*, reading time from *clock*."""
        self.stale = FakeBatch()
        self.fresh = FakeBatch()
        self.secrets = FakeSecrets()
        self.named = LocalNamedObjectStore(tmp_path / "named")
        self.stale_named = FailingNamedStore(self.named)
        self.cas = LocalFileStorage(tmp_path / "batch-cas")
        self.built = 0
        self.closed: list[str] = []
        self.delays: list[float] = []
        self.handles = MemoryHandleStore()
        self.runner = GcpBatchRunner(
            tmp_path / "runs",
            settings=batch_settings(),
            handles=self.handles,
            task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
            clients=self.clients,
            clock=clock,
            retry_sleep=self.sleep,
        )
        self.spec = Harness(tmp_path / "spec").spec()

    async def launch(self) -> RunHandle:
        """Deciding -> Creating: the first poll makes the Batch job (164)."""
        handle = await self.runner.submit(self.spec)
        return await self.runner.status(handle)

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)

    async def clients(self) -> GcpBatchClients:
        self.built += 1
        batch = self.stale if self.built == 1 else self.fresh
        named = self.stale_named if self.built == 1 else self.named

        async def close() -> None:
            self.closed.append("stale" if batch is self.stale else "fresh")

        return GcpBatchClients(
            batch=batch,
            secrets=self.secrets,
            named=named,
            tree_cas=self.cas,
            close=close,
        )


def _typed(handle: RunHandle) -> GcpBatchHandle:
    assert handle.external_ref is not None
    return GcpBatchHandle.model_validate_json(handle.external_ref)


async def test_a_batch_agent_entry_gets_only_its_own_compaction_values(
    tmp_path: Path,
) -> None:
    """The lane's own seam: what `GcpBatchRunner` writes, the VM's `_build_spec` reads
    and fills with the docker lane's code. goose is on (its real row), codex is off."""
    from ge_cli_core.credential_channel import RoleCredentialChannel
    from ge_cli_core.harbor.supervisor import _inject_channels
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.gcp_batch.runner import _build_spec, resolve_job_config
    from ge_core.harbor.provider_support import (
        compaction_setting_for,
        gateway_channel_for,
    )
    from ge_core.ports.gateway_route import GatewayRuntime

    h = Harness(tmp_path)
    goose = compaction_setting_for("goose")
    assert goose is not None
    model = "openai/self-hosted/qwen/qwen3.8-27b"
    # The config `task_job_config` freezes for this order on a self-hosted model.
    spec = h.spec().model_copy(
        update={
            "credential": None,
            "harbor_job_config": {
                "tasks": [{"path": task_reference(DIGEST)}],
                "agents": [
                    {"name": "goose", "model_name": model},
                    {"name": "codex", "model_name": model},
                ],
                "n_attempts": 1,
                "gateway_channel": gateway_channel_for("goose").as_mapping(),
                "gateway_compaction": {"goose": goose.as_mapping()},
            },
            "gateway_runtime": GatewayRuntime(
                key="sk-gw-runtime", base_url="https://gw.test", context_length=128_000
            ),
        }
    )
    await h.launch(spec)

    def on_the_vm(phase: BatchPhase, manifest: PhaseManifest) -> RoleCredentialChannel:
        """The agent channel the VM's runner builds from what the lane shipped."""
        secret = SecretPayload.model_validate_json(
            h.secrets.payloads[f"ge-job-{spec.job_id}"]
        )
        config = resolve_job_config(
            manifest, bundle_root=tmp_path / "b", source_root=tmp_path / "s"
        )
        vm_spec = _build_spec(manifest, config, secret)
        runner = LocalHarborRunner(tmp_path / phase.value, harbor_bin="true")
        channel, _ = runner._credential_channels(
            vm_spec, runner.job_dir(vm_spec.job_id)
        )
        if "agents" in config:
            _inject_channels(config, channel, RoleCredentialChannel())
        injected[phase] = config
        return channel

    injected: dict[BatchPhase, dict] = {}
    manifests = {
        phase: PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        )
        for phase in (BatchPhase.AGENT, BatchPhase.GRADER)
    }
    on_the_vm(BatchPhase.AGENT, manifests[BatchPhase.AGENT])

    shared = {
        "OPENAI_API_KEY": "sk-gw-runtime",
        "OPENAI_BASE_URL": "https://gw.test/v1",
    }
    by_name = {e["name"]: e for e in injected[BatchPhase.AGENT]["agents"]}
    assert by_name["goose"]["env"] == {
        **shared,
        "GOOSE_AUTO_COMPACT_THRESHOLD": "0.9",
    }
    assert by_name["codex"]["env"] == shared and "kwargs" not in by_name["codex"]
    # The regrade runs no agent, so it carries no agent values at all.
    assert not on_the_vm(BatchPhase.GRADER, manifests[BatchPhase.GRADER]).per_agent
    # A manifest written before the key existed loads and sends nothing.
    before = manifests[BatchPhase.AGENT].model_copy(deep=True)
    del before.harbor_job_config["gateway_compaction"]
    assert on_the_vm(BatchPhase.AGENT, before).per_agent == {}


async def test_a_cas_row_and_a_legacy_row_stage_the_same_agent_manifest(
    tmp_path: Path,
) -> None:
    """SN-U9: the control plane now writes `cas:<digest>`; the VM reads the same
    agent config as from a row written before, which named the bundle path."""
    h = Harness(tmp_path)
    legacy = h.spec()
    current = h.spec()
    current.harbor_job_config["tasks"] = [{"path": task_reference(DIGEST)}]
    await h.launch(legacy)
    await h.launch(current)

    staged = [
        PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))
        )
        for spec in (legacy, current)
    ]
    assert staged[0].harbor_job_config == staged[1].harbor_job_config
    assert staged[0].task_archive_digests == staged[1].task_archive_digests == [DIGEST]


async def test_the_agent_manifest_declares_the_skill_overlays_its_agents_name(
    tmp_path: Path,
) -> None:
    """Skill overlays (2026-10-08): the VM fetches only declared overlays, so both
    phases list the overlay: the grader's regrade re-resolves the agent's skills."""
    overlay = "sha256:" + "d" * 64
    h = Harness(tmp_path)
    spec = h.spec()
    spec.harbor_job_config["agents"] = [
        {
            "name": "codex",
            "skills": [
                skill_reference(overlay, "review-security"),
                skill_reference(overlay, "review-tests"),
            ],
        }
    ]
    spec.harbor_job_config["skill_overlay"] = {
        "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
        "manifest_digest": overlay,
        "folders": ["review-security", "review-tests"],
        "label": None,
    }
    await h.launch(spec)

    agent, grader = [
        PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        )
        for phase in (BatchPhase.AGENT, BatchPhase.GRADER)
    ]
    assert agent.skill_overlay_digests == [overlay]
    # Harbor's regrade re-resolves the source trial's skill paths on the grader VM.
    assert grader.skill_overlay_digests == [overlay]
    assert "agents" not in grader.harbor_job_config


async def test_submit_stages_manifests_secret_and_a_private_agent_job(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec(machine_type="e2-standard-8")
    handle = await h.launch(spec)

    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.AGENT
    assert typed.machine_type == "e2-standard-8"
    assert typed.schema_version == HANDLE_SCHEMA_VERSION
    assert typed.agent.region == REGION and typed.agent.attempt == 0
    assert typed.agent.candidate_index == 0
    assert typed.agent.reservation_state is None
    assert handle.output_dir == h.runner.job_dir(spec.job_id) / "grader" / "jobs" / str(
        spec.job_id
    )

    [request] = h.batch.requests
    assert request.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT)
    assert request.image == h.settings.runner_image
    assert request.labels == {
        MANAGED_LABEL: "true",
        JOB_LABEL: str(spec.job_id),
        PHASE_LABEL: "agent",
    }
    assert request.network == "global/networks/ge-batch-vpc"
    assert request.region == REGION
    assert request.subnetwork == f"regions/{REGION}/subnetworks/ge-batch-subnet"
    assert request.machine_type == "e2-standard-8"
    assert request.max_run_seconds == h.settings.max_run_seconds
    assert request.args[:4] == ["--phase", "agent", "--job-id", str(spec.job_id)]
    # The only secret the VM receives is the role payload, by reference; the
    # Deciding handle outlives the create call, so both phases resolve `latest`.
    secret_name = f"projects/{PROJECT}/secrets/ge-job-{spec.job_id}"
    assert request.secret_env == {}
    assert (
        request.plain_env["GE_BATCH_SECRET_VERSION"] == f"{secret_name}/versions/latest"
    )
    assert "sk-byo" not in json.dumps(request.plain_env)
    assert "ref-1" not in json.dumps(
        [request.plain_env, request.secret_env, request.args]
    )

    secret_id = f"ge-job-{spec.job_id}"
    payload = SecretPayload.model_validate_json(h.secrets.payloads[secret_id])
    assert payload.credential is not None
    assert payload.credential.env == {"OPENAI_API_KEY": "sk-byo"}
    assert payload.credential.source is CredentialSource.BYO_API_KEY
    assert h.secrets.accessors[secret_id] == h.settings.runner_service_account

    agent = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))
    )
    assert agent.harbor_job_config["tasks"] == [{"path": f"{TASK_PATH_SCHEME}{DIGEST}"}]
    assert agent.harbor_job_config["verifier"] == {
        "env": {"REWARDKIT_JUDGE": "codex"},
        "disable": True,
    }
    assert agent.task_archive_digests == [DIGEST]
    assert agent.n_concurrent_trials == 2
    assert agent.extra_env == {"REWARDKIT_JUDGE": "codex"}
    assert "sk-byo" not in agent.model_dump_json()

    grader = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader.harbor_job_config["verifier"] == {"env": {"REWARDKIT_JUDGE": "codex"}}
    assert grader.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
    ]
    assert "agents" not in grader.harbor_job_config
    assert grader.source_output_digest is None
    assert grader.model_route is None


async def test_submit_starts_a_regrade_directly_in_the_grader_phase(
    tmp_path: Path,
) -> None:
    """182 scope item 2: a regrade replacement starts in the grader phase
    directly -- no agent phase is ever placed."""
    h = Harness(tmp_path)
    foreign_digest = "b" * 64
    source_job_id = uuid4()
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{foreign_digest}:{source_job_id}",
                    }
                ],
            }
        }
    )

    handle = await h.runner.submit(spec)

    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER
    assert typed.agent.output_digest == foreign_digest
    # 182: the retained tree's own directory layout is keyed by the job
    # that first archived it, not this regrade-only job's fresh id.
    assert typed.regrade_source_job_id == source_job_id
    assert typed.grader is not None
    assert typed.grader.candidate_index == 0
    # No agent placement is ever attempted for a regrade-only submission.
    assert h.batch.requests == []
    assert handle.retained_output_ref == f"cas:{foreign_digest}:{source_job_id}"

    grader = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader.source_output_digest == foreign_digest
    assert grader.source_job_id == source_job_id
    assert grader.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
    ]
    assert "agents" not in grader.harbor_job_config
    assert grader.harbor_job_config["tasks"] == [
        {"path": f"{TASK_PATH_SCHEME}{DIGEST}"}
    ]
    assert grader.model_route is None
    with pytest.raises(FileNotFoundError):
        await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))


@pytest.mark.parametrize("regrade", [False, True])
async def test_submit_packs_the_secret_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, regrade: bool
) -> None:
    """Packing a large team's logins takes tens of milliseconds of the worker's CPU."""
    h = Harness(tmp_path)
    spec = h.spec()
    if regrade:
        path = f"{TASK_PATH_SCHEME}{'b' * 64}:{uuid4()}"
        source = {"action": "regrade", "type": "cas", "path": path}
        tasks = spec.harbor_job_config["tasks"]
        config = {"tasks": tasks, "source_jobs": [source]}
        spec = spec.model_copy(update={"harbor_job_config": config})
    stored, threads = SecretPayload.stored, []

    def packed(payload: SecretPayload) -> bytes:
        """Note the thread that packs *payload*."""
        threads.append(threading.current_thread())
        return stored(payload)

    monkeypatch.setattr(SecretPayload, "stored", packed)
    await h.runner.submit(spec)
    assert len(threads) == 1
    assert threads[0] is not threading.current_thread()


async def test_a_trial_level_regrade_names_its_trial_in_the_grader_manifest(
    tmp_path: Path,
) -> None:
    """A regrade of one trial of a packed run carries that trial's name to the
    grader, which rebuilds only it; a whole-job regrade names none."""
    h = Harness(tmp_path)
    source_job_id = uuid4()
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}sha256:{'b' * 64}:{source_job_id}",
                        "trial": "ge-x540-llm-judge__AbCd123",
                    }
                ],
            }
        }
    )

    await h.runner.submit(spec)

    grader = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader.source_trial_name == "ge-x540-llm-judge__AbCd123"
    assert grader.source_job_id == source_job_id
    assert grader.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
    ]


async def test_a_regrade_only_submit_declares_the_overlay_its_source_ran(
    tmp_path: Path,
) -> None:
    """Skill overlays (2026-10-08): a regrade replacement keeps the source's frozen
    record, and the grader VM needs that overlay where the source trial recorded it."""
    overlay = "sha256:" + "d" * 64
    h = Harness(tmp_path)
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{'b' * 64}:{uuid4()}",
                    }
                ],
                "skill_overlay": {
                    "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
                    "manifest_digest": overlay,
                    "folders": ["review-security"],
                    "label": None,
                },
            }
        }
    )

    await h.runner.submit(spec)

    grader = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader.skill_overlay_digests == [overlay]


async def test_grading_only_regrade_refuses_a_platform_image_collision(
    tmp_path: Path,
) -> None:
    """182 finding #2: a grading-only regrade may not silently replace the
    egress sidecar or a platform image (Macroscope PR 244 review)."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    h = Harness(tmp_path)
    foreign_digest = "c" * 64
    source_job_id = uuid4()
    evil = "us-east1-docker.pkg.dev/proj/ge/evil@sha256:" + "b" * 64
    spec = h.spec(images={sidecar_local_name(): evil})
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{foreign_digest}:{source_job_id}",
                    }
                ],
            }
        }
    )

    with pytest.raises(GcpBatchRefused, match="platform image"):
        await h.runner.submit(spec)


async def test_submit_is_idempotent_on_the_batch_job_id(tmp_path: Path) -> None:
    """Submit is idempotent on the batch job id."""
    h = Harness(tmp_path)
    spec = h.spec()
    first = await h.launch(spec)
    # Lose the local handle: a fresh worker retrying the same job.
    del h.handles.rows[spec.job_id]
    second = await h.launch(spec)
    assert len(h.batch.requests) == 1
    assert _typed(first).agent.job_name == _typed(second).agent.job_name
    # And with the handle present, submit is a pure re-read.
    third = await h.runner.submit(spec)
    assert len(h.batch.requests) == 1
    assert _typed(third).agent.job_name == _typed(first).agent.job_name


# Git rule 3 sets a PR size guideline. These cases share this module's
# Batch harness, observer and worker restart helper.
class GroupCancelObserver(RecordingObserver):
    """Expose group intent independently of a per-job force cancel."""

    group_cancelled = False
    requested_at = datetime(2026, 11, 20, tzinfo=UTC)

    async def group_cancelled_at(self) -> datetime | None:
        """Return the committed group intent."""
        return self.requested_at if self.group_cancelled else None


async def test_group_cancel_stops_an_unstarted_batch_grader_and_releases_its_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group Cancel releases an idle grader hold after Batch confirms shutdown."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    handle = await h.runner.status(handle, observer=observer)
    grader = _typed(handle).grader
    assert grader is not None
    assert grader.job_name is not None and grader.reservation in h.reservations.held
    h.batch.set_state(grader.job_name, SCHEDULED)
    retained = handle.retained_output_ref
    assert retained is not None

    observe = h.batch.get_job
    observed: list[str] = []

    async def observe_once(name: str):
        """Record each Batch status read for this provider event."""
        observed.append(name)
        return await observe(name)

    monkeypatch.setattr(h.batch, "get_job", observe_once)
    observer.group_cancelled = True
    handle = await h.runner.status(handle, observer=observer)
    assert observed == [grader.job_name]
    assert h.batch.cancelled == [grader.job_name]
    assert grader.reservation in h.reservations.held
    assert handle.status is RunStatus.RUNNING and handle.next_look_at is None

    observer.group_cancelled = False  # Retry reopens the group while Batch drains.
    h.batch.set_state(grader.job_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [grader.job_name]
    assert handle.next_look_at is None and grader.reservation in h.reservations.held
    h.batch.set_state(grader.job_name, CANCELLED)
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    settled = await h.runner.status(handle, observer=observer)
    assert settled.status is RunStatus.CANCELLED
    assert settled.failure_reason is None
    assert settled.retained_output_ref == retained
    assert settled.group_cancelled_at == observer.requested_at
    assert h.reservations.held == {}
    assert len(h.batch.requests) == 2


async def test_group_cancel_waits_if_grader_reservation_cannot_be_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the scheduled grader and its hold when Compute inspection is unavailable."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    handle = await h.runner.status(handle, observer=observer)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name and grader.reservation
    h.batch.set_state(grader.job_name, SCHEDULED)
    clients = await h.runner.client_channels()
    monkeypatch.setattr(h.runner, "_clients", replace(clients, reservations=None))
    observer.group_cancelled = True

    with pytest.raises(ConnectionError, match="cannot confirm the grader reservation"):
        await h.runner.status(handle, observer=observer)
    assert h.batch.cancel_attempts == 0
    assert grader.reservation in h.reservations.held
    assert len(h.batch.requests) == 2


@pytest.mark.parametrize("missing_at", ["status", "cancel"])
async def test_group_cancel_settles_a_missing_batch_grader(
    tmp_path: Path, missing_at: str
) -> None:
    """A vanished grader stops once and leaves its saved agent output available."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    handle = await h.runner.status(handle, observer=observer)
    grader = _typed(handle).grader
    retained = handle.retained_output_ref
    assert grader is not None and grader.job_name and grader.reservation and retained
    observer.group_cancelled = True
    if missing_at == "status":
        handle = await h.runner.status(handle, observer=observer)
        assert (
            h.batch.cancel_attempts == 1 and grader.reservation in h.reservations.held
        )
        del h.batch.jobs[grader.job_name]
        observer.group_cancelled = False
    else:
        h.batch.cancel_error = BatchJobMissing(grader.job_name)

    settled = await h.runner.status(handle, observer=observer)
    assert settled.status is RunStatus.CANCELLED and settled.failure_reason is None
    assert settled.retained_output_ref == retained
    assert settled.group_cancelled_at == observer.requested_at
    assert h.batch.cancel_attempts == 1 and len(h.batch.requests) == 2
    assert h.reservations.held == {}


@pytest.mark.parametrize("batch_running", [True, False], ids=["batch", "compute"])
async def test_a_started_batch_grader_finishes_after_group_cancel(
    tmp_path: Path, batch_running: bool
) -> None:
    """Either Batch RUNNING or a consumed hold keeps the original grader running."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    assert isinstance(h.reservations, FakeReservations)
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    handle = await h.runner.status(handle, observer=observer)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name is not None and grader.reservation
    h.batch.set_state(
        grader.job_name, RUNNING if batch_running else SCHEDULED, at=h.now
    )
    if not batch_running:
        h.reservations.consumed[grader.reservation] = 1

    h.now += timedelta(seconds=h.settings.placement_timeout_seconds + 1)
    observer.group_cancelled = True
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [] and grader.reservation in h.reservations.held
    assert handle.status is RunStatus.RUNNING
    current = _typed(handle)
    assert current.advance_pending is None
    if not batch_running:
        assert current.live().reservation_state == "consumed"
        assert current.placement_started_at is not None
        assert handle.next_look_at == current.placement_started_at + timedelta(
            seconds=h.settings.placement_total_seconds
        )

    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    h.batch.set_state(grader.job_name, SUCCEEDED)
    done = await h.runner.status(handle, observer=observer)
    assert done.status is RunStatus.SUCCEEDED and h.reservations.held == {}
    assert len(h.batch.requests) == 2


@pytest.mark.parametrize("cancel_at", ["handoff", "create-intent", "meter"])
async def test_group_cancel_at_grader_handoff_keeps_the_agents_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_at: str
) -> None:
    """A new grader is refused both before reserving and before Batch creates it."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    agent_done = await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    save = h.handles.save

    async def cancel_on_create_intent(job_id, provider, raw):
        """Commit Cancel when the worker saves the grader create intent."""
        await save(job_id, provider, raw)
        typed = GcpBatchHandle.model_validate_json(raw)
        if typed.phase is BatchPhase.GRADER and typed.advance_pending is not None:
            observer.group_cancelled = True

    async def cancel_during_meter_write(record: LaunchRecord) -> None:
        """Commit group Cancel while writing the prospective grader attempt."""
        assert record.phase == BatchPhase.GRADER.value
        observer.group_cancelled = True

    if cancel_at == "create-intent":
        monkeypatch.setattr(h.handles, "save", cancel_on_create_intent)
    elif cancel_at == "meter":
        h.runner.use_launch_meter(
            SimpleNamespace(
                launched=cancel_during_meter_write,
                started=AsyncMock(),
                ended=AsyncMock(),
            )
        )
    else:
        observer.group_cancelled = True
    done = await h.runner.status(handle, observer=observer)
    assert done.status is RunStatus.CANCELLED
    assert done.retained_output_ref == f"cas:{agent_done.output_digest}:{spec.job_id}"
    assert len(h.reservations.attempts) == (1 if cancel_at == "handoff" else 2)
    assert h.reservations.held == {} and len(h.batch.requests) == 1


async def test_group_cancel_adopts_a_grader_whose_create_response_was_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running intended grader is adopted with its hold after worker replacement."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    create = h.batch.create_job
    grader_name = h.job_name(spec.job_id, BatchPhase.GRADER)

    async def create_then_disconnect(request):
        """Lose the response after Batch accepted and started the grader."""
        await create(request)
        h.batch.set_state(grader_name, RUNNING)
        raise ConnectionError("lost create response")

    monkeypatch.setattr(h.batch, "create_job", create_then_disconnect)
    with pytest.raises(ConnectionError, match="lost create response"):
        await h.runner.status(handle, observer=observer)
    monkeypatch.setattr(h.batch, "create_job", create)
    observer.group_cancelled = True
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    current = await h.runner.status(handle, observer=observer)
    grader = _typed(current).grader
    assert grader is not None and grader.job_name == grader_name
    assert grader.reservation in h.reservations.held and h.batch.cancelled == []
    assert len(h.batch.requests) == 2

    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    h.batch.set_state(grader_name, SUCCEEDED)
    done = await h.runner.status(current, observer=observer)
    assert done.status is RunStatus.SUCCEEDED and h.reservations.held == {}


async def test_group_cancel_releases_a_pending_grader_hold_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restarted worker releases the hold when Batch never created the grader."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = GroupCancelObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    agent_done = await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    grader_name = h.job_name(spec.job_id, BatchPhase.GRADER)

    async def disconnect_before_create(request: BatchJobRequest) -> BatchJobView:
        """Leave the saved create intent and hold without a Batch job."""
        raise ConnectionError("disconnected before create")

    with monkeypatch.context() as crash:
        crash.setattr(h.batch, "create_job", disconnect_before_create)
        with pytest.raises(ConnectionError, match="disconnected before create"):
            await h.runner.status(handle, observer=observer)

    saved = await h.runner.read_typed_handle(spec.job_id)
    assert saved is not None and saved.advance_pending is not None
    assert saved.phase is BatchPhase.GRADER and saved.live().job_name is None
    assert saved.live().reservation is None
    assert len(h.reservations.held) == 1 and grader_name not in h.batch.jobs
    (hold,) = h.reservations.held
    observed = AsyncMock(wraps=h.batch.get_job)
    monkeypatch.setattr(h.batch, "get_job", observed)

    observer.group_cancelled = True
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    done = await h.runner.status(handle, observer=observer)

    observed.assert_awaited_once_with(grader_name)
    assert done.status is RunStatus.CANCELLED
    assert done.retained_output_ref == f"cas:{agent_done.output_digest}:{spec.job_id}"
    saved = await h.runner.read_typed_handle(spec.job_id)
    assert saved is not None and saved.advance_pending is None
    assert saved.terminal_status == RunStatus.CANCELLED.value
    assert h.reservations.held == {} and h.reservations.released.count(hold) == 1
    assert len(h.batch.requests) == 1 and h.batch.cancelled == []


@pytest.mark.parametrize("protocol", [1, 2, 3])
async def test_state_machine_agent_then_grader_then_a_terminal_read_from_the_bucket(
    tmp_path: Path,
    protocol,
) -> None:
    """State machine agent then grader then materialised terminal."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    manifest_name = manifest_object(spec.job_id, BatchPhase.GRADER)
    staged = json.loads(await h.named.read(manifest_name))
    assert staged["source_build_protocol"] == 3
    staged["source_build_protocol"] = protocol
    await h.named.write(manifest_name, json.dumps(staged).encode())
    agent_name = h.job_name(spec.job_id, BatchPhase.AGENT)

    h.batch.set_state(agent_name, RUNNING)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.running_at is not None

    h.batch.set_state(agent_name, SUCCEEDED)
    agent_done = await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER
    assert typed.agent.output_digest == agent_done.output_digest
    assert typed.agent.image_digests == {"img:1": "sha256:img"}
    assert typed.grader is not None
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].job_id == batch_job_id(spec.job_id, BatchPhase.GRADER)
    assert h.batch.requests[1].secret_env == {}
    assert (
        h.batch.requests[1]
        .plain_env["GE_BATCH_SECRET_VERSION"]
        .endswith("/versions/latest")
    )
    grader_manifest = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    )
    assert grader_manifest.source_build_protocol == protocol
    assert grader_manifest.source_output_digest == agent_done.output_digest

    grader_name = h.job_name(spec.job_id, BatchPhase.GRADER)
    h.batch.set_state(grader_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert handle.finished_at is not None
    typed = _typed(handle)
    assert typed.secret_deleted
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    result = await h.runner.collect(handle)
    assert result["phase"] == "grader"
    # SN-U11: both phases are read from their shipped manifests; the VM holds none.
    output = await h.runner.phase_tree(handle)
    agent = (
        output.tree.root
        / str(spec.job_id)
        / "agent"
        / "jobs"
        / str(spec.job_id)
        / "result.json"
    )
    assert json.loads(agent.read_text())["phase"] == "agent"
    assert not h.runner.job_dir(spec.job_id).exists()
    phases = await h.runner.provider_metadata(spec.job_id)
    assert phases is not None
    assert set(phases["phases"]) == {"agent", "grader"}
    assert phases["phases"]["agent"]["running_at"] is not None
    # Batch jobs are kept for evidence; nothing was deleted on the happy path.
    assert h.batch.deleted == []


async def test_a_task_harbor_cannot_regrade_runs_and_grades_in_one_phase(
    tmp_path: Path,
) -> None:
    """A multi-step or shared-verifier task grades in place, as `harbor run` does: one
    agent job with its verifier on, no grader manifest, and the agent tree as output."""
    h = Harness(tmp_path)
    spec = h.spec(**{GRADED_IN_PLACE: True})
    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.graded_in_place
    assert handle.output_dir == h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(
        spec.job_id
    )
    agent = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))
    )
    assert agent.harbor_job_config["verifier"] == {"env": {"REWARDKIT_JUDGE": "codex"}}
    assert agent.harbor_job_config["agents"] == [{"name": "oracle"}]
    with pytest.raises(NamedObjectMissing):
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))

    agent_name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.SUCCEEDED
    assert _typed(handle).grader is None
    assert len(h.batch.requests) == 1
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert (await h.runner.collect(handle))["phase"] == "agent"
    assert handle.output_dir == h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(
        spec.job_id
    )


async def test_an_agent_phase_with_no_agent_output_settles_without_a_grader(
    tmp_path: Path,
) -> None:
    """A split job whose trials recorded no agent output (a task image that never
    built) places no grader VM, which would read nothing; the agent tree is output."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    assert not _typed(handle).graded_in_place

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    usage = PhaseUsage(trials=1, trials_without_agent_output=1)
    await h.named.write(
        usage_object(spec.job_id, BatchPhase.AGENT), usage.model_dump_json().encode()
    )
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.SUCCEEDED
    typed = _typed(handle)
    assert typed.settled_at_agent
    assert typed.grader is None
    assert len(h.batch.requests) == 1
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert (await h.runner.collect(handle))["phase"] == "agent"
    assert handle.output_dir == h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(
        spec.job_id
    )
    assert (await h.runner.status(handle)).status is RunStatus.SUCCEEDED
    assert len(h.batch.requests) == 1


@pytest.mark.parametrize(
    "usage",
    [
        PhaseUsage(trials=1, trials_with_failed_collection=1),
        PhaseUsage(
            trials=2, trials_without_agent_output=1, trials_with_failed_collection=1
        ),
    ],
    ids=["the-one-trial", "every-trial-lost-or-outputless"],
)
async def test_an_agent_phase_whose_collection_failed_ends_as_a_platform_failure(
    tmp_path: Path, usage: PhaseUsage
) -> None:
    """Every trial lost its copy (full disk, 3a9217b9) or had no output: the job fails
    at the agent phase with no grader, and ingest reads its agent tree for each page."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.named.write(
        usage_object(spec.job_id, BatchPhase.AGENT), usage.model_dump_json().encode()
    )
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.FAILED
    assert (
        handle.failure_stage,
        handle.failure_reason,
        handle.failure_retryable,
    ) == ("agent", "artifact_collection_failed", False)
    assert (await h.runner.collect(handle))["phase"] == "agent"
    typed = _typed(handle)
    assert typed.settled_at_agent
    assert typed.grader is None
    assert len(h.batch.requests) == 1
    assert handle.output_dir == h.runner.job_dir(spec.job_id) / "agent" / "jobs" / str(
        spec.job_id
    )
    assert (await h.runner.status(handle)).status is RunStatus.FAILED
    assert len(h.batch.requests) == 1
    trial_id = uuid4()
    evidence = inspect_batch_runs(
        await h.runner.phase_tree(handle),
        expected_platform_job_id=spec.job_id,
        trial_ids=[trial_id],
    )
    assert evidence[trial_id] == FilesystemEvidence(
        "invalid", "batch_phase_not_succeeded", False
    )
    row = retry_policy_row("artifact_collection_failed", "agent")
    assert row is not None and not row.automatic


@pytest.mark.parametrize(
    "usage",
    [
        None,
        PhaseUsage(),
        PhaseUsage(trials=0),
        PhaseUsage(trials=2, trials_without_agent_output=1),
        PhaseUsage(trials=4, trials_with_failed_collection=1),
    ],
    ids=[
        "no-usage-json",
        "vm-without-the-count",
        "no-trials",
        "one-trial-of-two",
        "one-lost-copy-of-four",
    ],
)
async def test_an_agent_phase_without_that_count_hands_off_to_a_grader(
    tmp_path: Path, usage: PhaseUsage | None
) -> None:
    """No usage.json, a VM predating the count, no trials, or a trial that recorded
    agent output each keep today's hand-off: a grader VM is placed."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    if usage is not None:
        await h.named.write(
            usage_object(spec.job_id, BatchPhase.AGENT),
            usage.model_dump_json().encode(),
        )
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert not typed.settled_at_agent
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert len(h.batch.requests) == 2


async def test_a_handle_already_settled_at_agent_never_advances_to_grader(
    tmp_path: Path,
) -> None:
    """Once `settled_at_agent` is persisted, repeating `status()` without `usage.json`
    keeps the job settled at its agent phase and places no grader VM."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    settled_typed = _typed(handle).model_copy(update={"settled_at_agent": True})
    await h.runner._write_handle(settled_typed)
    settled = handle.model_copy(
        update={"external_ref": settled_typed.model_dump_json()}
    )

    rerun = await h.runner.status(settled)

    assert rerun.status is RunStatus.SUCCEEDED
    assert _typed(rerun).phase is BatchPhase.AGENT
    assert _typed(rerun).grader is None
    assert len(h.batch.requests) == 1


async def test_a_restarted_worker_resumes_from_the_persisted_handle(
    tmp_path: Path,
) -> None:
    """A restarted worker resumes from the persisted handle."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    # Only the database column survives the restart.
    rebuilt = RunHandle(job_id=spec.job_id, external_ref=handle.external_ref)
    del h.handles.rows[spec.job_id]
    current = await h.runner.status(rebuilt)
    assert current.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1


async def test_batch_failure_and_missing_done_are_failed_with_reasons(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, FAILED)
    current = await h.runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert current.error is not None and "batch agent job failed" in current.error
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    h2 = Harness(tmp_path / "two")
    spec2 = h2.spec()
    handle2 = await h2.launch(spec2)
    h2.batch.set_state(h2.job_name(spec2.job_id, BatchPhase.AGENT), SUCCEEDED)
    current2 = await h2.runner.status(handle2)
    assert current2.status is RunStatus.FAILED
    assert current2.error is not None and "wrote no done.json" in current2.error


async def test_harbor_failure_inside_the_vm_is_failed_and_its_agent_result_kept(
    tmp_path: Path,
) -> None:
    """Harbor failure inside the VM is failed and its agent result kept."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT, status=RunStatus.FAILED)
    current = await h.runner.status(handle)
    assert current.status is RunStatus.FAILED
    assert len(h.batch.requests) == 1  # no grader for a failed agent phase
    output = await h.runner.phase_tree(current)
    agent = (
        output.tree.root
        / str(spec.job_id)
        / "agent"
        / "jobs"
        / str(spec.job_id)
        / "result.json"
    )
    assert agent.is_file()
    assert not h.runner.job_dir(spec.job_id).exists()


async def test_cancel_confirms_only_when_batch_reports_cancelled(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, RUNNING)
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE

    # First attempt: Batch acknowledges but has not converged.
    original_cancel = h.batch.cancel_job

    async def slow_cancel(job_name: str) -> None:
        h.batch.cancelled.append(job_name)
        h.batch.set_state(job_name, CANCELLATION_IN_PROGRESS)

    h.batch.cancel_job = slow_cancel  # type: ignore[method-assign]
    pending = await h.runner.cancel(handle)
    assert pending.status is RunStatus.RUNNING
    assert h.batch.cancelled == [name]
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE

    # Second attempt: converged. No second cancel call is issued.
    h.batch.cancel_job = original_cancel  # type: ignore[method-assign]
    h.batch.set_state(name, CANCELLED)
    done = await h.runner.cancel(handle)
    assert done.status is RunStatus.CANCELLED
    assert h.batch.cancelled == [name]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE


async def test_runtime_state_is_unknown_when_the_api_cannot_be_reached(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    await h.launch(spec)
    h.batch.fail_get = True
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.UNKNOWN


async def test_preflight_names_missing_kwargs_and_credentials() -> None:
    reasons = preflight_reasons(
        GcpBatchSettings(), task_cas=None, environment_kwargs={}
    )
    assert "GE_GCPBATCH__WORKER_SERVICE_ACCOUNT is unset" in reasons
    assert "GE_GCPBATCH__PROJECT is unset" in reasons
    assert "sandbox kwargs lack project_id" in reasons
    assert "sandbox kwargs lack region" in reasons
    assert any("not GCS" in r for r in reasons)
    assert (
        preflight_reasons(
            batch_settings(),
            task_cas=CasLocation(bucket="b", project=PROJECT),
            environment_kwargs={"project_id": PROJECT, "region": REGION},
        )
        == []
    )
    mismatch = preflight_reasons(
        batch_settings(),
        task_cas=CasLocation(bucket="b", project=PROJECT),
        environment_kwargs={"project_id": "other", "region": REGION},
    )
    assert mismatch == ["project_id 'other' is not the declared estate 'proj'"]


async def test_submit_refuses_unconfigured_estate_and_non_bundle_tasks(
    tmp_path: Path,
) -> None:
    bare = Harness(tmp_path / "bare", settings=GcpBatchSettings())
    with pytest.raises(GcpBatchRefused) as refused:
        await bare.runner.submit(bare.spec())
    assert "GE_GCPBATCH__PROJECT is unset" in str(refused.value)
    assert bare.batch.requests == [] and bare.secrets.payloads == {}

    h = Harness(tmp_path / "paths")
    spec = h.spec()
    spec.harbor_job_config["tasks"] = [{"path": "/srv/corpus/some-task"}]
    with pytest.raises(GcpBatchRefused, match="digest-materialised bundle"):
        await h.runner.submit(spec)
    assert h.secrets.payloads == {}


async def test_reconcile_deletes_only_what_no_live_job_explains(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    live = h.spec()
    await h.launch(live)
    live_name = h.job_name(live.job_id, BatchPhase.AGENT)

    orphan = h.spec()
    await h.launch(orphan)
    orphan_name = h.job_name(orphan.job_id, BatchPhase.AGENT)
    old = h.now - timedelta(days=2)
    h.batch.set_state(orphan_name, SUCCEEDED, at=old)

    # Live on the estate but terminal in this database: the lease was lost.
    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)

    # Another deployment's job (no row here): reported, never touched.
    foreign = h.spec()
    await h.launch(foreign)
    foreign_name = h.job_name(foreign.job_id, BatchPhase.AGENT)
    h.batch.set_state(foreign_name, RUNNING)

    report = await h.runner.reconcile(
        active_job_ids=[live.job_id],
        known_job_ids=[live.job_id, orphan.job_id, ghost.job_id],
    )
    assert report.deleted_jobs == [orphan_name]
    assert h.batch.listed_regions == [REGION]
    assert live_name in report.kept_jobs
    assert ghost_name in h.batch.cancelled
    assert report.foreign_jobs == [foreign_name]
    assert foreign_name not in h.batch.cancelled
    assert sorted(report.deleted_secrets) == sorted(
        [f"ge-job-{orphan.job_id}", f"ge-job-{ghost.job_id}"]
    )
    assert f"ge-job-{live.job_id}" in h.secrets.payloads
    assert f"ge-job-{foreign.job_id}" in h.secrets.payloads


async def test_reconcile_live_only_lists_only_live_jobs_and_preserves_full_default(
    tmp_path: Path,
) -> None:
    """`live_only=True` skips terminal jobs while still catching lost leases and
    leaked reservations/secrets; default `live_only=False` keeps retention cleanup."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    live = h.spec()
    await h.launch(live)
    live_name = h.job_name(live.job_id, BatchPhase.AGENT)

    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)

    foreign = h.spec()
    await h.launch(foreign)
    foreign_name = h.job_name(foreign.job_id, BatchPhase.AGENT)
    h.batch.set_state(foreign_name, RUNNING)

    recent = h.spec()
    await h.launch(recent)
    recent_name = h.job_name(recent.job_id, BatchPhase.AGENT)
    h.batch.set_state(recent_name, SUCCEEDED, at=h.now - timedelta(minutes=5))

    past = h.spec()
    await h.launch(past)
    past_name = h.job_name(past.job_id, BatchPhase.AGENT)
    h.batch.set_state(past_name, SUCCEEDED, at=h.now - timedelta(days=2))

    known = [live.job_id, ghost.job_id, recent.job_id, past.job_id]
    live_report = await h.runner.reconcile(
        active_job_ids=[live.job_id], known_job_ids=known, live_only=True
    )
    label_filter = h.batch.listed_filters[-1]
    for live_state in ("CANCELLATION_IN_PROGRESS", "QUEUED", "RUNNING", "SCHEDULED"):
        assert f'status.state="{live_state}"' in label_filter
    for terminal_state in ("CANCELLED", "FAILED", "SUCCEEDED"):
        assert f'status.state="{terminal_state}"' not in label_filter
    assert live_report.deleted_jobs == []
    assert past_name in h.batch.jobs
    assert sorted(live_report.kept_jobs) == sorted([live_name, ghost_name])
    assert live_report.foreign_jobs == [foreign_name]
    assert ghost_name in h.batch.cancelled
    assert foreign_name not in h.batch.cancelled
    assert f"{batch_job_id(ghost.job_id, BatchPhase.AGENT)}-res" in (
        live_report.released_reservations
    )
    assert f"ge-job-{ghost.job_id}" in live_report.deleted_secrets

    full_report = await h.runner.reconcile(
        active_job_ids=[live.job_id], known_job_ids=known
    )
    assert full_report.deleted_jobs == [past_name]
    assert recent_name in full_report.kept_jobs
    assert full_report.foreign_jobs == [foreign_name]


async def test_reconcile_resolves_known_lazily_and_skips_lookup_when_idle(
    tmp_path: Path,
) -> None:
    """A callable `known_job_ids` is not invoked when idle and receives only returned
    non-active UUIDs when the estate holds items."""
    h = Harness(tmp_path)
    looked_up: list[set[UUID]] = []

    async def empty_lookup(ids: set[UUID]) -> set[UUID]:
        """Record candidate lookups when nothing is live."""
        looked_up.append(set(ids))
        return set()

    assert (
        await h.runner.reconcile([], empty_lookup, live_only=True) == ReconcileReport()
    )
    assert looked_up == []

    live = h.spec()
    await h.launch(live)
    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)
    foreign = h.spec()
    await h.launch(foreign)
    foreign_name = h.job_name(foreign.job_id, BatchPhase.AGENT)
    h.batch.set_state(foreign_name, RUNNING)

    async def known_lookup(ids: set[UUID]) -> set[UUID]:
        """Return only the known ghost id among the candidates asked for."""
        looked_up.append(set(ids))
        return {job_id for job_id in ids if job_id == ghost.job_id}

    report = await h.runner.reconcile([live.job_id], known_lookup, live_only=True)
    assert looked_up == [{ghost.job_id, foreign.job_id}]
    assert ghost_name in h.batch.cancelled
    assert report.foreign_jobs == [foreign_name]
    assert report.deleted_secrets == [f"ge-job-{ghost.job_id}"]


async def test_reconcile_cancels_lost_leases_even_when_secret_listing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Secret Manager listing outage must not prevent cancelling lost-lease VMs."""
    h = Harness(tmp_path)
    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)
    monkeypatch.setattr(
        h.secrets,
        "list_secret_ids",
        AsyncMock(side_effect=RuntimeError("secret manager unavailable")),
    )

    async def lookup(ids: set[UUID]) -> set[UUID]:
        """Mark the ghost job id as known."""
        return {job_id for job_id in ids if job_id == ghost.job_id}

    with pytest.raises(RuntimeError, match="secret manager unavailable"):
        await h.runner.reconcile([], lookup, live_only=True)

    assert ghost_name in h.batch.cancelled


async def test_reconcile_cancels_lost_leases_even_when_reservation_listing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Compute reservation listing outage must not prevent lost-lease cancellation."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)
    monkeypatch.setattr(
        h.reservations,
        "list_reservations",
        AsyncMock(side_effect=RuntimeError("compute reservations unavailable")),
    )

    async def lookup(ids: set[UUID]) -> set[UUID]:
        """Mark the ghost job id as known."""
        return {job_id for job_id in ids if job_id == ghost.job_id}

    with pytest.raises(RuntimeError, match="compute reservations unavailable"):
        await h.runner.reconcile([], lookup, live_only=True)

    assert ghost_name in h.batch.cancelled


async def test_reconcile_lazily_resolves_reservation_and_secret_only_owners(
    tmp_path: Path,
) -> None:
    """Reservations and secrets with no listed live Batch job still resolve ownership
    lazily and clean up known leaks while leaving foreign resources untouched."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    res_only = h.spec()
    await h.launch(res_only)
    h.batch.set_state(h.job_name(res_only.job_id, BatchPhase.AGENT), SUCCEEDED)
    h.secrets.payloads.pop(f"ge-job-{res_only.job_id}", None)

    sec_only = h.spec()
    await h.launch(sec_only)
    h.batch.set_state(h.job_name(sec_only.job_id, BatchPhase.AGENT), SUCCEEDED)
    h.reservations.held.pop(
        f"{batch_job_id(sec_only.job_id, BatchPhase.AGENT)}-res", None
    )

    foreign = h.spec()
    await h.launch(foreign)
    h.batch.set_state(h.job_name(foreign.job_id, BatchPhase.AGENT), SUCCEEDED)

    looked_up: list[set[UUID]] = []
    known_ids = {res_only.job_id, sec_only.job_id}

    async def lookup(ids: set[UUID]) -> set[UUID]:
        """Record resource-only lookups and return known terminal owners."""
        looked_up.append(set(ids))
        return {job_id for job_id in ids if job_id in known_ids}

    report = await h.runner.reconcile([], lookup, live_only=True)

    assert looked_up == [{res_only.job_id, foreign.job_id}, {sec_only.job_id}]
    assert report.released_reservations == [
        f"{batch_job_id(res_only.job_id, BatchPhase.AGENT)}-res"
    ]
    assert report.deleted_secrets == [f"ge-job-{sec_only.job_id}"]
    assert f"{batch_job_id(foreign.job_id, BatchPhase.AGENT)}-res" in (
        h.reservations.held
    )
    assert f"ge-job-{foreign.job_id}" in h.secrets.payloads


async def test_google_batch_list_jobs_reads_regions_concurrently() -> None:
    """`GoogleBatchClient.list_jobs` queries candidate regions in parallel."""
    import threading

    from ge_core.gcp_batch.client import GoogleBatchClient

    barrier = threading.Barrier(2, timeout=2.0)

    class _ConcurrentBatch:
        """Blocks until two region list calls overlap."""

        def list_jobs(self, *, request: Any) -> list[Any]:
            """Wait for the peer region call so sequential listing times out."""
            barrier.wait()
            return []

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._project = "proj"
    client._client = _ConcurrentBatch()  # type: ignore[assignment]
    listed = await client.list_jobs('labels.ge-managed="true"', regions=["r1", "r2"])
    assert listed == []


async def test_google_reservation_and_secret_lists_send_prefix_filters() -> None:
    """Reservation and secret lists push prefix filters to GCP and re-check prefix."""
    from ge_core.gcp_batch.client import GoogleReservationClient

    seen_res: list[Any] = []

    class _FakeResClient:
        """Captures `AggregatedListReservationsRequest` and returns two rows."""

        def aggregated_list(self, *, request: Any) -> list[tuple[str, Any]]:
            """Record *request* and return one matching and one non-matching row."""
            seen_res.append(request)
            return [
                (
                    "zones/us-east1-b",
                    SimpleNamespace(
                        reservations=[
                            SimpleNamespace(name="ge-abc-res"),
                            SimpleNamespace(name="other-res"),
                        ]
                    ),
                )
            ]

    res_client = GoogleReservationClient.__new__(GoogleReservationClient)
    res_client._project = "proj"
    res_client._compute = SimpleNamespace(
        AggregatedListReservationsRequest=lambda **kw: SimpleNamespace(**kw)
    )
    res_client._client = _FakeResClient()  # type: ignore[assignment]
    assert await res_client.list_reservations("ge-") == [("ge-abc-res", "us-east1-b")]
    assert seen_res[0].project == "proj"
    assert seen_res[0].filter == 'name eq "^ge-.*"'

    seen_sec: list[Any] = []

    class _FakeSecClient:
        """Captures `list_secrets` requests and returns two secrets."""

        def list_secrets(self, *, request: Any) -> list[Any]:
            """Record *request* and return one matching and one substring-only row."""
            seen_sec.append(request)
            return [
                SimpleNamespace(name="projects/proj/secrets/ge-job-123"),
                SimpleNamespace(name="projects/proj/secrets/other-ge-job-456"),
            ]

    sec_client = GoogleSecretClient.__new__(GoogleSecretClient)
    sec_client._project = "proj"
    sec_client._client = _FakeSecClient()  # type: ignore[assignment]
    assert await sec_client.list_secret_ids("ge-job-") == ["ge-job-123"]
    assert seen_sec == [{"parent": "projects/proj", "filter": 'name:"ge-job-"'}]


def test_google_batch_job_mounts_socket_and_work_at_identical_paths() -> None:
    from ge_core.gcp_batch.client import WORK_DIR, GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    request = BatchJobRequest(
        job_id="ge-x-agent",
        image="host/ge/runner@sha256:" + "a" * 64,
        args=["--phase", "agent"],
        secret_env={},
        plain_env={},
        boot_image="projects/proj/global/images/family/f",
        boot_disk_gb=100,
        provisioning_model="STANDARD",
        service_account="sa@p.iam.gserviceaccount.com",
        machine_type="e2-standard-4",
        max_run_seconds=60,
        labels={},
        region=REGION,
        network="n",
        subnetwork="s",
    )
    job = client._build(request)
    _refresh, guard, runner = job.task_groups[0].task_spec.runnables
    # 454: the VM's identity token is the runner's alone. The host rule drops a
    # bridged (agent) container's TCP to the metadata address, DNS excepted.
    rule = "DOCKER-USER -d 169.254.169.254 -p tcp ! --dport 53 -j DROP"
    text = guard.script.text
    assert f"iptables -I {rule}" in text
    # Idempotent on a task retry, patient with dockerd, and closed on failure.
    assert text.index(f"iptables -C {rule}") < text.index(f"iptables -I {rule}")
    assert "sleep" in text and text.rstrip().endswith("exit 1")
    # Batch substitutes shell variables before the shell runs, so none may appear.
    assert "$" not in text
    assert not guard.background and not guard.ignore_exit_status
    container = runner.container
    # The host network is outside DOCKER-USER, so the runner keeps the token.
    assert container.options == "--network host"
    assert list(container.volumes) == [
        "/var/run/docker.sock:/var/run/docker.sock",
        f"{WORK_DIR}:{WORK_DIR}",
    ]
    interface = job.allocation_policy.network.network_interfaces[0]
    assert interface.no_external_ip_address is True
    # A VM with its own public address skips NAT; ingress stays denied by the VPC.
    public = client._build(replace(request, external_ip=True))
    [public_interface] = public.allocation_policy.network.network_interfaces
    assert public_interface.no_external_ip_address is False
    assert public_interface.subnetwork == "s"
    assert job.allocation_policy.service_account.email == request.service_account
    policy = job.allocation_policy.instances[0].policy
    assert policy.machine_type == request.machine_type
    assert policy.boot_disk.image == request.boot_image
    assert job.task_groups[0].task_spec.max_retry_count == 0
    assert list(job.task_groups[0].task_spec.lifecycle_policies) == []

    from ge_core.gcp_batch.client import PREEMPTION_EXIT_CODE, SPOT_PREEMPTION_RETRIES

    spot = client._build(replace(request, provisioning_model="SPOT"))
    task = spot.task_groups[0].task_spec
    assert task.max_retry_count == SPOT_PREEMPTION_RETRIES
    [policy_rule] = task.lifecycle_policies
    assert list(policy_rule.action_condition.exit_codes) == [PREEMPTION_EXIT_CODE]


def test_a_request_can_run_its_container_bridged_and_without_the_docker_socket() -> (
    None
):
    """A job that runs code nobody reviewed names its own options and binds nothing,
    so the metadata guard covers it and the host's Docker daemon stays out of reach."""
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    request = BatchJobRequest(
        job_id="review-runner-1",
        image="host/ge/review-runner@sha256:" + "a" * 64,
        args=[],
        secret_env={},
        plain_env={},
        boot_image="projects/proj/global/images/family/f",
        boot_disk_gb=50,
        provisioning_model="STANDARD",
        service_account="sa@p.iam.gserviceaccount.com",
        machine_type="e2-medium",
        max_run_seconds=60,
        labels={},
        region=REGION,
        container_options="--security-opt seccomp=unconfined",
        container_volumes=(),
    )
    *_, runner = client._build(request).task_groups[0].task_spec.runnables
    assert runner.container.options == "--security-opt seccomp=unconfined"
    assert list(runner.container.volumes) == []


def _bound_request(**overrides: object) -> BatchJobRequest:
    request = BatchJobRequest(
        job_id="ge-x-agent",
        image="host/ge/runner@sha256:" + "a" * 64,
        args=["--phase", "agent"],
        secret_env={},
        plain_env={},
        boot_image="projects/proj/global/images/family/f",
        boot_disk_gb=100,
        provisioning_model="STANDARD",
        service_account="sa@p.iam.gserviceaccount.com",
        machine_type="e2-standard-4",
        max_run_seconds=60,
        labels={},
        region=REGION,
        zone="us-east1-c",
        reservation="ge-x-agent-res",
    )
    return replace(request, **overrides)  # type: ignore[arg-type]


def test_google_batch_job_binds_the_exact_reservation_and_its_zone() -> None:
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    job = client._build(_bound_request())
    policy = job.allocation_policy.instances[0].policy
    assert policy.reservation == "ge-x-agent-res"
    assert list(job.allocation_policy.location.allowed_locations) == [
        "zones/us-east1-c"
    ]


def test_google_batch_job_without_a_reservation_keeps_todays_shape() -> None:
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    assert _bound_request(reservation=None, zone=None).reservation is None
    unpinned = client._build(_bound_request(reservation=None, zone=None))
    assert unpinned.allocation_policy.instances[0].policy.reservation == ""
    assert list(unpinned.allocation_policy.location.allowed_locations) == []
    pinned = client._build(_bound_request(reservation=None))
    assert pinned.allocation_policy.instances[0].policy.reservation == ""
    assert list(pinned.allocation_policy.location.allowed_locations) == [
        "zones/us-east1-c"
    ]


USER = "6f1c2a9e-0d4b-4c51-9a63-2f0e7b1d8c44"
ORG = "2a4e8c10-9b3d-4f6a-81c2-7d5e9f0a1b2c"


def test_google_batch_job_labels_the_job_and_its_vms_with_the_user() -> None:
    """#1796: Batch copies allocation labels onto each VM the billing export bills."""
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    job = client._build(_bound_request(labels={"ge-job-id": "j"}, user_id=USER))
    assert dict(job.labels) == {"ge-job-id": "j", "ge-user": USER}
    assert dict(job.allocation_policy.labels) == {"ge-job-id": "j", "ge-user": USER}
    unowned = client._build(_bound_request(labels={"ge-job-id": "j"}))
    assert dict(unowned.labels) == {"ge-job-id": "j"}
    assert dict(unowned.allocation_policy.labels) == {"ge-job-id": "j"}


@pytest.mark.parametrize("user_id", ["Alice@corp.com", "auth0|42", "a" * 64, ""])
def test_a_user_id_google_refuses_as_a_label_value_is_left_off(user_id: str) -> None:
    """#1796: the CLI stores any id, and Batch refuses a job whose label is invalid."""
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    job = client._build(_bound_request(labels={"ge-job-id": "j"}, user_id=user_id))
    assert dict(job.labels) == {"ge-job-id": "j"}
    assert dict(job.allocation_policy.labels) == {"ge-job-id": "j"}


async def test_every_phase_of_a_trial_is_launched_for_its_submitter(
    tmp_path: Path,
) -> None:
    """#1796 / STA-65: the grader phase reads submitter and org from the handle."""
    h = Harness(tmp_path)
    spec = h.spec().model_copy(update={"submitted_by": USER, "organization_id": ORG})
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert _typed(handle).phase is BatchPhase.GRADER
    assert [request.user_id for request in h.batch.requests] == [USER, USER]
    assert [request.organization_id for request in h.batch.requests] == [ORG, ORG]


async def test_canary_uses_the_same_account_for_its_secret_and_all_attempts(
    tmp_path: Path,
) -> None:
    """A placement retry and the grader use the account from the stored handle."""
    job_id = uuid4()
    account = "canary@proj.iam.gserviceaccount.com"
    h = Harness(
        tmp_path, batch_settings(canary_runner_service_accounts={job_id: account})
    )
    h.batch.async_cancel = True
    await h.launch(h.spec(job_id=job_id))
    assert h.secrets.accessors[f"ge-job-{job_id}"] == account
    assert h.batch.requests[0].service_account == account

    h.settings.canary_runner_service_accounts.clear()
    handle = RunHandle(job_id=job_id)
    agent = h.job_name(job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, CANCELLED)
    handle = await h.runner.status(handle)
    retry = _typed(handle).agent.job_name
    assert retry is not None and retry.endswith("-agent-r1")

    h.batch.set_state(retry, SUCCEEDED)
    await h.ship_done(job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert _typed(handle).phase is BatchPhase.GRADER
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    assert [
        client._build(request).allocation_policy.service_account.email
        for request in h.batch.requests
    ] == [account, account, account]


def test_blank_canary_account_does_not_use_the_shared_runner(tmp_path: Path) -> None:
    """A blank canary entry fails account selection with a shared runner set."""
    job_id = uuid4()
    settings = batch_settings(canary_runner_service_accounts={job_id: ""})
    runner = Harness(tmp_path, settings).runner
    with pytest.raises(
        AssertionError, match="Batch runner service account must be set"
    ):
        runner._runner_account(settings.canary_runner_service_accounts.get(job_id))


async def test_canary_map_does_not_change_a_legacy_handle_or_another_job(
    tmp_path: Path,
) -> None:
    """Only a fresh submission for the exact enrolled UUID can select its account."""
    h = Harness(tmp_path)
    spec = h.spec()
    await h.launch(spec)
    old = json.loads(h.handles.rows[spec.job_id])
    old.pop("runner_service_account", None)
    h.handles.rows[spec.job_id] = json.dumps(old)
    h.settings.canary_runner_service_accounts[spec.job_id] = (
        "canary@proj.iam.gserviceaccount.com"
    )

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(RunHandle(job_id=spec.job_id))
    other = h.spec()
    await h.launch(other)
    assert h.secrets.accessors[f"ge-job-{other.job_id}"] == (
        "runner@proj.iam.gserviceaccount.com"
    )
    assert [request.service_account for request in h.batch.requests] == [
        "runner@proj.iam.gserviceaccount.com"
    ] * 3


async def test_a_canary_regrade_uses_its_own_account_for_its_vm_and_secret(
    tmp_path: Path,
) -> None:
    """Retained output identifies the source, while IAM follows the replacement UUID."""
    source, replacement = uuid4(), uuid4()
    account = "replacement@proj.iam.gserviceaccount.com"
    h = Harness(
        tmp_path,
        batch_settings(
            canary_runner_service_accounts={
                source: "source@proj.iam.gserviceaccount.com",
                replacement: account,
            }
        ),
    )
    spec = h.spec(job_id=replacement)
    spec.harbor_job_config.pop("agents")
    spec.harbor_job_config["source_jobs"] = [
        {"action": "regrade", "type": "cas", "path": f"cas:sha256:{'b' * 64}:{source}"}
    ]

    handle = await h.launch(spec)
    assert _typed(handle).regrade_source_job_id == source
    [request] = h.batch.requests
    assert request.job_id == batch_job_id(replacement, BatchPhase.GRADER)
    assert request.service_account == account
    assert h.secrets.accessors[f"ge-job-{replacement}"] == account


async def test_a_handle_saved_before_1796_runs_its_later_phase_with_no_user(
    tmp_path: Path,
) -> None:
    """#1796 / STA-65: legacy handles omit both `submitted_by` and `organization_id`."""
    h = Harness(tmp_path)
    spec = h.spec().model_copy(update={"submitted_by": USER, "organization_id": ORG})
    live = await h.launch(spec)
    old = json.loads(live.external_ref or "{}")
    del old["submitted_by"]
    del old["organization_id"]
    h.handles.rows[spec.job_id] = json.dumps(old)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(
        RunHandle(job_id=spec.job_id, external_ref=json.dumps(old))
    )
    assert _typed(handle).phase is BatchPhase.GRADER
    assert [request.user_id for request in h.batch.requests] == [USER, None]
    assert [request.organization_id for request in h.batch.requests] == [ORG, None]


async def test_a_regrade_is_launched_for_its_submitter(tmp_path: Path) -> None:
    """#1796 / STA-65: a regrade-only job keeps both submitter and organization id."""
    h = Harness(tmp_path)
    spec = h.spec()
    config = {
        "tasks": spec.harbor_job_config["tasks"],
        "source_jobs": [
            {
                "action": "regrade",
                "type": "cas",
                "path": f"{TASK_PATH_SCHEME}{'b' * 64}:{uuid4()}",
            }
        ],
    }
    spec = spec.model_copy(
        update={
            "harbor_job_config": config,
            "submitted_by": USER,
            "organization_id": ORG,
        }
    )
    handle = await h.runner.submit(spec)
    await h.runner.status(handle)
    assert [request.user_id for request in h.batch.requests] == [USER]
    assert [request.organization_id for request in h.batch.requests] == [ORG]


class _RecordingReservationsApi:
    """Stands in for `compute_v1.ReservationsClient`; records the insert."""

    def __init__(self) -> None:
        self.inserted: list[object] = []
        self.in_use = 0

    def insert(self, *, project: str, zone: str, reservation_resource: object):
        self.inserted.append(reservation_resource)

        class _Op:
            def result(self, timeout: int) -> None:
                return None

        return _Op()

    def get(self, *, project: str, zone: str, reservation: str):
        from google.cloud import compute_v1

        return compute_v1.Reservation(
            name=reservation,
            specific_reservation=compute_v1.AllocationSpecificSKUReservation(
                count=1, in_use_count=self.in_use
            ),
        )


async def test_google_reservation_insert_is_exclusive_and_reports_in_use() -> None:
    from google.cloud import compute_v1

    from ge_core.gcp_batch.client import GoogleReservationClient

    client = GoogleReservationClient.__new__(GoogleReservationClient)
    api = _RecordingReservationsApi()
    client._project = PROJECT
    client._compute = compute_v1
    client._client = api  # type: ignore[assignment]

    hold = await client.reserve("ge-x-agent-res", zone="us-east1-c", machine_type="e2")
    assert hold == ReservationHold("ge-x-agent-res", "us-east1-c", "e2")
    [inserted] = api.inserted
    assert inserted.specific_reservation_required is True  # type: ignore[attr-defined]
    assert inserted.specific_reservation.count == 1  # type: ignore[attr-defined]

    assert await client.in_use_count("ge-x-agent-res", zone="us-east1-c") == 0
    api.in_use = 1
    assert await client.in_use_count("ge-x-agent-res", zone="us-east1-c") == 1


async def test_dataset_selects_its_baked_boot_image_for_both_phases(
    tmp_path: Path,
) -> None:
    baked = "projects/proj/global/images/family/ge-batch-apex-agents"
    h = Harness(
        tmp_path,
        settings=batch_settings(dataset_boot_images={"apex-agents": baked}),
    )
    spec = h.spec(dataset="apex-agents", provisioning_model="SPOT")
    handle = await h.launch(spec)
    assert h.batch.requests[0].boot_image == baked
    assert h.batch.requests[0].provisioning_model == "SPOT"
    assert _typed(handle).boot_image == baked

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert h.batch.requests[1].boot_image == baked
    assert h.batch.requests[1].provisioning_model == "SPOT"

    other = await h.launch(h.spec(dataset="unbaked"))
    assert h.batch.requests[2].boot_image == h.settings.boot_image
    assert h.batch.requests[2].provisioning_model == "STANDARD"
    assert _typed(other).provisioning_model == "STANDARD"


async def test_each_phase_record_keeps_the_harbor_commit_its_vm_reported(
    tmp_path: Path,
) -> None:
    """The commit in each phase's done.json reaches its record, so ingest can name
    the Harbor that wrote a trial's record and any refusal in it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent_commit, grader_commit = "a" * 40, "8b4b2d46b42f9082cd556fb1a95fef857ffee051"
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT, harbor_commit=agent_commit)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER, harbor_commit=grader_commit)

    handle = await h.runner.status(handle)

    typed = _typed(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert typed.agent.harbor_commit == agent_commit
    assert typed.grader is not None
    assert typed.grader.harbor_commit == grader_commit


async def test_a_stalled_placement_advances_to_the_candidates_next_machine_type(
    tmp_path: Path,
) -> None:
    """Machine-type fallback is the candidate's ordered machine list (164 U4)."""
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, SCHEDULED, at=h.now)

    # Under the per-attempt limit (measured from SCHEDULED, not QUEUED): nothing moves.
    h.now += timedelta(seconds=300)
    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 1 and h.batch.cancelled == []

    # Past it: cancellation is requested, the target is durable, no replacement
    # until Batch confirms the original is CANCELLED.
    h.now += timedelta(seconds=400)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [first]
    assert len(h.batch.requests) == 1
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region, target.zone) == (0, REGION, None)
    assert target.machine_type == "n2-standard-4" and not target.skip_quota_check
    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 1

    h.batch.set_state(first, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert h.batch.requests[1].machine_type == "n2-standard-4"
    assert h.batch.requests[1].region == REGION
    typed = _typed(handle)
    assert typed.agent.machine_type == "n2-standard-4" and typed.agent.attempt == 1
    assert typed.agent.candidate_index == 0 and typed.agent.region == REGION
    assert typed.machine_type == h.settings.machine_type  # the request's preference
    assert typed.advance_pending is None
    assert typed.agent.job_name is not None
    assert typed.agent.job_name.endswith("-agent-r1")

    # The candidate list is exhausted: a second stall waits for the total budget
    # instead of looping, and the budget then terminalizes retryably.
    h.batch.set_state(typed.agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)  # 1400 s since the first reserve attempt
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2 and h.batch.cancelled == [first]
    h.now += timedelta(seconds=500)  # 1900 s: past placement_total_seconds
    handle = await h.runner.status(handle)
    # Devin r7: the live job is cancelled first; nothing is released until
    # Batch reports it stopped.
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [first, typed.agent.job_name]
    assert h.secrets.deleted == []
    h.batch.set_state(typed.agent.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_stage == "agent" and handle.failure_retryable is True
    assert h.batch.cancelled == [first, typed.agent.job_name]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


async def test_a_pre_upgrade_handle_with_instance_template_still_polls(
    tmp_path: Path,
) -> None:
    """Exact schema-version-1 handle written before inline policies (PR 129)."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    old = json.loads(live.external_ref or "{}")
    for key in (
        "boot_image",
        "provisioning_model",
        "placement_attempts",
        "fallback_pending",
    ):
        old.pop(key, None)
    old["instance_template"] = (
        "projects/proj/global/instanceTemplates/ge-batch-runner-x"
    )
    stale = live.model_copy(update={"external_ref": json.dumps(old)})

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    advanced = await h.runner.status(stale)
    assert advanced.status is RunStatus.RUNNING
    assert _typed(advanced).phase is BatchPhase.GRADER
    # The grader phase boots the configured image when the old handle has none.
    assert h.batch.requests[1].boot_image == h.settings.boot_image


def test_an_older_worker_reads_a_handle_with_newer_fields() -> None:
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    newer = GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="r",
        bucket="b",
        agent=PhaseRecord(job_name="projects/p/locations/r/jobs/x"),
    ).model_dump()
    newer["future_field"] = {"added": "later"}
    newer["agent"]["future_phase_field"] = 1
    handle = GcpBatchHandle.model_validate(newer)
    assert handle.project == "p" and not hasattr(handle, "future_field")
    assert handle.agent.job_name == "projects/p/locations/r/jobs/x"
    assert not hasattr(handle.agent, "future_phase_field")


async def test_a_failed_fallback_cancel_is_retried_on_a_later_poll(
    tmp_path: Path,
) -> None:
    """A failed fallback cancel is retried on a later poll."""
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    h.batch.cancel_failures = 1
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=700)

    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    # Intent was written before the cancel call failed.
    assert _typed(await h.runner.read_handle(spec.job_id)).advance_pending is not None
    assert h.batch.cancelled == []

    handle = await h.runner.status(await h.runner.read_handle(spec.job_id))
    assert h.batch.cancelled == [first]
    assert len(h.batch.requests) == 1
    handle = await h.runner.status(handle)
    assert h.batch.cancelled == [first]  # in progress: not requested again

    h.batch.set_state(first, CANCELLED)
    await h.runner.status(handle)
    assert len(h.batch.requests) == 2


@pytest.mark.parametrize(
    "transport_error",
    [
        OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"),
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        UnavailableChannelError("channel unavailable"),
    ],
)
async def test_status_rebuilds_the_client_bundle_after_a_network_change(
    tmp_path: Path, transport_error: Exception
) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.launch()
    h.fresh.jobs.update(h.stale.jobs)
    h.stale.fail_get_error = transport_error

    current = await h.runner.status(handle)

    assert current.status is RunStatus.RUNNING, current.error
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_status_rebuilds_all_clients_when_object_storage_loses_the_network(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.launch()
    job_name = h.stale._name(batch_job_id(h.spec.job_id, BatchPhase.AGENT))
    h.stale.set_state(job_name, SUCCEEDED)
    h.fresh.jobs.update(h.stale.jobs)
    h.stale_named.read_error = OSError(
        errno.EADDRNOTAVAIL, "Can't assign requested address"
    )

    current = await h.runner.status(handle)

    assert current.status is RunStatus.FAILED
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_reconcile_rebuilds_the_client_bundle_after_a_network_change(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    h.stale.list_jobs_error = ConnectionError(
        "HTTPSConnectionPool: [Errno 49] Can't assign requested address"
    )

    report = await h.runner.reconcile([], [])

    assert report == ReconcileReport()
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_status_retries_a_network_change_only_once(tmp_path: Path) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.launch()
    h.fresh.jobs.update(h.stale.jobs)
    error = OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
    h.stale.fail_get_error = error
    h.fresh.fail_get_error = error

    with pytest.raises(OSError, match="assign requested address") as caught:
        await h.runner.status(handle)

    assert h.built == 2
    assert h.closed == ["stale", "fresh"]
    assert caught.value.__cause__ is error
    assert len(h.delays) == 1
    assert 0.2 <= h.delays[0] <= 0.3


async def test_simultaneous_failures_create_one_replacement_bundle(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    h.stale = SimultaneousFailureBatch()
    handle = await h.launch()
    h.fresh.jobs.update(h.stale.jobs)
    h.stale.fail_together = True

    first, second = await asyncio.gather(
        h.runner.status(handle), h.runner.status(handle)
    )

    assert first.status is RunStatus.RUNNING
    assert second.status is RunStatus.RUNNING
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_client_acquisition_waits_for_a_concurrent_discard(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    stale = await h.runner._c()
    await h.runner._clients_lock.acquire()
    discard = asyncio.create_task(h.runner._discard_clients(stale))
    await asyncio.sleep(0)
    acquisition = asyncio.create_task(h.runner._c())
    await asyncio.sleep(0)

    assert not acquisition.done()
    h.runner._clients_lock.release()
    await discard
    acquired = await acquisition

    assert acquired is not stale
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_status_does_not_rebuild_clients_for_an_unrelated_failure(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    handle = await h.launch()
    h.stale.fail_get_error = RuntimeError("permission denied")

    with pytest.raises(RuntimeError, match="permission denied"):
        await h.runner.status(handle)

    assert h.built == 1
    assert h.closed == []


async def test_close_disposes_the_current_client_bundle_exactly_once(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    await h.runner.ensure_ready()

    await h.runner.close()
    await h.runner.close()

    assert h.built == 1
    assert h.closed == ["stale"]
    with pytest.raises(RuntimeError, match="runner is closed"):
        await h.runner.ensure_ready()


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("operation", ["configured_probe", "pinned_probe", "submit"])
async def test_adapter_copies_share_lazy_client_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warm: bool, operation: str
) -> None:
    """Private probes and launches share a lazy bundle owned by the original."""
    h, _, _, _, repository, old, _, _ = _fresh_probe_harness(tmp_path, monkeypatch)
    pinned = repository + "@" + old
    original_factory = h.runner._clients_factory
    close = AsyncMock()

    async def clients() -> GcpBatchClients:
        """Track the production bundle's single shutdown callback."""
        return replace(await original_factory(), close=close)

    factory = AsyncMock(side_effect=clients)
    h.runner._clients_factory = factory
    if warm:
        await h.runner._c()
    candidate = h.runner.for_runner_image(pinned)
    nested = candidate.for_runner_image(pinned)
    assert factory.await_count == int(warm)

    if operation == "submit":
        handle = await nested.submit(h.spec())
        await nested.status(handle)
        assert h.batch.requests[0].image == pinned
    else:
        for _ in range(2):
            if operation == "configured_probe":
                result = await h.runner.inspect_runner_image()
            else:
                result = await nested.inspect_runner_image(pinned)
            assert result == ([], pinned)
    assert factory.await_count == 1
    close.assert_not_awaited()

    await nested.close()
    await candidate.close()
    close.assert_not_awaited()
    assert await nested._c() is await h.runner._c()
    assert factory.await_count == 1
    await h.runner.close()
    await h.runner.close()
    close.assert_awaited_once()
    for runner in (h.runner, candidate, nested):
        with pytest.raises(RuntimeError, match="runner is closed"):
            await runner._c()


async def test_copied_adapter_transport_recovery_updates_shared_owner(
    tmp_path: Path,
) -> None:
    """Recovery replaces the original's bundle, including preexisting copies."""
    h = RecoveryHarness(tmp_path)
    candidate = h.runner.for_runner_image(IMAGE_PIN)
    sibling = h.runner.for_runner_image(IMAGE_PIN)

    async def read(clients: GcpBatchClients) -> object:
        """Fail only the first bundle at the normal provider transport boundary."""
        if clients.batch is h.stale:
            raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
        return clients.batch

    assert await candidate._provider_read("batch.get", read) is h.fresh
    assert (await h.runner._c()).batch is h.fresh
    assert (await sibling._c()).batch is h.fresh
    assert h.built == 2 and h.closed == ["stale"]
    await candidate.close()
    assert h.closed == ["stale"]
    await h.runner.close()
    await h.runner.close()
    assert h.closed == ["stale", "fresh"]


async def test_copied_adapters_discard_the_shared_bundle_once(
    tmp_path: Path,
) -> None:
    """Concurrent stale copies cannot close or retain the owner's replacement."""
    h = RecoveryHarness(tmp_path)
    candidate = h.runner.for_runner_image(IMAGE_PIN)
    sibling = candidate.for_runner_image(IMAGE_PIN)
    stale = await h.runner._c()
    assert await candidate._c() is stale
    await asyncio.gather(
        candidate._discard_clients(stale),
        sibling._discard_clients(stale),
        h.runner._discard_clients(stale),
    )
    assert h.closed == ["stale"]
    fresh = await sibling._c()
    await candidate._discard_clients(stale)
    assert await h.runner._c() is fresh
    assert await candidate._c() is fresh
    assert h.built == 2 and h.closed == ["stale"]
    await h.runner.close()
    assert h.closed == ["stale", "fresh"]


@pytest.mark.parametrize("outcome", ["released", "absent", "timeout"])
async def test_factory_pause_fallback_closes_the_exact_reservation_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """The factory gives Pause a temporary, worker-scoped exact-name client."""
    from ge_core.adapters import factory as factory_module
    from ge_core.gcp_batch import client as client_module
    from ge_core.gcp_batch import objects as objects_module
    from ge_core.gcp_batch import placement as placement_module

    worker = object()
    name, zone = "ge-trial-agent-r0-res", "us-east1-b"
    hold = ReservationHold(name, zone, "e2-standard-4")
    compute = SimpleNamespace(
        find=AsyncMock(return_value=None if outcome == "absent" else hold),
        release=AsyncMock(
            side_effect=TimeoutError("delete unconfirmed")
            if outcome == "timeout"
            else None
        ),
        close=AsyncMock(),
    )
    open_compute = Mock(return_value=compute)
    idle = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(
        factory_module, "gcp_worker_credentials", AsyncMock(return_value=worker)
    )
    monkeypatch.setattr(factory_module, "gcs_client", Mock(return_value=object()))
    monkeypatch.setattr(client_module, "GoogleBatchClient", Mock(return_value=idle))
    monkeypatch.setattr(client_module, "GoogleSecretClient", Mock(return_value=idle))
    monkeypatch.setattr(client_module, "GoogleReservationClient", open_compute)
    monkeypatch.setattr(objects_module, "GcsNamedObjectStore", Mock(return_value=idle))
    monkeypatch.setattr(
        placement_module, "GoogleCapacityClient", Mock(return_value=idle)
    )
    runner = build_gcp_batch_runner(
        Settings(
            data_dir=tmp_path,
            storage=StorageSettings(backend=StorageBackend.LOCAL),
            gcpbatch=batch_settings(reserve_first=False),
        )
    )
    assert runner is not None
    try:
        clients = await runner.client_channels()
        assert clients.reservations is None
        open_compute.assert_not_called()
        cleanup = clients.release_pause_reservation
        assert cleanup is not None
        if outcome == "timeout":
            with pytest.raises(TimeoutError, match="delete unconfirmed"):
                await cleanup(name)
        else:
            assert await cleanup(name) is (outcome == "released")
        open_compute.assert_called_once_with(project=PROJECT, credentials=worker)
        compute.find.assert_awaited_once_with(name)
        if outcome == "absent":
            compute.release.assert_not_awaited()
        else:
            compute.release.assert_awaited_once_with(name, zone=zone)
        compute.close.assert_awaited_once()
    finally:
        await runner.close()


@pytest.mark.parametrize("pool_size", [100, 1000])
async def test_factory_bundle_close_invokes_every_gcp_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pool_size: int
) -> None:
    """Closing the factory bundle closes every GCP client it built."""
    from ge_core.adapters import factory as factory_module
    from ge_core.gcp_batch import client as client_module
    from ge_core.gcp_batch import objects as objects_module
    from ge_core.gcp_batch import placement as placement_module

    closed: list[str] = []

    class Closable:
        def __init__(self, name: str) -> None:
            self.name = name

        async def close(self) -> None:
            closed.append(self.name)

    worker = object()
    impersonated: list[str] = []
    secret_kwargs: list[dict] = []
    storage_kwargs: list[dict[str, object]] = []

    def storage_client(**kwargs: object) -> object:
        """Record each Batch storage client's transport configuration."""
        storage_kwargs.append(kwargs)
        return object()

    def impersonate(account: str) -> object:
        """Record which account the factory impersonates; return its credentials."""
        impersonated.append(account)
        return worker

    def secret_client(**kwargs: object) -> Closable:
        """Record what the Secret Manager client was built with."""
        secret_kwargs.append(kwargs)
        return Closable("secrets")

    monkeypatch.setattr("ge_core.gcp_batch.credentials.worker_credentials", impersonate)
    monkeypatch.setattr(factory_module, "gcs_client", storage_client)
    monkeypatch.setattr(
        client_module, "GoogleBatchClient", lambda **_kwargs: Closable("batch")
    )
    monkeypatch.setattr(client_module, "GoogleSecretClient", secret_client)
    monkeypatch.setattr(
        client_module,
        "GoogleReservationClient",
        lambda **_kwargs: Closable("reservations"),
    )
    monkeypatch.setattr(
        objects_module,
        "GcsNamedObjectStore",
        lambda *_args, **_kwargs: Closable("named"),
    )
    monkeypatch.setattr(
        placement_module,
        "GoogleCapacityClient",
        lambda **_kwargs: Closable("capacity"),
    )
    cas_kwargs: list[dict] = []

    def cas_store(bucket, *_args, **kwargs):
        """Record the shared-CAS adapter's arguments."""
        cas_kwargs.append(kwargs)
        return Closable(f"gcs:{bucket}")

    monkeypatch.setattr(factory_module, "GcsStorage", cas_store)
    settings = Settings(
        data_dir=tmp_path,
        storage=StorageSettings(
            backend=StorageBackend.GCS,
            bucket="task-cas",
            http_pool_size=pool_size,
            project=PROJECT,
            signing_service_account="signer@proj.iam.gserviceaccount.com",
        ),
        gcpbatch=batch_settings(reserve_first=True, zones=["us-east1-b"]),
    )
    runner = build_gcp_batch_runner(settings)
    assert runner is not None

    await runner.ensure_ready()
    await runner.close()

    # The shared CAS's tree store closes; #710 removed the batch-bucket store.
    assert sorted(closed) == [
        "batch",
        "capacity",
        "gcs:task-cas",
        "named",
        "reservations",
        "secrets",
    ]
    account = settings.gcpbatch.worker_service_account
    assert impersonated == [account]
    assert secret_kwargs == [
        {"project": PROJECT, "credentials": worker, "worker_email": account}
    ]

    assert (
        storage_kwargs
        == [{"project": PROJECT, "credentials": worker, "http_pool_size": pool_size}]
        * 2
    )
    assert [kwargs["http_pool_size"] for kwargs in cas_kwargs] == [pool_size]


async def test_google_secret_ensure_rides_out_a_transient_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One 503 from Secret Manager no longer fails the launch: the write is repeated."""
    from google.api_core.exceptions import NotFound, ServiceUnavailable

    from ge_core.gcp_batch import client as client_module

    retry = client_module._SECRET_RETRY.with_delay(initial=0.0, maximum=0.0)
    monkeypatch.setattr(client_module, "_SECRET_RETRY", retry)
    payload = b'{"credential":"opaque"}'

    class FlakySecrets:
        """A Secret Manager client whose first version write answers 503."""

        def __init__(self) -> None:
            """No secret version yet, an empty policy and no write attempted."""
            self.calls = 0
            self.policy = SimpleNamespace(bindings=_Bindings())

        def create_secret(self, **_kwargs: object) -> None:
            """Create the secret; the real call's result is unused."""
            return None

        def get_iam_policy(self, **_kwargs: object) -> SimpleNamespace:
            """Return the one policy this fake keeps."""
            return self.policy

        def set_iam_policy(self, **_kwargs: object) -> None:
            """Accept the policy write."""
            return None

        def access_secret_version(self, **_kwargs: object) -> None:
            """No version has been written, so the latest one is missing."""
            raise NotFound("no version yet")

        def add_secret_version(self, **_kwargs: object) -> SimpleNamespace:
            """Fail the first write with 503, then return version 1."""
            self.calls += 1
            if self.calls == 1:
                raise ServiceUnavailable("The service is currently unavailable.")
            return SimpleNamespace(name="projects/proj/secrets/ge-plugin-1/versions/1")

    raw = FlakySecrets()
    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project = PROJECT
    client._worker_email = "worker@proj.iam.gserviceaccount.com"
    client._client = raw

    version = await client.ensure_secret(
        "ge-plugin-1",
        payload,
        accessor="runner@proj.iam.gserviceaccount.com",
        labels={MANAGED_LABEL: "true"},
    )

    assert version.endswith("/versions/1")
    assert raw.calls == 2


class _Bindings(list):
    """A policy's bindings, which the real client grows with `add`."""

    def add(self, *, role: str, members: list[str]) -> None:
        """Append one binding the way the protobuf list does."""
        self.append(SimpleNamespace(role=role, members=list(members)))


@pytest.mark.parametrize("deleted", [False, True])
async def test_binding_an_existing_held_version_uses_the_requested_resource(deleted):
    """A numeric response root leaves the requested IAM resource and version intact."""
    from google.api_core.exceptions import NotFound

    from ge_core.gcp_batch.client import SecretVersionMissing

    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project = PROJECT
    client._worker_email = "worker@example.test"
    raw = Mock()
    client._client = raw
    secret_id = "ge-job-test-grader"
    resource = f"projects/{PROJECT}/secrets/{secret_id}"
    version = f"{resource}/versions/7"
    raw.access_secret_version.return_value = SimpleNamespace(
        name=f"projects/123456789012/secrets/{secret_id}/versions/7",
        payload=SimpleNamespace(data=b"grader payload"),
    )
    policy = SimpleNamespace(bindings=_Bindings())
    raw.get_iam_policy.return_value = policy
    if deleted:
        raw.get_iam_policy.side_effect = NotFound("cleanup removed the secret")

    async def bind() -> str:
        """Grant the runner access to the held resource."""
        return await client.ensure_secret(
            secret_id,
            b"grader payload",
            accessor="runner@example.test",
            labels={},
            existing_version=version,
        )

    if deleted:
        with pytest.raises(SecretVersionMissing):
            await bind()
        raw.set_iam_policy.assert_not_called()
    else:
        assert await bind() == version
        [binding] = policy.bindings
        assert binding.role == "roles/secretmanager.secretAccessor"
        assert set(binding.members) == {
            "serviceAccount:worker@example.test",
            "serviceAccount:runner@example.test",
        }
        raw.set_iam_policy.assert_called_once_with(
            request={"resource": resource, "policy": policy}
        )
    raw.access_secret_version.assert_called_once_with(request={"name": version})
    raw.get_iam_policy.assert_called_once_with(request={"resource": resource})
    raw.create_secret.assert_not_called()
    raw.add_secret_version.assert_not_called()


async def test_google_secret_ensure_reuses_only_an_exact_existing_payload() -> None:
    payload = b'{"credential":"opaque"}'

    class RawSecrets:
        def __init__(self) -> None:
            members = [
                "serviceAccount:runner@proj.iam.gserviceaccount.com",
                "serviceAccount:worker@proj.iam.gserviceaccount.com",
            ]
            self.policy = SimpleNamespace(
                bindings=[
                    SimpleNamespace(
                        role="roles/secretmanager.secretAccessor", members=members
                    )
                ]
            )
            self.version_adds = 0

        def create_secret(self, **_kwargs: object) -> None:
            return None

        def get_iam_policy(self, **_kwargs: object) -> SimpleNamespace:
            return self.policy

        def access_secret_version(self, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                name="projects/proj/secrets/ge-job-1/versions/7",
                payload=SimpleNamespace(data=payload),
            )

        def add_secret_version(self, **_kwargs: object) -> None:
            self.version_adds += 1
            raise AssertionError("an exact existing payload must be reused")

    raw = RawSecrets()
    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project = PROJECT
    client._worker_email = "worker@proj.iam.gserviceaccount.com"
    client._client = raw

    version = await client.ensure_secret(
        "ge-job-1",
        payload,
        accessor="runner@proj.iam.gserviceaccount.com",
        labels={MANAGED_LABEL: "true"},
    )

    assert version.endswith("/versions/7")
    assert raw.version_adds == 0


async def test_google_secret_held_for_the_worker_opens_on_a_later_call() -> None:
    """No accessor binds the worker alone; the same payload with one adds only it."""
    from google.api_core.exceptions import NotFound

    payload = b'{"judge_credential":"opaque"}'

    class RawSecrets:
        """A Secret Manager client that keeps one policy and one version."""

        def __init__(self) -> None:
            """Start with nobody bound and no version."""
            self.policy = SimpleNamespace(bindings=_Bindings())
            self.stored: bytes | None = None

        def create_secret(self, **_kwargs: object) -> None:
            """Create the secret; the real call's result is unused."""

        def get_iam_policy(self, **_kwargs: object) -> SimpleNamespace:
            """Return the one policy this fake keeps."""
            return self.policy

        def set_iam_policy(self, **_kwargs: object) -> None:
            """Accept the policy write."""

        def access_secret_version(self, **_kwargs: object) -> SimpleNamespace:
            """Return the stored version, or answer that there is none."""
            if self.stored is None:
                raise NotFound("no version yet")
            return SimpleNamespace(
                name="v/1", payload=SimpleNamespace(data=self.stored)
            )

        def add_secret_version(self, *, parent: str, payload: Any) -> SimpleNamespace:
            """Store the one version."""
            self.stored = payload.data
            return SimpleNamespace(name="v/1")

    raw = RawSecrets()
    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project = PROJECT
    client._worker_email = "worker@proj.iam.gserviceaccount.com"
    client._client = raw

    async def readers(accessor: str | None) -> set[str]:
        """Ensure the secret for *accessor* and return who may read it."""
        await client.ensure_secret("ge-job-1", payload, accessor=accessor, labels={})
        [binding] = raw.policy.bindings
        return set(binding.members)

    worker = "serviceAccount:worker@proj.iam.gserviceaccount.com"
    assert await readers(None) == {worker}
    assert await readers("runner@proj.iam.gserviceaccount.com") == {
        worker,
        "serviceAccount:runner@proj.iam.gserviceaccount.com",
    }


async def test_google_secret_promote_checks_prior_reuses_exact_never_recreates() -> (
    None
):
    """`promote_secret` checks `expected_prior`, reuses equal latest after 503,
    refuses conflicts, and never recreates missing secrets."""
    from google.api_core.exceptions import NotFound, ServiceUnavailable

    from ge_core.gcp_batch.client import SecretVersionMissing

    ungraded = b'{"judge_credential":null}'
    promoted = b'{"judge_credential":{"env":{"OPENAI_API_KEY":"k"}}}'

    class RawSecrets:
        """Minimal fake `SecretManagerServiceClient` for `promote_secret`."""

        def __init__(self) -> None:
            """Start with v1 (`ungraded`) and zero write calls."""
            self.versions: list[bytes] | None = [ungraded]
            self.create_calls = 0
            self.policy_writes = 0
            self.add_calls = 0
            self.fail_after_add = False

        def create_secret(self, **_kwargs: object) -> None:
            """Refuse unexpected secret creation during promotion."""
            self.create_calls += 1
            raise AssertionError("promote_secret must never create a secret")

        def set_iam_policy(self, **_kwargs: object) -> None:
            """Refuse unexpected IAM edits during promotion."""
            self.policy_writes += 1
            raise AssertionError("promote_secret must never edit IAM policy")

        def access_secret_version(self, *, request: dict[str, str]) -> SimpleNamespace:
            """Return latest version or raise `NotFound` when deleted."""
            if not self.versions:
                raise NotFound("missing secret")
            return SimpleNamespace(
                name=f"projects/{PROJECT}/secrets/ge-job-1/versions/{len(self.versions)}",
                payload=SimpleNamespace(data=self.versions[-1]),
            )

        def add_secret_version(self, *, parent: str, payload: Any) -> SimpleNamespace:
            """Append one version and optionally inject one 503 after write."""
            self.add_calls += 1
            assert self.versions is not None
            self.versions.append(payload.data)
            if self.fail_after_add:
                self.fail_after_add = False
                raise ServiceUnavailable("503 after version write")
            return SimpleNamespace(name=f"{parent}/versions/{len(self.versions)}")

    raw = RawSecrets()
    client = GoogleSecretClient.__new__(GoogleSecretClient)
    client._project = PROJECT
    client._worker_email = "worker@proj.iam.gserviceaccount.com"
    client._client = raw

    # Transient 503 right after writing v2: retry sees latest == promoted and reuses v2.
    raw.fail_after_add = True
    version = await client.promote_secret("ge-job-1", promoted, expected_prior=ungraded)
    assert version.endswith("/versions/2")
    assert raw.add_calls == 1
    assert raw.versions == [ungraded, promoted]

    # Explicit idempotent retry reuses v2 with zero additional version writes.
    assert (
        await client.promote_secret("ge-job-1", promoted, expected_prior=ungraded)
        == version
    )
    assert raw.add_calls == 1
    resolved_name, resolved_bytes = await client.resolve_secret_version(
        f"projects/{PROJECT}/secrets/ge-job-1/versions/latest"
    )
    assert (resolved_name, resolved_bytes) == (version, promoted)

    # Unrelated latest payload conflicts without writing a version.
    raw.versions = [b'{"other":"value"}']
    with pytest.raises(ValueError, match="conflicts"):
        await client.promote_secret("ge-job-1", promoted, expected_prior=ungraded)
    assert raw.add_calls == 1

    # Deleted secret after cancellation raises SecretVersionMissing and never recreates.
    raw.versions = None
    with pytest.raises(SecretVersionMissing):
        await client.promote_secret("ge-job-1", promoted, expected_prior=ungraded)
    with pytest.raises(SecretVersionMissing):
        await client.read_secret_version(
            f"projects/{PROJECT}/secrets/ge-job-1/versions/latest"
        )
    assert raw.create_calls == 0
    assert raw.policy_writes == 0
    assert raw.add_calls == 1


async def test_status_discards_clients_but_does_not_repeat_a_cancel_action(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    h = RecoveryHarness(tmp_path, clock=lambda: now + timedelta(seconds=700))
    handle = await h.launch()
    job_name = batch_job_id(h.spec.job_id, BatchPhase.AGENT)
    h.stale.set_state(h.stale._name(job_name), SCHEDULED, at=now)
    h.stale.cancel_error = OSError(
        errno.EADDRNOTAVAIL, "Can't assign requested address"
    )

    with pytest.raises(OSError, match="assign requested address"):
        await h.runner.status(handle)

    assert h.stale.cancel_attempts == 1
    assert h.fresh.cancel_attempts == 0
    assert h.built == 1
    assert h.closed == ["stale"]
    await h.runner.ensure_ready()
    assert h.built == 2


async def test_durable_submit_retry_reuses_an_ambiguously_created_secret_version(
    tmp_path: Path,
) -> None:
    h = RecoveryHarness(tmp_path)
    h.secrets.fail_after_version = True

    with pytest.raises(OSError, match="assign requested address"):
        await h.runner.submit(h.spec)

    handle = await h.runner.submit(h.spec)

    assert handle.status is RunStatus.RUNNING
    assert h.secrets.ensure_calls == 2
    assert h.secrets.version_adds == 1
    assert h.built == 2
    assert h.closed == ["stale"]


async def test_a_capacity_exhausted_event_triggers_fallback_before_the_timeout(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)
    h.batch.set_state(
        first,
        "SCHEDULED",
        at=h.now,
        description=(
            "VM in Managed Instance Group meets error: Batch Error: code - "
            "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED, description - error count is 1"
        ),
    )
    h.now += timedelta(seconds=60)  # well under placement_timeout_seconds
    handle = await h.runner.status(handle)
    assert h.batch.cancelled == [first]
    target = _typed(handle).advance_pending
    assert target is not None and target.machine_type == "n2-standard-4"
    assert target.candidate_index == 0 and target.region == REGION


def _reserving(
    tmp_path: Path, available: set[tuple[str, str]], **overrides: object
) -> Harness:
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True,
            zones=["us-east1-b", "us-east1-c"],
            fallback_machine_type="c2d-standard-4",
            **overrides,
        ),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


TWO_REGIONS = [
    {
        "region": "us-east1",
        "zones": ["us-east1-b", "us-east1-c"],
        "machine_types": ["e2-standard-4"],
    },
    {
        "region": "us-central1",
        "zones": ["us-central1-a"],
        "subnetwork": "ge-batch-subnet-us-central1",
        "machine_types": ["e2-standard-4"],
    },
]
ALL_TWO_REGION_ZONES = {
    ("us-east1-b", "e2-standard-4"),
    ("us-east1-c", "e2-standard-4"),
    ("us-central1-a", "e2-standard-4"),
}


def _two_regions(
    tmp_path: Path, available: set[tuple[str, str]], **overrides: object
) -> Harness:
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True, placements=TWO_REGIONS, **overrides
        ),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


async def test_reserve_first_holds_capacity_before_the_batch_job(
    tmp_path: Path,
) -> None:
    # e2 (the default) is exhausted everywhere; c2d exists in the second zone.
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)

    [request] = h.batch.requests
    assert request.machine_type == "c2d-standard-4" and request.zone == "us-east1-c"
    typed = _typed(handle)
    assert (
        typed.agent.reservation == f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    )
    assert typed.agent.zone == "us-east1-c"
    assert typed.agent.reservation_state == "held"
    # AE3: the Batch job names the exact hold and allows only its zone.
    assert request.reservation == typed.agent.reservation
    assert list(h.reservations.held) == [typed.agent.reservation]  # type: ignore[attr-defined]

    # Agent done: its reservation is released before the grader reserves its own.
    h.batch.set_state(
        request.job_id and h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED
    )
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert h.reservations.released == [
        f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    ]  # type: ignore[attr-defined]
    assert typed.agent.reservation is None
    assert typed.agent.reservation_state == "released"
    assert typed.grader is not None and typed.grader.reservation is not None
    assert h.batch.requests[1].zone == "us-east1-c"
    assert h.batch.requests[1].reservation == typed.grader.reservation

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_a_reservation_hold_marks_capacity_acquired_before_boot(
    tmp_path: Path,
) -> None:
    """183: reserve-then-run secures the VM at the hold, well ahead of Batch's
    own RUNNING event; `started_at` (boot) still waits for that event."""
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.agent.reservation_state == "held"
    assert typed.agent.capacity_acquired_at is not None
    assert typed.agent.running_at is None
    assert handle.capacity_acquired_at is not None
    assert handle.started_at is None

    h.batch.set_state(typed.agent.job_name, RUNNING)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.running_at is not None
    assert typed.agent.capacity_acquired_at < typed.agent.running_at
    assert handle.started_at == typed.agent.running_at
    assert handle.capacity_acquired_at == typed.agent.capacity_acquired_at


async def test_on_demand_placement_has_no_earlier_signal_than_running(
    tmp_path: Path,
) -> None:
    """183: without a reservation, Batch's own RUNNING is the only capacity
    signal available, so `capacity_acquired_at` and `started_at` coincide."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.agent.capacity_acquired_at is None
    assert handle.capacity_acquired_at is None
    assert handle.started_at is None

    h.batch.set_state(typed.agent.job_name, RUNNING)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.capacity_acquired_at == typed.agent.running_at
    assert handle.capacity_acquired_at == handle.started_at


async def test_no_capacity_anywhere_creates_no_batch_job(tmp_path: Path) -> None:
    """183: a genuine zone stockout everywhere refuses promptly and retryably
    instead of queueing an unbound job that would sit SCHEDULED."""
    h = _reserving(tmp_path, set())
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests == []
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    # Every zone x machine type was probed once before refusing.
    assert len(h.reservations.attempts) == 4  # type: ignore[attr-defined]
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    assert handle.failure_retryable is True


async def test_no_capacity_waits_when_the_pacer_is_global(tmp_path: Path) -> None:
    """183: when CPUS_ALL_REGIONS is what binds, no region or zone move can
    help, so the runner waits for the next wave rather than refusing."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # no headroom project-wide
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests == []
    assert handle.status is RunStatus.RUNNING
    assert handle.failure_reason is None


async def test_no_capacity_stays_at_the_seeded_candidate(tmp_path: Path) -> None:
    """Macroscope r5: no eligible capacity anywhere must not drag a sibling, and
    with it the group's decision, to the last declared region."""
    h = _two_regions(tmp_path, set())
    obs = RecordingObserver()
    handle = await h.launch(h.spec(placement_candidate_index=0), observer=obs)
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    started = [e for e in obs.events if e[0] == "started"]
    assert started[-1][1] == 0 and started[-1][2] == "us-east1"


async def test_reconcile_releases_reservations_of_terminal_jobs(tmp_path: Path) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    live = h.spec()
    await h.launch(live)
    gone = h.spec()
    await h.launch(gone)
    report = await h.runner.reconcile(
        active_job_ids=[live.job_id], known_job_ids=[live.job_id, gone.job_id]
    )
    assert report.released_reservations == [
        f"{batch_job_id(gone.job_id, BatchPhase.AGENT)}-res"
    ]
    assert list(h.reservations.held) == [  # type: ignore[attr-defined]
        f"{batch_job_id(live.job_id, BatchPhase.AGENT)}-res"
    ]


async def test_a_reservation_left_by_a_crash_is_adopted_not_duplicated(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "c2d-standard-4")}
    )
    spec = h.spec()
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    # A previous attempt reserved the fallback in the second zone, then died.
    h.reservations.held[name] = ("us-east1-c", "c2d-standard-4")  # type: ignore[attr-defined]

    handle = await h.launch(spec)
    [request] = h.batch.requests
    assert request.machine_type == "c2d-standard-4" and request.zone == "us-east1-c"
    assert list(h.reservations.held) == [name]  # type: ignore[attr-defined]
    typed = _typed(handle)
    assert typed.agent.machine_type == "c2d-standard-4"
    assert typed.machine_type == h.settings.machine_type


async def test_a_crash_left_reservation_keeps_computes_own_creation_time(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    # A previous attempt reserved capacity well before this poll ever ran.
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    actually_acquired = h.now - timedelta(minutes=45)
    h.reservations.created_at[name] = actually_acquired  # type: ignore[attr-defined]

    handle = await h.launch(spec)
    typed = _typed(handle)
    assert typed.agent.capacity_acquired_at == actually_acquired


async def test_provider_metadata_reports_the_machine_type_each_phase_ran_on(
    tmp_path: Path,
) -> None:
    """Provider metadata reports the machine type each phase ran on."""
    h = _reserving(tmp_path, {("us-east1-c", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    phases = await h.runner.provider_metadata(spec.job_id)
    assert phases is not None
    assert phases["phases"]["agent"]["machine_type"] == "c2d-standard-4"
    assert phases["machine_type"] == h.settings.machine_type  # what was asked for
    assert _typed(handle).machine_type == h.settings.machine_type


async def test_the_grader_retries_the_preferred_machine_type_after_an_agent_fallback(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "c2d-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests[0].machine_type == "c2d-standard-4"

    # Capacity for the preferred type appears before the grader phase.
    h.reservations.available = {("us-east1-b", "e2-standard-4")}  # type: ignore[attr-defined]
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert h.batch.requests[1].machine_type == "e2-standard-4"
    typed = _typed(handle)
    assert typed.agent.machine_type == "c2d-standard-4"
    assert typed.grader is not None and typed.grader.machine_type == "e2-standard-4"


async def test_a_grader_can_advance_even_after_the_agent_did(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    agent0 = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent0, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)  # agent advance requested
    h.batch.set_state(agent0, CANCELLED)
    handle = await h.runner.status(handle)  # agent recreated as -r1
    assert _typed(handle).agent.attempt == 1

    agent1 = _typed(handle).agent.job_name
    assert agent1 is not None
    h.batch.set_state(agent1, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)  # grader created with its own attempt count
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert typed.grader.attempt == 0 and typed.advance_pending is None
    # The grader retries the preferred machine type at the agent's candidate.
    assert h.batch.requests[2].machine_type == h.settings.machine_type
    assert typed.placement_started_at == h.now

    grader0 = typed.grader.job_name
    assert grader0 is not None
    h.batch.set_state(grader0, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert grader0 in h.batch.cancelled  # the grader's own advance fires
    h.batch.set_state(grader0, CANCELLED)
    handle = await h.runner.status(handle)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name is not None
    assert grader.job_name.endswith("-grader-r1")
    assert grader.machine_type == "n2-standard-4" and grader.attempt == 1
    assert handle.failure_reason is None


class _RecordingBatchApi:
    """Stands in for `batch_v1.BatchServiceClient`; records the parents asked for."""

    def __init__(self) -> None:
        self.created: list[tuple[str, str]] = []
        self.listed: list[str] = []
        self.jobs_by_parent: dict[str, list[str]] = {}

    def create_job(self, request: object) -> object:
        from google.cloud import batch_v1

        parent, job_id = request.parent, request.job_id  # type: ignore[attr-defined]
        self.created.append((parent, job_id))
        return batch_v1.Job(name=f"{parent}/jobs/{job_id}", uid="u-1")

    def list_jobs(self, *, request: object) -> list[object]:
        from google.cloud import batch_v1

        parent = request.parent  # type: ignore[attr-defined]
        self.listed.append(parent)
        return [
            batch_v1.Job(name=f"{parent}/jobs/{job}", uid=job)
            for job in self.jobs_by_parent.get(parent, [])
        ]


def _google_batch(api: _RecordingBatchApi) -> object:
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._project = PROJECT
    client._default_region = REGION
    client._client = api  # type: ignore[assignment]
    return client


async def test_google_batch_client_creates_under_the_requests_region() -> None:
    api = _RecordingBatchApi()
    client = _google_batch(api)
    view = await client.create_job(  # type: ignore[attr-defined]
        _bound_request(region="us-central1", zone="us-central1-a")
    )
    assert api.created == [("projects/proj/locations/us-central1", "ge-x-agent")]
    assert view.name == "projects/proj/locations/us-central1/jobs/ge-x-agent"
    assert view.region == "us-central1"


async def test_google_batch_client_lists_the_union_over_regions_tagged() -> None:
    api = _RecordingBatchApi()
    api.jobs_by_parent = {
        "projects/proj/locations/us-east1": ["a"],
        "projects/proj/locations/us-central1": ["b", "c"],
        "projects/proj/locations/us-west1": ["never-asked"],
    }
    client = _google_batch(api)
    views = await client.list_jobs(  # type: ignore[attr-defined]
        'labels.ge-managed="true"', regions=["us-east1", "us-central1"]
    )
    assert [(v.uid, v.region) for v in views] == [
        ("a", "us-east1"),
        ("b", "us-central1"),
        ("c", "us-central1"),
    ]
    assert api.listed == [
        "projects/proj/locations/us-east1",
        "projects/proj/locations/us-central1",
    ]


async def test_a_phase_request_derives_its_subnetwork_from_its_region(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    request = h.runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
        region="us-central1",
    )
    assert request.region == "us-central1"
    # Devin r10: the home subnet exists in the home region only; never fabricate it.
    assert request.subnetwork is None
    named = h.runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
        region="us-central1",
        subnetwork="ge-batch-subnet-us-central1",
    )
    assert (
        named.subnetwork
        == "regions/us-central1/subnetworks/ge-batch-subnet-us-central1"
    )
    default = h.runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
    )
    assert default.region == REGION
    assert default.subnetwork == f"regions/{REGION}/subnetworks/ge-batch-subnet"


async def test_a_phase_request_takes_a_public_address_only_when_the_estate_says_so(
    tmp_path: Path,
) -> None:
    """`GE_GCPBATCH__EXTERNAL_IP` is the one switch; unset, VMs stay private."""
    asks = dict(
        secret_version="v",
        machine_type="e2-standard-4",
        boot_image="img",
        provisioning_model="STANDARD",
    )
    private = Harness(tmp_path / "private")
    assert (
        private.runner._job_request(uuid4(), BatchPhase.AGENT, **asks).external_ip
        is False
    )
    public = Harness(tmp_path / "public", settings=batch_settings(external_ip=True))
    for phase in BatchPhase:
        assert public.runner._job_request(uuid4(), phase, **asks).external_ip is True
    # The meter prices the address from the launch record, which copies the request.
    from ge_core.adapters.gcp_batch_runner import _launch_record

    typed = SimpleNamespace(job_id=uuid4(), phase=BatchPhase.AGENT)
    for harness, expected in ((private, False), (public, True)):
        request = harness.runner._job_request(uuid4(), BatchPhase.AGENT, **asks)  # type: ignore[arg-type]
        assert _launch_record(typed, request, 0).external_ip is expected  # type: ignore[arg-type]


def _version_1(external_ref: str | None) -> dict[str, object]:
    old = json.loads(external_ref or "{}")
    old["schema_version"] = 1
    for key in ("advance_pending", "placement_started_at"):
        old.pop(key, None)
    for key in (
        "region",
        "candidate_index",
        "attempt",
        "reservation_state",
        "capacity_wait_started_at",
    ):
        old["agent"].pop(key, None)
    return old


async def test_a_version_1_handle_upgrades_with_the_estate_region(
    tmp_path: Path,
) -> None:
    """A version 1 handle upgrades with the estate region."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    old = _version_1(live.external_ref)
    assert "region" not in old["agent"]  # type: ignore[operator]
    h.handles.rows[spec.job_id] = json.dumps(old)

    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.schema_version == HANDLE_SCHEMA_VERSION
    assert typed.agent.region == REGION and typed.agent.attempt == 0
    assert typed.advance_pending is None

    # The same upgrade when only the database column survives.
    del h.handles.rows[spec.job_id]
    current = await h.runner.status(
        RunHandle(job_id=spec.job_id, external_ref=json.dumps(old))
    )
    assert current.status is RunStatus.RUNNING
    assert _typed(current).schema_version == HANDLE_SCHEMA_VERSION
    assert _typed(current).agent.region == REGION
    assert len(h.batch.requests) == 1


async def test_a_version_1_fallback_pending_recreates_on_the_fallback_type(
    tmp_path: Path,
) -> None:
    """v1 carried the recreate intent as a bool; the upgrade must not drop it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    old = _version_1(handle.external_ref)
    old["fallback_pending"] = True
    h.handles.rows[spec.job_id] = json.dumps(old)
    h.batch.set_state(first, CANCELLED)

    adopted = await h.runner.read_typed_handle(spec.job_id)
    assert adopted is not None and adopted.fallback_pending is False
    assert adopted.advance_pending is not None
    assert adopted.advance_pending.candidate_index == 0
    assert adopted.advance_pending.machine_type == "n2-standard-4"

    resumed = await h.runner.status(RunHandle(job_id=spec.job_id))
    assert resumed.status is RunStatus.RUNNING  # not terminalized CANCELLED
    assert len(h.batch.requests) == 2
    assert h.batch.requests[1].machine_type == "n2-standard-4"
    typed = _typed(resumed)
    assert typed.agent.attempt == 1 and typed.advance_pending is None


async def test_a_version_1_live_handle_starts_the_budget_clock_at_creation(
    tmp_path: Path,
) -> None:
    """With no clock an upgraded live placement would never spend its budget."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.handles.rows[spec.job_id] = json.dumps(_version_1(handle.external_ref))

    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.placement_started_at == typed.agent.created_at

    h.now += timedelta(seconds=1900)  # past placement_total_seconds
    expiring = await h.runner.status(RunHandle(job_id=spec.job_id))
    assert expiring.status is RunStatus.RUNNING  # cancel requested, not yet stopped
    assert h.batch.cancelled == [h.job_name(spec.job_id, BatchPhase.AGENT)]
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), CANCELLED)
    expired = await h.runner.status(RunHandle(job_id=spec.job_id))
    assert expired.status is RunStatus.FAILED
    assert expired.failure_reason == "capacity_unavailable"
    assert expired.failure_stage == "agent" and expired.failure_retryable is True
    assert h.batch.cancelled == [h.job_name(spec.job_id, BatchPhase.AGENT)]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


FOUR_REGIONS = [
    {
        "region": r,
        "zones": [f"{r}-a"],
        "subnetwork": "ge-batch-subnet" if r == REGION else f"ge-batch-subnet-{r}",
        "machine_types": ["e2-standard-4"],
    }
    for r in ("us-east1", "us-west1", "us-west2", "us-central1")
]


async def test_a_stall_reports_the_candidate_actually_chosen_next(
    tmp_path: Path,
) -> None:
    """Deriving `candidate_index + 1` would start siblings in a dead region."""
    h = Harness(tmp_path, settings=batch_settings(placements=FOUR_REGIONS))
    assert h.capacity is not None
    for region in ("us-west1", "us-west2"):
        h.capacity.quota[(region, "CPUS")] = (8.0, 8.0)  # no headroom
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    live = _typed(handle).agent
    assert live.candidate_index == 0 and live.job_name is not None

    h.batch.set_state(live.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)

    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region) == (3, "us-central1")
    assert obs.ended()[-1] == ("ended", 0, 0, "stalled", "placement_timeout")
    assert obs.next_candidates[-1] == 3


async def test_a_newer_handle_schema_is_refused_and_never_replaced(
    tmp_path: Path,
) -> None:
    """A newer handle schema is refused and never replaced."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    newer = json.loads(live.external_ref or "{}")
    newer["schema_version"] = HANDLE_SCHEMA_VERSION + 1
    h.handles.rows[spec.job_id] = json.dumps(newer)

    with pytest.raises(
        GcpBatchRefused, match=f"schema_version {HANDLE_SCHEMA_VERSION + 1}"
    ):
        await h.runner.read_typed_handle(spec.job_id)
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.UNKNOWN
    with pytest.raises(
        GcpBatchRefused, match=f"schema_version {HANDLE_SCHEMA_VERSION + 1}"
    ):
        await h.runner.submit(spec)
    assert len(h.batch.requests) == 1  # placement was not re-entered
    with pytest.raises(
        GcpBatchRefused, match=f"schema_version {HANDLE_SCHEMA_VERSION + 1}"
    ):
        await h.runner.status(
            RunHandle(job_id=spec.job_id, external_ref=json.dumps(newer))
        )
    # Devin r5: a v3 handle whose required fields changed is refused by its
    # version before validation can fail, so submit never overwrites it.
    stripped = {k: v for k, v in newer.items() if k != "agent"}
    h.handles.rows[spec.job_id] = json.dumps(stripped)
    with pytest.raises(
        GcpBatchRefused, match=f"schema_version {HANDLE_SCHEMA_VERSION + 1}"
    ):
        await h.runner.submit(spec)
    assert len(h.batch.requests) == 1
    assert json.loads(h.handles.rows[spec.job_id]) == stripped
    # A malformed handle is a refusal too, never "absent" (that path relaunches).
    h.handles.rows[spec.job_id] = "not json"
    with pytest.raises(GcpBatchRefused, match="not a gcpbatch handle"):
        await h.runner.read_typed_handle(spec.job_id)


def test_preflight_accepts_any_declared_candidate_region() -> None:
    settings = batch_settings(
        placements=[
            {"region": REGION, "zones": [], "machine_types": ["e2-standard-4"]},
            {
                "region": "us-central1",
                "subnetwork": "ge-batch-subnet-us-central1",
                "zones": [],
                "machine_types": ["e2-standard-4"],
            },
        ]
    )
    cas = CasLocation(bucket="b", project=PROJECT)
    for region in (REGION, "us-central1"):
        assert (
            preflight_reasons(
                settings,
                task_cas=cas,
                environment_kwargs={"project_id": PROJECT, "region": region},
            )
            == []
        )
    refused = preflight_reasons(
        settings,
        task_cas=cas,
        environment_kwargs={"project_id": PROJECT, "region": "europe-west1"},
    )
    assert refused == [
        "region 'europe-west1' is not a declared placement candidate "
        "['us-east1', 'us-central1']"
    ]


# -- 164 U4: placement state machine with budgets ---------------------------


async def test_submit_writes_a_deciding_handle_and_status_places_it(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    assert handle.status is RunStatus.RUNNING
    typed = _typed(handle)
    assert typed.agent.job_name is None and typed.agent.candidate_index == 0
    assert typed.agent.attempt == 0 and typed.advance_pending is None
    assert typed.placement_started_at == h.now
    # Nothing on Compute or Batch yet; manifests and the secret are staged.
    assert h.batch.requests == [] and h.reservations.attempts == []  # type: ignore[attr-defined]
    assert f"ge-job-{spec.job_id}" in h.secrets.payloads
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE
    # A retried submit is a pure re-read; the clock is not restarted.
    h.now += timedelta(seconds=30)
    assert (
        _typed(await h.runner.submit(spec)).placement_started_at
        == typed.placement_started_at
    )

    handle = await h.runner.status(handle)
    [request] = h.batch.requests
    typed = _typed(handle)
    assert (
        request.zone == "us-east1-b" and request.reservation == typed.agent.reservation
    )
    assert typed.agent.job_name == h.job_name(spec.job_id, BatchPhase.AGENT)
    assert typed.agent.reservation_state == "held" and typed.agent.candidate_index == 0
    assert typed.placement_started_at == h.now - timedelta(seconds=30)


async def test_the_group_decision_index_seeds_the_first_candidate(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec(placement_candidate_index=1)
    handle = await h.launch(spec)
    assert _typed(handle).agent.candidate_index == 1
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.zone == "us-central1-a"
    assert [a[1] for a in h.reservations.attempts] == ["us-central1-a"]  # type: ignore[attr-defined]


async def test_a_stall_in_zone_b_persists_the_target_then_releases_then_tries_zone_c(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.zone == "us-east1-b" and first.reservation_state == "held"
    assert first.job_name is not None and first.reservation is not None

    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert h.batch.cancelled == [first.job_name]
    target = typed.advance_pending
    assert target is not None
    assert (target.candidate_index, target.zone) == (0, "us-east1-c")
    assert target.machine_type == "e2-standard-4" and target.region == REGION
    # Intent is durable before the hold is released.
    assert h.reservations.released == []  # type: ignore[attr-defined]
    assert typed.agent.reservation_state == "held"
    assert len(h.batch.requests) == 1
    # Staying on candidate 0 is a zone outcome; the group is not advanced (review #8).
    assert obs.ended()[-1] == ("ended", 0, 0, "stalled_zone", "placement_timeout")

    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 2
    second = h.batch.requests[1]
    assert second.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert second.zone == "us-east1-c" and second.reservation == typed.agent.reservation
    assert typed.agent.reservation != first.reservation
    assert typed.agent.attempt == 1 and typed.advance_pending is None
    assert typed.agent.zone == "us-east1-c" and typed.agent.reservation_state == "held"
    # The hold is reported with its zone and shape just before the create.
    assert obs.events[-2:] == [
        ("started", 0, REGION, "us-east1-c", "e2-standard-4", 1),
        ("ended", 0, 1, "held", None),
    ]


async def test_all_zones_of_region_1_exhausted_places_in_region_2(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, {("us-central1-a", "e2-standard-4")})
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.zone == "us-central1-a"
    assert (
        request.subnetwork
        == "regions/us-central1/subnetworks/ge-batch-subnet-us-central1"
    )
    typed = _typed(handle)
    assert typed.agent.region == "us-central1" and typed.agent.candidate_index == 1
    assert typed.agent.job_name is not None
    assert typed.agent.job_name.startswith(f"projects/{PROJECT}/locations/us-central1/")
    assert obs.events[0] == ("started", 0, "us-east1", "us-east1-b", "e2-standard-4", 0)
    assert obs.ended() == [
        ("ended", 0, 0, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED"),
        ("ended", 0, 0, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED"),
        ("ended", 1, 0, "held", None),
    ]
    assert obs.cancel_checks >= 3


async def test_a_not_offered_error_advances_to_the_next_zone(tmp_path: Path) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.reservations.not_offered = {("us-east1-b", "e2-standard-4")}  # type: ignore[attr-defined]
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), obs)
    assert _typed(handle).agent.zone == "us-east1-c"
    assert obs.ended() == [
        ("ended", 0, 0, "not_offered", "MACHINE_TYPE_NOT_OFFERED"),
        ("ended", 0, 0, "held", None),
    ]


async def test_eligibility_filters_candidates_before_any_probe(tmp_path: Path) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    assert h.capacity is not None
    h.capacity.quota[("us-east1", "CPUS")] = (8.0, 8.0)  # no headroom (KD4)
    handle = await h.launch(h.spec())
    assert _typed(handle).agent.region == "us-central1"
    assert [a[1] for a in h.reservations.attempts] == ["us-central1-a"]  # type: ignore[attr-defined]

    unoffered = _two_regions(tmp_path / "unoffered", ALL_TWO_REGION_ZONES)
    assert unoffered.capacity is not None
    unoffered.capacity.not_offered = {("us-east1-b", "e2-standard-4")}
    handle = await unoffered.launch(unoffered.spec())
    assert _typed(handle).agent.zone == "us-east1-c"
    assert [a[1] for a in unoffered.reservations.attempts] == ["us-east1-c"]  # type: ignore[attr-defined]

    # No capacity client: the declared candidates are used unfiltered.
    bare = _two_regions(tmp_path / "bare", ALL_TWO_REGION_ZONES)
    bare.capacity = None
    handle = await bare.launch(bare.spec())
    assert _typed(handle).agent.zone == "us-east1-b"


async def test_a_crash_after_advance_pending_creates_exactly_the_target(
    tmp_path: Path,
) -> None:
    """A crash after advance pending creates exactly the target."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)

    # Crash one: after release, before the replacement exists.
    h.batch.create_failures = 1
    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    resumed = await h.runner.read_handle(spec.job_id)
    assert resumed is not None and _typed(resumed).advance_pending is not None

    # Crash two: the local handle is gone; only the database column remains.
    del h.handles.rows[spec.job_id]
    rebuilt = RunHandle(job_id=spec.job_id, external_ref=resumed.external_ref)
    handle = await h.runner.status(rebuilt)
    typed = _typed(handle)
    # Zone b has capacity again, but the persisted target is zone c: no re-decision.
    assert len(h.batch.requests) == 2 and h.batch.requests[1].zone == "us-east1-c"
    assert typed.agent.zone == "us-east1-c" and typed.agent.attempt == 1
    assert typed.advance_pending is None
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]


@pytest.mark.parametrize("intended_exists", [True, False])
async def test_crash_recovery_prepares_only_if_the_intended_job_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intended_exists: bool
) -> None:
    """An accepted Batch job is tracked even when new launch preparation fails."""
    from ge_core.gcp_batch.handle import AdvanceTarget, PhaseRecord

    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    created = _typed(await h.launch(spec))
    record = created.agent
    assert record.job_name is not None and record.reservation is not None
    h.batch.set_state(record.job_name, RUNNING)
    before_create = created.model_copy(
        update={
            "agent": PhaseRecord(attempt=record.attempt),
            "advance_pending": AdvanceTarget(
                candidate_index=record.candidate_index,
                region=record.region,
                zone=record.zone,
                machine_type=record.machine_type,
                capacity_acquired_at=record.capacity_acquired_at,
            ),
        }
    )
    await h.runner._write_handle(before_create)
    if not intended_exists:
        del h.batch.jobs[record.job_name]
    prepare = AsyncMock(side_effect=RuntimeError("preparation unavailable"))
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.prepare_before_launch", prepare
    )
    resumed = await h.runner.read_handle(spec.job_id)
    assert resumed is not None
    probes = len(h.reservations.attempts)  # type: ignore[attr-defined]

    if intended_exists:
        handle = await h.runner.status(resumed)
        adopted = _typed(handle)
        assert handle.status is RunStatus.RUNNING
        assert adopted.agent.job_name == record.job_name
        assert adopted.agent.reservation == record.reservation
        assert adopted.advance_pending is None
        prepare.assert_not_awaited()
        cancelled = await h.runner.cancel(handle)
        assert cancelled.status is RunStatus.CANCELLED
        assert h.batch.cancelled == [record.job_name]
    else:
        with pytest.raises(RuntimeError, match="preparation unavailable"):
            await h.runner.status(resumed)
        prepare.assert_awaited_once()

    assert len(h.batch.requests) == 1
    assert len(h.reservations.attempts) == probes  # type: ignore[attr-defined]


async def test_a_crash_inside_the_reserve_loop_keeps_the_original_clock(
    tmp_path: Path,
) -> None:
    """A crash inside the reserve loop keeps the original clock."""
    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})
    h.reservations.failures = 1  # type: ignore[attr-defined]
    spec = h.spec()
    started = h.now
    handle = await h.runner.submit(spec)
    h.now += timedelta(seconds=100)
    with pytest.raises(RuntimeError):
        await h.runner.status(handle)
    assert h.batch.requests == []

    h.now += timedelta(seconds=100)
    resumed = await h.runner.read_handle(spec.job_id)
    assert resumed is not None
    handle = await h.runner.status(resumed)
    typed = _typed(handle)
    assert typed.placement_started_at == started
    [request] = h.batch.requests
    assert request.zone == "us-east1-c"


async def test_budget_expiry_between_candidates_with_no_job_is_capacity_unavailable(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, set(), placement_total_seconds=30)

    def probe_costs_twenty_seconds() -> None:
        h.now += timedelta(seconds=20)

    h.reservations.tick = probe_costs_twenty_seconds  # type: ignore[attr-defined]
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.runner.submit(spec)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_stage == "agent"
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_retryable is True
    assert handle.error is not None and "capacity" in handle.error
    # Two probes fit the budget; the third check refused to insert.
    assert len(h.reservations.attempts) == 2  # type: ignore[attr-defined]
    assert h.batch.requests == [] and h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    assert obs.ended()[-1] == ("ended", 0, 0, "budget_expired", "capacity_unavailable")
    typed = _typed(handle)
    assert typed.secret_deleted and typed.agent.job_name is None
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE


async def test_a_confirmed_zero_wave_vetoes_creation_at_the_stale_position(
    tmp_path: Path,
) -> None:
    """fpFEQ: the observer's own group-wide sweep just confirmed nothing fits
    anywhere; the runner must not create from this position even though the
    zone here is physically free, and waits for the next poll's sweep."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    obs = RecordingObserver()
    obs.zero_wave_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 0.0,
            "limit": 0.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    assert h.batch.requests == []
    assert h.reservations.attempts == []  # type: ignore[attr-defined]
    assert handle.status is RunStatus.RUNNING and handle.failure_reason is None


async def test_the_total_budget_survives_a_candidate_change(tmp_path: Path) -> None:
    """AE5: expiry at 1800 s cancels, releases, deletes the secret, fails retryably."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    second = _typed(handle).agent
    assert second.zone == "us-east1-c" and second.job_name is not None
    assert _typed(handle).placement_started_at == h.now - timedelta(seconds=700)

    h.batch.set_state(second.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=500)  # 1200 s total; 500 s on this attempt
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2 and h.batch.cancelled == [first.job_name]

    h.now += timedelta(seconds=600)  # 1800 s total: the ceiling wins over advancing
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING  # cancel requested first
    assert h.batch.cancelled == [first.job_name, second.job_name]
    h.batch.set_state(second.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_stage == "agent"
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_retryable is True
    assert h.batch.cancelled == [first.job_name, second.job_name]
    assert len(h.batch.requests) == 2
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.reservations.released == [first.reservation, second.reservation]  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    typed = _typed(handle)
    assert typed.agent.reservation_state == "released" and typed.advance_pending is None


async def test_a_quota_check_stall_revalidates_before_trusting_the_global_pace(
    tmp_path: Path,
) -> None:
    """fpFEK: the persisted decision is a pre-creation snapshot; a QUOTA_CHECK
    stall must trigger a fresh routine re-check before the runner trusts it
    to suppress every move for another four hours."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    # A paced-but-running wave (a zero wave would veto the create itself: fpFEQ).
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 64.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    obs.events.clear()
    await h.runner.status(handle, observer=obs)
    # A routine re-check ran at the current candidate before the stale
    # globally-paced flag was ever trusted.
    started = [e for e in obs.events if e[0] == "started"]
    assert started and started[0][1] == 0


async def test_a_quota_check_stall_recreates_the_same_candidate_with_the_skip_label(
    tmp_path: Path,
) -> None:
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    target = typed.advance_pending
    assert target is not None and target.skip_quota_check is True
    assert (target.candidate_index, target.zone) == (0, "us-east1-b")
    assert h.batch.cancelled == [first.job_name]
    assert obs.ended()[-1] == ("ended", 0, 0, "quota_recreate", "QUOTA_CHECK")

    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    second = h.batch.requests[1]
    assert second.labels["goog-batch-skip-quota-check"] == "true"
    assert second.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert second.reservation is not None and second.reservation != first.reservation
    assert second.zone == "us-east1-b"
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert typed.agent.skip_quota_check and typed.agent.attempt == 1
    assert typed.agent.reservation == second.reservation
    assert typed.agent.reservation_state == "held" and typed.advance_pending is None
    second_name = h.batch._name(second.job_id)

    # The labelled attempt stalls again: that is a real advance to zone c.
    h.batch.set_state(second_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None and target.zone == "us-east1-c"
    assert target.skip_quota_check is False
    h.batch.set_state(second_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert h.reservations.released == [first.reservation, second.reservation]  # type: ignore[attr-defined]
    third = h.batch.requests[2]
    assert (
        third.zone == "us-east1-c" and "goog-batch-skip-quota-check" not in third.labels
    )
    assert typed.agent.attempt == 2 and not typed.agent.skip_quota_check


async def test_a_same_index_zero_wave_vetoes_a_skip_quota_check_recreate(
    tmp_path: Path,
) -> None:
    """Devin (PR 245): the zero-wave veto must also cover the skip-quota-check
    advance branch, or an exhausted region keeps cancel-and-recreate cycling."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None and target.skip_quota_check is True

    obs.zero_wave_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 2.0,
            "limit": 64.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)

    assert len(h.batch.requests) == 1  # no replacement created on a zero wave
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert handle.status in (RunStatus.RUNNING, RunStatus.FAILED)
    if handle.status is RunStatus.FAILED:
        assert handle.failure_reason == "placement_no_capacity"


async def test_a_same_index_shape_refresh_is_followed_before_creating(
    tmp_path: Path,
) -> None:
    """frJNI/frL_P: the group's decision kept the candidate but moved to the
    fallback shape; this sibling must launch on that shape, not split the group."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-b", "c2d-standard-4")}
    )
    obs = RecordingObserver()
    obs.started_answer = SettledPlacement(0, "c2d-standard-4", None)
    handle = await h.launch(h.spec(), obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.machine_type == "c2d-standard-4"
    assert [r.machine_type for r in h.batch.requests] == ["c2d-standard-4"]


async def test_a_refresh_to_the_primary_is_followed_after_a_fallback_request(
    tmp_path: Path,
) -> None:
    """frvNr: the worker seeded this job on the fallback, so it arrives requesting
    it; a refresh to the candidate's primary must still be placeable."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-b", "c2d-standard-4")}
    )
    obs = RecordingObserver()
    obs.started_answer = SettledPlacement(0, "e2-standard-4", None)
    handle = await h.launch(h.spec(machine_type="c2d-standard-4"), obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.machine_type == "e2-standard-4"


async def test_an_explicit_request_never_falls_through_to_the_excluded_primary(
    tmp_path: Path,
) -> None:
    """frzvn: without a group refresh, an explicit request and its fallbacks
    exhausted must not launch the candidate's excluded primary."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})  # only the primary
    handle = await h.launch(h.spec(machine_type="c2d-standard-4"), RecordingObserver())
    assert h.batch.requests == []
    assert _typed(handle).agent.job_name is None


async def test_a_reshape_to_the_primary_during_the_probe_is_followed(
    tmp_path: Path,
) -> None:
    """fsSK0: the group refreshed to the excluded primary while the reservation
    probe was in flight; the post-probe re-read must rebuild positions for it."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-b", "c2d-standard-4")}
    )
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(0, "e2-standard-4", None)  # seen post-probe
    handle = await h.launch(h.spec(machine_type="c2d-standard-4"), obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.machine_type == "e2-standard-4"
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


async def test_a_zero_wave_arriving_during_the_probe_vetoes_the_create(
    tmp_path: Path,
) -> None:
    """frJNU: the post-probe re-read must honour a same-index zero wave too:
    release the fresh hold and never create."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 0.0,
            "limit": 64.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    handle = await h.launch(h.spec(), obs)
    assert h.batch.requests == []
    assert len(h.reservations.released) == len(h.reservations.attempts)  # type: ignore[attr-defined]
    assert handle.status in (RunStatus.RUNNING, RunStatus.FAILED)


async def test_an_unoffered_requested_shape_is_refused_not_held(tmp_path: Path) -> None:
    """frGTt: `e2-standard-999999` exhausts the global metric on paper but no zone
    offers it; refuse as a config fault instead of a four-hour quota hold."""
    h = _quota_bound(tmp_path)
    h.capacity.not_offered.add(("us-east1-b", "e2-standard-999999"))
    h.capacity.not_offered.add(("us-east1-b", "e2-standard-4"))  # the fallback too
    h.capacity.project = {GLOBAL_CPUS_METRIC: (32.0, 32.0)}
    handle = await h.launch(
        h.spec(machine_type="e2-standard-999999"), RecordingObserver()
    )
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.error is not None and "not offered" in handle.error


async def test_a_grader_quota_check_stall_revalidates_the_global_pace_live(
    tmp_path: Path,
) -> None:
    """frL_O: the observer ignores grader starts, so a grader stall must re-read
    the live metric; a stale global marker must not suppress its move."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle, observer=obs)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name is not None

    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 0.0,
            "limit": 32.0,
            "wave_size": 0,
            "group_size": 3,
        },
    )
    h.capacity.quota[("us-east1", "CPUS")] = (4.0, 4.0)  # regional, not global
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(grader.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is not None  # moved, not held


async def test_a_recovered_global_wait_credits_the_hold_to_the_placement_clock(
    tmp_path: Path,
) -> None:
    """fo2lr: `_adopt()` must clear a carried hold through `_apply_quota_hold`,
    or the pause it covered stays charged against the budget and the job
    created once capacity returns is cancelled on its very first status()."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # no headroom project-wide
    spec = h.spec()
    handle = await h.launch(spec)
    assert h.batch.requests == []
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.quota_held_at == h.now

    # The wave stays paced for far longer than the base placement ceiling.
    h.now += timedelta(seconds=5000)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 0.0)  # headroom returns
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.job_name is not None  # a job was finally created
    assert typed.agent.quota_held_at is None
    assert typed.placement_started_at == h.now  # the 5000s pause credited back

    # The brand-new job's very first status() must not see a spent budget.
    h.batch.set_state(typed.agent.job_name, SCHEDULED, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING


async def test_a_globally_paced_quota_stall_waits_instead_of_moving(
    tmp_path: Path,
) -> None:
    """Without a reservation, the global cap still leaves the Batch job queued."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec(provisioning_model="SPOT")
    handle = await h.launch(spec, obs)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    first = _typed(handle).agent
    assert first.job_name is not None
    assert first.reservation is None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert typed.advance_pending is None
    assert h.batch.cancelled == []
    assert handle.status is RunStatus.RUNNING


async def test_a_regionally_paced_quota_stall_still_recreates_the_same_candidate(
    tmp_path: Path,
) -> None:
    """180: a regional pacer (not global) leaves the existing quota-recreate
    behaviour untouched — only the global cap makes a move pointless."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 8.0,
            "limit": 24.0,
            "wave_size": 2,
            "group_size": 6,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    target = typed.advance_pending
    assert target is not None and target.skip_quota_check is True
    assert h.batch.cancelled == [first.job_name]


def _quota_bound(tmp_path: Path) -> Harness:
    """One zone, one machine type: a quota stall has nowhere to advance to."""
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True,
            zones=["us-east1-b"],
            fallback_machine_type="e2-standard-4",
        ),
    )
    h.reservations = FakeReservations({("us-east1-b", "e2-standard-4")})  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    return h


async def test_a_hold_on_our_own_quota_does_not_spend_the_placement_budget(
    tmp_path: Path,
) -> None:
    """Behind the project's CPU cap the job is queued behind its siblings, not
    without capacity: 4 of 23 jobs failed at the 32 vCPU cap (2026-09-04)."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    second_name = h.batch._name(h.batch.requests[1].job_id)

    # The labelled attempt is still quota-held with no zone left to try.
    h.batch.set_state(second_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False
    assert _typed(handle).terminal_status is None

    # Quota frees and the VM runs: the hold is over.
    h.batch.set_state(second_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).agent.quota_held_at is None


async def test_releasing_a_quota_hold_advances_the_placement_clock(
    tmp_path: Path,
) -> None:
    """The paused span must be credited back on release, or the whole quota
    wait counts against the budget and the job is cancelled on the spot."""
    h = _quota_bound(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    typed = _typed(handle)
    held = await h.runner._track_quota_hold(typed, ("stalled", "QUOTA_CHECK"), None)
    assert held.agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    assert h.runner._budget_expired(held) is False  # its own longer ceiling

    released = await h.runner._track_quota_hold(held, None, None)
    assert released.agent.quota_held_at is None
    assert h.runner._budget_expired(released) is False


async def test_a_quota_hold_has_its_own_longer_ceiling(tmp_path: Path) -> None:
    """A hold on our quota pauses the placement budget but not forever: past
    `quota_hold_total_seconds` the attempt fails as capacity_unavailable."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    second_name = h.batch._name(h.batch.requests[1].job_id)
    h.batch.set_state(second_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.quota_hold_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).budget_expired is True
    h.batch.set_state(second_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"


async def test_a_globally_paced_trial_survives_the_base_placement_timeout(
    tmp_path: Path,
) -> None:
    """180 addendum 2: waiting behind a global pacer is a normal queue, not a
    capacity outage — it must not fail at the base placement timeout."""
    h = _quota_bound(tmp_path)
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now
    )  # queued, no Batch quota text
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False
    assert _typed(handle).terminal_status is None


async def test_a_stale_global_marker_does_not_extend_the_placement_budget(
    tmp_path: Path,
) -> None:
    """frRZd: the stored decision still says globally paced, but the live read
    shows quota recovered; the ordinary placement budget applies."""
    h = _quota_bound(tmp_path)
    h.capacity.project[GLOBAL_CPUS_METRIC] = (400.0, 0.0)  # live: room for the group
    obs = RecordingObserver()
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 0.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)  # queued, no quota text
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at is None

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).budget_expired is True


async def test_partial_global_recovery_keeps_the_quota_hold(tmp_path: Path) -> None:
    """frXXq: room for one VM is not recovery for a group of fifty; every queued
    sibling keeps its hold instead of restarting the placement clock."""
    h = _quota_bound(tmp_path)
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (36.0, 32.0)  # live: one VM of headroom
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 4.0,
            "limit": 36.0,
            "wave_size": 1,
            "group_size": 50,
        },
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).agent.quota_held_at == h.now

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False


async def test_a_globally_paced_grader_phase_also_survives_the_base_timeout(
    tmp_path: Path,
) -> None:
    """180 addendum 2: the grader phase inherits the same quota-paced rule."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle, observer=obs)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    grader = typed.grader
    assert grader.job_name is not None and grader.reservation is not None
    retained = handle.retained_output_ref
    assert retained is not None

    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    obs.current_answer = SettledPlacement(
        grader.candidate_index or 0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    h.batch.set_state(grader.job_name, SCHEDULED, at=h.now)
    handle = await h.runner.status(handle, observer=obs)
    quota_started = h.now
    assert _typed(handle).grader.quota_held_at == quota_started
    h.now += timedelta(seconds=h.settings.placement_timeout_seconds)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).grader.quota_held_at == quota_started
    assert h.batch.cancelled == [grader.job_name]
    h.batch.set_state(grader.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.placement_held
    assert _typed(handle).live().job_name is None
    assert _typed(handle).live().reservation is None
    assert handle.retained_output_ref == retained

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False
    assert len(h.batch.requests) == 2

    h.capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 0.0)
    obs.current_answer = None
    handle = await h.runner.status(handle, observer=obs)
    resumed = _typed(handle)
    assert resumed.phase is BatchPhase.GRADER and resumed.agent == typed.agent
    assert resumed.live().job_name != grader.job_name
    assert resumed.live().reservation is not None
    assert resumed.live().reservation != grader.reservation
    assert handle.retained_output_ref == retained


async def test_runtime_state_is_active_while_an_advance_is_pending(
    tmp_path: Path,
) -> None:
    """Runtime state is active while an advance is pending."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent.job_name
    assert first is not None
    h.batch.set_state(first, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first, CANCELLED)
    assert h.batch.jobs[first].state == CANCELLED
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.ACTIVE
    # And from the database column alone, on a host that never saw the job.
    del h.handles.rows[spec.job_id]
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE
    assert (
        await h.runner.runtime_state(spec.job_id, external_ref=handle.external_ref)
        is RuntimeState.ACTIVE
    )


async def test_cancel_intent_during_an_advance_creates_nothing_and_releases(
    tmp_path: Path,
) -> None:
    """AE2 through the observer: the worker's DB row carries the intent."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)

    done = await h.runner.status(handle, observer=RecordingObserver(cancel=True))
    assert done.status is RunStatus.CANCELLED
    assert len(h.batch.requests) == 1
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]
    typed = _typed(done)
    assert typed.advance_pending is None and typed.agent.reservation_state == "released"
    assert await h.runner.runtime_state(spec.job_id) is RuntimeState.INACTIVE


async def test_a_pending_advance_still_gets_the_quota_hold_before_it_completes(
    tmp_path: Path,
) -> None:
    """fo2lp: the group becomes globally paced while a stalled job's cancel
    is completing; the resumed advance must see the hold before the CANCELLED
    branch's own budget check, or it expires on the short ceiling instead."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)  # past placement_timeout_seconds (600)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is not None

    # The group's shared decision is now globally paced, and the live read agrees.
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)  # live: exhausted
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": GLOBAL_CPUS_METRIC,
            "headroom": 32.0,
            "limit": 32.0,
            "wave_size": 8,
            "group_size": 50,
        },
    )
    h.now += timedelta(seconds=1200)  # total 1900s: past the short ceiling (1800)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)

    # Held, not expired on the short ceiling (the wave decides when it recreates).
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired is False


async def test_cancel_on_a_pending_advance_or_deciding_handle_never_creates(
    tmp_path: Path,
) -> None:
    """Cancel on a pending advance or deciding handle never creates."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)  # old job CANCELLATION_IN_PROGRESS

    pending = await h.runner.cancel(handle)
    assert pending.status is RunStatus.RUNNING and len(h.batch.requests) == 1
    assert h.batch.cancelled == [first.job_name]  # not requested twice
    h.batch.set_state(first.job_name, CANCELLED)
    # The database column still says "advance pending, no cancel"; the runner
    # must not complete the advance from it.
    stale = RunHandle(job_id=spec.job_id, external_ref=handle.external_ref)
    del h.handles.rows[spec.job_id]
    done = await h.runner.cancel(stale)
    assert done.status is RunStatus.CANCELLED
    assert len(h.batch.requests) == 1
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    deciding = _reserving(tmp_path / "deciding", {("us-east1-b", "e2-standard-4")})
    spec2 = deciding.spec()
    handle2 = await deciding.runner.submit(spec2)
    # A hold a crashed loop left behind is found by name and released.
    name = f"{batch_job_id(spec2.job_id, BatchPhase.AGENT)}-res"
    deciding.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    done2 = await deciding.runner.cancel(handle2)
    assert done2.status is RunStatus.CANCELLED
    assert deciding.batch.requests == []
    assert deciding.reservations.released == [name]  # type: ignore[attr-defined]
    assert deciding.secrets.deleted == [f"ge-job-{spec2.job_id}"]
    assert await deciding.runner.runtime_state(spec2.job_id) is RuntimeState.INACTIVE


async def test_cancel_intent_between_candidates_aborts_the_reserve_loop(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})

    class CancelAfterFirstProbe(RecordingObserver):
        async def attempt_ended(
            self,
            candidate_index: int,
            attempt: int,
            outcome: str,
            reason_code: str | None,
            *,
            phase: str,
            next_candidate_index: int | None = None,
            zone: str | None = None,
            machine_type: str | None = None,
        ) -> None:
            await super().attempt_ended(
                candidate_index,
                attempt,
                outcome,
                reason_code,
                phase=phase,
                next_candidate_index=next_candidate_index,
                zone=zone,
                machine_type=machine_type,
            )
            self.cancel = True

    obs = CancelAfterFirstProbe()
    spec = h.spec()
    done = await h.launch(spec, obs)
    assert done.status is RunStatus.CANCELLED
    assert h.batch.requests == [] and h.reservations.held == {}  # type: ignore[attr-defined]
    assert len(h.reservations.attempts) == 1  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]

    class CancelOnceHeld(RecordingObserver):
        async def attempt_started(
            self,
            candidate_index: int,
            region: str,
            zone: str | None,
            machine_type: str,
            attempt: int,
            *,
            phase: str,
        ) -> None:
            await super().attempt_started(
                candidate_index, region, zone, machine_type, attempt, phase=phase
            )
            self.cancel = zone == "us-east1-c"

    held = _reserving(tmp_path / "held", {("us-east1-c", "e2-standard-4")})
    spec2 = held.spec()
    done2 = await held.launch(spec2, CancelOnceHeld())
    assert done2.status is RunStatus.CANCELLED
    assert held.batch.requests == []
    assert held.reservations.released == [  # type: ignore[attr-defined]
        f"{batch_job_id(spec2.job_id, BatchPhase.AGENT)}-res"
    ]
    assert held.reservations.held == {}  # type: ignore[attr-defined]


async def test_a_bound_running_job_consumes_then_releases_exactly_once(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.job_name is not None and agent.reservation is not None
    h.batch.set_state(agent.job_name, RUNNING)
    h.reservations.consumed[agent.reservation] = 0  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert (
        _typed(handle).agent.reservation_state == "held"
    )  # RUNNING alone is not proof
    h.reservations.consumed[agent.reservation] = 1  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert _typed(handle).agent.reservation_state == "consumed"
    probes = h.reservations.in_use_calls  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert h.reservations.in_use_calls == probes  # type: ignore[attr-defined]
    assert _typed(handle).agent.reservation_state == "consumed"

    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.agent.reservation_state == "released"
    assert typed.grader is not None and typed.grader.reservation_state == "held"
    grader_res = typed.grader.reservation
    assert typed.grader.job_name is not None
    h.batch.set_state(typed.grader.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.reservations.released == [agent.reservation, grader_res]  # type: ignore[attr-defined]
    assert _typed(handle).grader.reservation_state == "released"  # type: ignore[union-attr]


async def test_spot_phases_follow_the_candidate_order_without_reservations(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    spec = h.spec(provisioning_model="SPOT")
    handle = await h.launch(spec)
    [request] = h.batch.requests
    assert request.region == "us-east1" and request.zone is None
    assert request.reservation is None and request.provisioning_model == "SPOT"
    assert h.reservations.attempts == []  # type: ignore[attr-defined]
    first = _typed(handle).agent
    assert first.job_name is not None and first.candidate_index == 0

    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region, target.zone) == (
        1,
        "us-central1",
        None,
    )
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    second = h.batch.requests[1]
    assert second.region == "us-central1" and second.zone is None
    assert (
        second.subnetwork
        == "regions/us-central1/subnetworks/ge-batch-subnet-us-central1"
    )
    typed = _typed(handle)
    assert typed.agent.candidate_index == 1 and typed.agent.attempt == 1
    assert h.reservations.attempts == []  # type: ignore[attr-defined]


async def test_the_grader_starts_at_the_agents_final_zone_with_a_fresh_budget(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, {("us-central1-a", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.region == "us-central1" and agent.job_name is not None
    probes_before = len(h.reservations.attempts)  # type: ignore[attr-defined]

    h.now += timedelta(seconds=1000)
    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert typed.placement_started_at == h.now
    assert typed.grader.candidate_index == 1 and typed.grader.attempt == 0
    grader_request = h.batch.requests[1]
    assert (
        grader_request.region == "us-central1"
        and grader_request.zone == "us-central1-a"
    )
    # One probe, in the agent's zone: region 1 was not re-tried.
    assert h.reservations.attempts[probes_before:] == [  # type: ignore[attr-defined]
        (
            f"{batch_job_id(spec.job_id, BatchPhase.GRADER)}-res",
            "us-central1-a",
            "e2-standard-4",
        )
    ]


async def test_the_grader_leads_with_the_agents_final_zone_not_the_candidates_first(
    tmp_path: Path,
) -> None:
    """Devin r11: an agent that landed in the candidate's second zone hands the
    grader that zone first, not a fresh sweep from the candidate's first zone."""
    h = _two_regions(
        tmp_path, {("us-east1-c", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.zone) == (0, "us-east1-c")
    assert agent.job_name is not None
    probes_before = len(h.reservations.attempts)  # type: ignore[attr-defined]

    h.batch.set_state(agent.job_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER and typed.grader is not None
    assert typed.grader.zone == "us-east1-c"
    assert h.reservations.attempts[probes_before:] == [  # type: ignore[attr-defined]
        (
            f"{batch_job_id(spec.job_id, BatchPhase.GRADER)}-res",
            "us-east1-c",
            "e2-standard-4",
        )
    ]


async def test_a_denied_capacity_read_fails_the_job_instead_of_queueing_unbound(
    tmp_path: Path,
) -> None:
    """Live 2026-09-03: five jobs queued unbound because the worker lacked
    compute.regions.get. A denial is terminal, named, and creates no Batch job."""

    class Denied(Exception):
        code = 403

    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    assert h.capacity is not None
    h.capacity.raises["us-east1"] = Denied(
        "403 GET .../regions/us-east1: Required 'compute.regions.get' permission"
    )
    spec = h.spec()
    handle = await h.runner.status(await h.runner.submit(spec))
    assert handle.status is RunStatus.FAILED
    assert handle.failure_retryable is False
    assert "compute.regions.get" in (handle.error or "")
    assert h.batch.requests == []
    assert h.reservations.attempts == []  # type: ignore[attr-defined]


async def test_a_malformed_external_ref_probes_unknown_not_inactive(
    tmp_path: Path,
) -> None:
    """Macroscope r1: INACTIVE would let the worker relaunch over a live Batch job."""
    h = Harness(tmp_path)
    assert (
        await h.runner.runtime_state(uuid4(), external_ref="{not json")
        is RuntimeState.UNKNOWN
    )
    assert await h.runner.runtime_state(uuid4()) is RuntimeState.INACTIVE


async def test_a_dropped_zone_moves_to_the_candidates_next_zone_not_the_next_region(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the live position vanished from eligibility (its zone no
    longer offers the type); the same candidate's other zones still come first."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.zone) == (0, "us-east1-b")
    assert h.capacity is not None
    h.capacity.not_offered.add(("us-east1-b", "e2-standard-4"))
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.zone) == (0, "us-east1-c")


async def test_a_config_fault_while_advancing_cancels_and_fails_the_stalled_job(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the advance path refuses like the initial one, instead of
    raising out of every poll while the Batch job and hold stay live."""

    class Denied(Exception):
        code = 403

    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.job_name is not None and agent.reservation is not None
    assert h.capacity is not None
    h.capacity.raises["us-east1"] = Denied("Required 'compute.regions.get' permission")
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_retryable is False
    assert "compute.regions.get" in (handle.error or "")
    assert agent.job_name in h.batch.cancelled
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_the_initiating_runner_follows_the_groups_sized_decision(
    tmp_path: Path,
) -> None:
    """Macroscope r1: the group moved to a later candidate for every sibling; the
    runner that triggered it must land there too, not at its own proposal."""
    h = Harness(tmp_path, settings=batch_settings(placements=FOUR_REGIONS))
    obs = RecordingObserver()
    obs.answer = 3
    spec = h.spec()
    handle = await h.runner.status(await h.runner.submit(spec), observer=obs)
    agent = _typed(handle).agent
    assert agent.candidate_index == 0 and agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.region) == (3, "us-central1")
    assert obs.next_candidates[-1] == 1  # the runner's own proposal was told first


async def test_a_sibling_launching_behind_the_group_follows_it_before_creating(
    tmp_path: Path,
) -> None:
    """Macroscope r4: the group moved after this sibling read its decision; the
    start is validated under the decision lock and no Batch job lands behind it."""
    h = Harness(tmp_path, settings=batch_settings(placements=FOUR_REGIONS))
    obs = RecordingObserver()
    obs.started_answer = 2
    handle = await h.launch(h.spec(), observer=obs)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    assert (agent.candidate_index, agent.region) == (2, "us-west2")
    assert [e[1] for e in obs.events if e[0] == "started"] == [0, 2]
    assert all("locations/us-east1/" not in job for job in h.batch.jobs)


async def test_an_unclassified_settled_failure_is_not_reported_as_capacity(
    tmp_path: Path,
) -> None:
    """Macroscope r1: no terminal record means the worker classifies, never
    a retryable capacity failure invented on re-read."""
    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = _typed(handle).model_copy(
        update={"terminal_status": "failed", "terminal_failure": None}
    )
    settled = h.runner._settled(typed)
    assert settled.status is RunStatus.FAILED
    assert settled.failure_reason is None and settled.failure_retryable is None


async def test_a_pending_advance_keeps_cancelling_a_job_that_reached_running(
    tmp_path: Path,
) -> None:
    """Macroscope r2: the cancel is asynchronous; RUNNING before it lands must not
    orphan the durable advance."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    agent = _typed(handle).agent
    assert agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending is not None
    assert h.batch.cancelled == [agent.job_name]
    h.batch.set_state(agent.job_name, RUNNING)  # the VM came up before the cancel
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending is not None
    assert h.batch.cancelled == [agent.job_name, agent.job_name]


async def test_a_bad_candidate_index_is_refused_before_any_external_write(
    tmp_path: Path,
) -> None:
    """Macroscope r2: no manifest, no secret, no handle for a malformed kwarg."""
    h = Harness(tmp_path)
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "environment_kwargs": {
                **spec.environment_kwargs,
                "placement_candidate_index": "west",
            }
        }
    )
    with pytest.raises(GcpBatchRefused, match="placement_candidate_index"):
        await h.runner.submit(spec)
    assert h.secrets.payloads == {}
    assert await h.runner.read_handle(spec.job_id) is None


async def test_a_spot_job_releases_a_hold_a_reserving_predecessor_left(
    tmp_path: Path,
) -> None:
    """Macroscope r2: not reserving now must still not leak the earlier hold."""
    h = _reserving(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec(provisioning_model="SPOT")
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT, 0)}-res"
    await h.reservations.reserve(name, zone="us-east1-b", machine_type="e2-standard-4")
    assert name in h.reservations.held  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert name not in h.reservations.held  # type: ignore[attr-defined]
    assert _typed(handle).agent.reservation is None


async def test_the_budget_expiring_after_a_probe_creates_nothing_and_releases(
    tmp_path: Path,
) -> None:
    """Macroscope r2: gates are re-read after the awaits that precede a create."""
    h = _reserving(tmp_path, ALL_TWO_REGION_ZONES)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    typed = _typed(handle)
    assert typed.placement_started_at is not None
    original_reserve = h.reservations.reserve

    async def reserve_then_expire(*args: object, **kwargs: object) -> object:
        hold = await original_reserve(*args, **kwargs)
        h.now += timedelta(seconds=h.runner._settings.placement_total_seconds + 1)
        return hold

    h.reservations.reserve = reserve_then_expire  # type: ignore[method-assign]
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"
    assert h.batch.requests == []
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_a_quota_recreate_adopted_after_a_crash_keeps_the_prior_hold(
    tmp_path: Path,
) -> None:
    """A job created by an older worker can still be using the -r0 hold."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle)
    handle = await _as_legacy_quota_recreate(h, handle)
    before_create = _typed(handle)  # durable skip-quota intent, -r0 hold recorded
    assert before_create.advance_pending is not None
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    after = _typed(handle)
    assert after.agent.attempt == 1 and after.agent.reservation == first.reservation
    # Crash between create and write: the -r1 job exists, the handle does not know.
    await h.runner._write_handle(before_create)
    resumed = _typed(await h.runner.status(await h.runner.read_handle(spec.job_id)))
    assert len(h.batch.requests) == 2, "adopted, not recreated"
    assert resumed.agent.attempt == 1
    assert resumed.agent.reservation == first.reservation
    assert resumed.agent.reservation_state == "held"


async def test_a_quota_recreate_follows_a_group_that_moved_and_drops_its_hold(
    tmp_path: Path,
) -> None:
    """Greptile r5: the skip-quota target is stale once the group has moved on;
    the -r1 job lands with the group and the kept -r0 hold is released."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), observer=obs)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    assert first.candidate_index == 0
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is not None
    h.batch.set_state(first.job_name, CANCELLED)
    obs.started_answer = 1  # a sibling moved the group meanwhile
    handle = await h.runner.status(handle, observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region) == (1, "us-central1")
    assert agent.job_name is not None and "us-central1" in agent.job_name
    assert first.reservation in h.reservations.released  # type: ignore[attr-defined]
    assert agent.reservation not in (None, first.reservation)


async def test_a_left_behind_hold_is_dropped_when_the_group_moved_on(
    tmp_path: Path,
) -> None:
    """Greptile r5: a hold left by a crashed reserve loop sits behind the group."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    obs = RecordingObserver()
    obs.started_answer = 1
    handle = await h.runner.status(handle, observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region) == (1, "us-central1")
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 1 and h.batch.requests[0].region == "us-central1"
    assert [e[1] for e in obs.events if e[0] == "started"] == [0, 1]


async def test_no_capacity_still_follows_a_group_that_moved_meanwhile(
    tmp_path: Path,
) -> None:
    """Macroscope r6 / Greptile r7, as amended by 183: no capacity anywhere and
    the group moved on while this sibling reported its start; the refusal is
    still reported at the candidate the group settled on, and no job is created."""
    h = _two_regions(tmp_path, set())
    obs = RecordingObserver()
    obs.started_answer = 1
    handle = await h.launch(h.spec(placement_candidate_index=0), observer=obs)
    assert h.batch.requests == []
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    # us-east1 stalls to us-central1 mid-queue, then the fallback re-affirms it.
    assert [e[1] for e in obs.events if e[0] == "started"] == [0, 1, 1]


async def test_the_initiating_runner_takes_the_groups_sized_shape_too(
    tmp_path: Path,
) -> None:
    """Macroscope r6: same candidate, different shape; the group's fitted machine
    type wins over the runner's own proposal."""
    placements = [
        {
            "region": "us-east1",
            "zones": ["us-east1-a"],
            "machine_types": ["e2-standard-4"],
        },
        {
            "region": "us-west1",
            "zones": ["us-west1-a"],
            "subnetwork": "ge-batch-subnet-us-west1",
            "machine_types": ["e2-standard-4", "n2-standard-4"],
        },
    ]
    h = Harness(tmp_path, settings=batch_settings(placements=placements))
    obs = RecordingObserver()
    obs.answer = SettledPlacement(1, "n2-standard-4")
    handle = await h.runner.status(await h.runner.submit(h.spec()), observer=obs)
    agent = _typed(handle).agent
    assert agent.candidate_index == 0 and agent.job_name is not None
    h.batch.set_state(agent.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None
    assert (target.candidate_index, target.machine_type) == (1, "n2-standard-4")


async def test_a_group_move_during_the_probe_releases_the_hold_and_follows(
    tmp_path: Path,
) -> None:
    """Macroscope r7: the decision moved while this sibling was reserving; the
    hold it just took is released and the bound create lands with the group."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    obs = RecordingObserver()
    obs.current_answer = 1  # what the pre-create re-read sees after the probe
    handle = await h.launch(h.spec(), observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region) == (1, "us-central1")
    assert agent.reservation is not None and agent.zone == "us-central1-a"
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.reservation == agent.reservation
    assert len(h.reservations.released) == 1  # type: ignore[attr-defined]
    assert "us-east1" not in str(list(h.reservations.held.values()))  # type: ignore[attr-defined]
    assert ("ended", 0, 0, "superseded", None) in obs.events


async def test_a_hold_in_hand_is_kept_when_the_group_moves_backward(
    tmp_path: Path,
) -> None:
    """A backward re-rank during the probe must not release capacity already held;
    only a forward move or a reshape supersedes a hold (review, P2)."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    obs = RecordingObserver()
    obs.current_answer = 0  # the group re-ranked back behind this sibling
    handle = await h.launch(h.spec(placement_candidate_index=1), observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.zone) == (1, "us-central1-a")
    [request] = h.batch.requests
    assert request.region == "us-central1" and request.reservation == agent.reservation
    assert h.reservations.released == []  # type: ignore[attr-defined]
    assert not any(e[3:4] == ("superseded",) for e in obs.events if e[0] == "ended")


async def test_a_queued_job_follows_a_group_that_moved_after_its_create(
    tmp_path: Path,
) -> None:
    """Macroscope r8: the create raced a sibling's advance; the next poll cancels
    the queued job, releases its hold and places it with the group."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), observer=obs)
    first = _typed(handle).agent
    assert (first.candidate_index, first.zone) == (0, "us-east1-b")
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    obs.current_answer = 1  # the group moved on right after this create
    handle = await h.runner.status(handle, observer=obs)
    target = _typed(handle).advance_pending
    assert target is not None and target.candidate_index == 1
    assert first.job_name in h.batch.cancelled
    assert ("ended", 0, 0, "superseded", "GROUP_MOVED") in obs.events
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    agent = _typed(handle).agent
    assert (agent.candidate_index, agent.region, agent.attempt) == (1, "us-central1", 1)
    assert first.reservation in h.reservations.released  # type: ignore[attr-defined]
    assert agent.reservation is not None and agent.zone == "us-central1-a"


async def test_a_running_job_is_not_moved_when_the_group_advances(
    tmp_path: Path,
) -> None:
    """Moving a VM that already executes would waste its work; only queued jobs
    follow the decision."""
    h = _two_regions(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-central1-a", "e2-standard-4")}
    )
    obs = RecordingObserver()
    handle = await h.launch(h.spec(), observer=obs)
    first = _typed(handle).agent
    assert first.job_name is not None
    h.batch.set_state(first.job_name, RUNNING, at=h.now)
    obs.current_answer = 1
    handle = await h.runner.status(handle, observer=obs)
    assert _typed(handle).advance_pending is None
    assert first.job_name not in h.batch.cancelled


async def test_runtime_state_from_external_ref_finishes_a_v1_fallback(
    tmp_path: Path,
) -> None:
    """Macroscope r8: recovery without a handle file must not read a cancelled v1
    job with a pending fallback as INACTIVE."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    old = _version_1(handle.external_ref)
    old["fallback_pending"] = True
    del h.handles.rows[spec.job_id]
    h.batch.set_state(first, CANCELLED)
    state = await h.runner.runtime_state(spec.job_id, external_ref=json.dumps(old))
    assert state is RuntimeState.ACTIVE


async def test_provider_metadata_carries_placement_for_each_phase(
    tmp_path: Path,
) -> None:
    """Provider metadata carries placement for each phase."""
    h = _two_regions(tmp_path, {("us-central1-a", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    payload = await h.runner.provider_metadata(spec.job_id)
    assert payload is not None
    agent = payload["phases"]["agent"]
    assert agent["region"] == "us-central1" and agent["candidate_index"] == 1
    assert agent["attempt"] == 0 and agent["reservation_state"] == "held"
    assert payload["placement_attempts"] == 0
    assert payload["placement_started_at"] == h.now.isoformat()
    assert _typed(handle).agent.job_name == agent["job_name"]


async def test_the_runner_exposes_its_capacity_client_for_group_decisions(
    tmp_path: Path,
) -> None:
    """KTD3: the worker sizes a run group's shared placement against live headroom."""
    h = Harness(tmp_path)
    assert await h.runner.capacity_client() is h.capacity
    h.capacity = None
    h.runner._clients = None
    assert await h.runner.capacity_client() is None


# --- review fixes: budget/cancel gates, config faults, phase, v1 attempts ----


async def test_a_left_behind_hold_is_released_when_the_budget_is_already_spent(
    tmp_path: Path,
) -> None:
    """Review #3: the left-behind branch created a job past the ceiling."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    h.now += timedelta(seconds=h.settings.placement_total_seconds)

    obs = RecordingObserver()
    done = await h.runner.status(handle, observer=obs)
    assert done.status is RunStatus.FAILED
    assert done.failure_reason == "capacity_unavailable"
    assert done.failure_retryable is True
    assert h.batch.requests == []
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


async def test_a_cancel_request_releases_a_left_behind_hold_before_terminalising(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    name = f"{batch_job_id(spec.job_id, BatchPhase.AGENT)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]

    done = await h.runner.status(handle, observer=RecordingObserver(cancel=True))
    assert done.status is RunStatus.CANCELLED
    assert h.batch.requests == []
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]


def test_preflight_refuses_a_machine_type_with_no_quota_metric_row() -> None:
    """Review #5: `status()` would raise forever on an unmapped family."""
    s = batch_settings(fallback_machine_type="zz-standard-4")
    kwargs = {"project_id": PROJECT, "region": REGION}
    reasons = preflight_reasons(
        s, task_cas=CasLocation(bucket="b", project=PROJECT), environment_kwargs=kwargs
    )
    assert any("zz" in r and "quota metric" in r for r in reasons)

    chosen = preflight_reasons(
        batch_settings(),
        task_cas=CasLocation(bucket="b", project=PROJECT),
        environment_kwargs={**kwargs, "machine_type": "e2-standard"},
    )
    assert any("vCPU" in r for r in chosen)
    assert (
        preflight_reasons(
            batch_settings(),
            task_cas=CasLocation(bucket="b", project=PROJECT),
            environment_kwargs=kwargs,
        )
        == []
    )


async def test_a_placement_config_fault_fails_the_job_instead_of_polling_forever(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    # A settings-declared type that never reached preflight's candidate list.
    h.settings.placements[0].machine_types.append("zz-standard-4")

    done = await h.runner.status(handle)
    assert done.status is RunStatus.FAILED
    assert done.failure_stage == "agent" and done.failure_retryable is False
    assert done.failure_reason is not None and "zz" in done.failure_reason
    assert h.batch.requests == []
    assert h.secrets.deleted == [f"ge-job-{spec.job_id}"]


async def test_a_settled_config_fault_is_re_reported_verbatim_on_every_poll(
    tmp_path: Path,
) -> None:
    """PR210 r2: `_settled` relabelled every no-job failure as retryable capacity."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    h.settings.placements[0].machine_types.append("zz-standard-4")

    first = await h.runner.status(handle)
    assert first.status is RunStatus.FAILED and first.failure_retryable is False
    second = await h.runner.status(first)
    assert second.status is RunStatus.FAILED
    assert second.failure_retryable is False
    assert second.failure_stage == first.failure_stage
    assert second.failure_reason == first.failure_reason
    assert second.error == first.error
    assert h.batch.requests == []


async def test_a_settled_budget_expiry_stays_retryable_capacity_on_every_poll(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, set(), placement_total_seconds=30)

    def probe_costs_twenty_seconds() -> None:
        h.now += timedelta(seconds=20)

    h.reservations.tick = probe_costs_twenty_seconds  # type: ignore[attr-defined]
    handle = await h.runner.submit(h.spec())

    first = await h.runner.status(handle)
    assert first.failure_reason == "capacity_unavailable"
    second = await h.runner.status(first)
    assert second.status is RunStatus.FAILED
    assert second.failure_stage == "agent"
    assert second.failure_reason == "capacity_unavailable"
    assert second.failure_retryable is True
    assert second.error == first.error


async def test_a_rehydrated_settled_handle_keeps_its_terminal_failure(
    tmp_path: Path,
) -> None:
    """The record must survive `external_ref` when the worker lost its work dir."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.runner.submit(spec)
    h.settings.placements[0].machine_types.append("zz-standard-4")

    first = await h.runner.status(handle)
    settled = _typed(first).terminal_failure
    assert settled is not None and settled.retryable is False
    assert settled.stage == "agent" and settled.error == first.error
    del h.handles.rows[spec.job_id]

    rehydrated = await h.runner.status(first)
    assert rehydrated.status is RunStatus.FAILED
    assert rehydrated.failure_retryable is False
    assert rehydrated.failure_reason == first.failure_reason
    assert rehydrated.error == first.error


async def test_a_grader_attempt_reports_its_phase_to_the_observer(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    assert obs.phases == [("started", "agent")]

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle, observer=obs)
    assert obs.phases[-1] == ("started", "grader")


async def test_a_cross_candidate_stall_reports_stalled_not_stalled_zone(
    tmp_path: Path,
) -> None:
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, obs)
    first = _typed(handle).agent
    assert first.candidate_index == 0 and first.zone == "us-east1-b"
    assert first.job_name is not None

    # Zone c of the same candidate is next: a zone outcome, not a region one.
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=obs)
    assert obs.ended()[-1] == ("ended", 0, 0, "stalled_zone", "placement_timeout")
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=obs)
    second = _typed(handle).agent
    assert second.zone == "us-east1-c" and second.job_name is not None

    # Candidate 0 is now spent; the next target is us-central1: a region stall.
    h.batch.set_state(second.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    await h.runner.status(handle, observer=obs)
    assert obs.ended()[-1] == ("ended", 0, 1, "stalled", "placement_timeout")
    assert obs.phases[-1] == ("ended", "agent")


async def test_a_version_1_handle_reads_its_attempt_from_the_job_name(
    tmp_path: Path,
) -> None:
    """Review #1: v1 counted retries only in the `-rN` suffix."""
    h = Harness(tmp_path)
    spec = h.spec()
    live = await h.launch(spec)
    old = _version_1(live.external_ref)
    agent = old["agent"]
    assert isinstance(agent, dict)
    agent["job_name"] = (
        f"projects/{PROJECT}/locations/{REGION}/jobs/"
        f"{batch_job_id(spec.job_id, BatchPhase.AGENT, 1)}"
    )
    h.handles.rows[spec.job_id] = json.dumps(old)

    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.agent.attempt == 1
    assert batch_job_id(
        spec.job_id, BatchPhase.AGENT, typed.agent.attempt + 1
    ).endswith("-r2")


async def test_a_crash_between_create_and_write_adopts_the_job_not_a_twin(
    tmp_path: Path,
) -> None:
    """Devin r3: a Spot create that returned before the handle write is adopted."""
    from ge_core.gcp_batch.handle import AdvanceTarget, PhaseRecord
    from ge_core.gcp_batch.placement import PlacementCandidate

    two = batch_settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork="ge-batch-subnet",
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["e2-standard-4"],
            ),
        ]
    )
    h = Harness(tmp_path, settings=two)
    spec = h.spec(dataset="apex-agents", provisioning_model="SPOT")
    handle = await h.launch(spec)
    created = _typed(handle)
    assert created.agent.job_name is not None and len(h.batch.requests) == 1

    # Rewind the handle to the instant before create_job returned: the intent
    # is durable, the job name is not.
    pre = created.model_copy(
        update={
            "agent": PhaseRecord(attempt=created.agent.attempt),
            "advance_pending": AdvanceTarget(
                candidate_index=0,
                region="us-east1",
                zone=None,
                machine_type="e2-standard-4",
            ),
        }
    )
    await h.runner._write_handle(pre)
    # Region 0 now has no headroom, so a re-decision would pick us-east4.
    h.capacity.quota[("us-east1", "CPUS")] = (8.0, 8.0)

    resumed = await h.runner.status(await h.runner.read_handle(spec.job_id))
    typed = _typed(resumed)
    assert len(h.batch.requests) == 1, "no second paid job"
    assert typed.agent.job_name == created.agent.job_name
    assert typed.agent.region == "us-east1" and typed.advance_pending is None


async def test_a_zoneless_candidate_places_region_level_after_quota(
    tmp_path: Path,
) -> None:
    """Devin r3: an empty zones list means region-level placement, not exclusion."""
    from ge_core.gcp_batch.placement import PlacementCandidate

    zoneless = batch_settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=[],
                subnetwork="ge-batch-subnet",
                machine_types=["e2-standard-4"],
            )
        ]
    )
    h = Harness(tmp_path, settings=zoneless)
    handle = await h.launch(h.spec())
    typed = _typed(handle)
    assert typed.agent.job_name is not None
    assert h.batch.requests[0].zone is None and h.batch.requests[0].reservation is None
    assert typed.agent.region == "us-east1" and typed.agent.reservation is None


def test_preflight_accepts_shared_core_machine_types() -> None:
    """Devin r4: e2-micro is a valid Batch shape and must not be refused at submit."""
    from ge_core.adapters.gcp_batch_runner import _machine_type_reasons

    assert _machine_type_reasons(batch_settings(), {"machine_type": "e2-micro"}) == []
    assert (
        _machine_type_reasons(batch_settings(), {"machine_type": "e2-standard"}) != []
    )


async def test_candidate_machine_preferences_lead_without_a_job_override(
    tmp_path: Path,
) -> None:
    """Devin r5: a candidate leads with its own machine type unless the job chose."""
    from ge_core.gcp_batch.placement import PlacementCandidate

    two = batch_settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork="ge-batch-subnet",
                machine_types=["n2-standard-4", "e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["c2-standard-4"],
            ),
        ]
    )
    h = Harness(tmp_path, settings=two)
    h.reservations = FakeReservations(
        {
            ("us-east1-b", "n2-standard-4"),
            ("us-east1-b", "e2-standard-4"),
            ("us-east4-a", "c2-standard-4"),
        }
    )
    h.batch = FakeBatch(h.reservations)
    handle = await h.launch(h.spec())
    assert _typed(handle).agent.machine_type == "n2-standard-4"

    chosen = await h.launch(h.spec(machine_type="e2-standard-4"))
    assert _typed(chosen).agent.machine_type == "e2-standard-4"


def test_preflight_checks_every_candidate_fallback_type() -> None:
    """Devin r6: an invalid fallback in an explicit candidate is refused at submit."""
    from ge_core.adapters.gcp_batch_runner import _machine_type_reasons
    from ge_core.gcp_batch.placement import PlacementCandidate

    s = batch_settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["e2-standard-4", "zz-standard-4"],
            )
        ]
    )
    reasons = _machine_type_reasons(s, {"machine_type": "e2-standard-4"})
    assert any("zz" in r for r in reasons)


async def _expiring_live_job(tmp_path: Path) -> tuple[Harness, RunHandle, str]:
    """A live SCHEDULED job whose placement budget has just expired."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    job = _typed(handle).agent.job_name
    assert job is not None
    h.batch.set_state(job, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=1900)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING and h.batch.cancelled == [job]
    return h, handle, job


async def test_budget_expiry_outranks_a_job_that_starts_running(tmp_path: Path) -> None:
    """Devin r8: RUNNING after the cancel request keeps cancelling, never grades."""
    h, handle, job = await _expiring_live_job(tmp_path)
    h.batch.set_state(job, RUNNING)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert h.batch.cancelled == [job, job]  # re-requested, idempotent
    assert _typed(handle).grader is None
    h.batch.set_state(job, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"


async def test_budget_expiry_settles_a_racing_terminal_as_capacity(
    tmp_path: Path,
) -> None:
    """Devin r8: SUCCEEDED or FAILED after expiry still settles as capacity."""
    for terminal in (SUCCEEDED, FAILED):
        h, handle, job = await _expiring_live_job(tmp_path / terminal.lower())
        h.batch.set_state(job, terminal)
        handle = await h.runner.status(handle)
        assert handle.status is RunStatus.FAILED
        assert handle.failure_reason == "capacity_unavailable"
        assert handle.failure_retryable is True


async def test_an_explicit_cancel_during_budget_cancellation_wins(
    tmp_path: Path,
) -> None:
    """Devin r8: the user's cancel outranks the capacity classification."""
    h, handle, job = await _expiring_live_job(tmp_path)
    h.batch.set_state(job, CANCELLATION_IN_PROGRESS)
    handle = await h.runner.cancel(handle)
    h.batch.set_state(job, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.CANCELLED
    assert handle.failure_reason is None


class ProvenanceImages(FakeImages):
    """Resolve only the fixture's requested images, with metadata by digest."""

    def __init__(self, settings: GcpBatchSettings, digest: str, **kwargs) -> None:
        """Keep the configured runner and sidecar identities independently."""
        super().__init__(digest, **kwargs)
        assert settings.runner_image
        self.runner_reference = settings.runner_image
        repository = (
            self.runner_reference.split("@", 1)[0]
            if "@" in self.runner_reference
            else self.runner_reference.rsplit(":", 1)[0]
        )
        self.publication_tag = f"{repository}:toolchain-b7f4423fa649428e-gcpbatch"
        self.references = {
            ref
            for ref in (
                settings.runner_image,
                settings.egress_sidecar_image,
                self.publication_tag,
            )
            if ref
        }
        self.metadata_reads: list[str] = []

    def resolved(self, reference: str) -> str:
        """Resolve one configured reference without consulting the runner."""
        assert reference in self.references, reference
        return (
            reference
            if "@sha256:" in reference
            else (f"{reference.rsplit(':', 1)[0]}@{self.digest}")
        )

    async def digest_for(self, reference: str) -> str:
        """Only known fixture tags have a digest."""
        resolved = self.resolved(reference)
        self.asked.append(reference)
        return resolved

    async def confirm(self, reference: str) -> None:
        """Confirm only the configured exact pins."""
        assert reference in {self.resolved(ref) for ref in self.references}
        self.asked.append(reference)

    async def labels_for(self, reference: str) -> dict[str, str]:
        """The runner's OCI labels belong to the resolved runner image only."""
        assert reference == self.resolved(self.runner_reference), reference
        self.metadata_reads.append(reference)
        return dict(self.labels)

    async def entrypoint_for(self, reference: str) -> list[str] | None:
        """The entrypoint belongs to that same resolved runner image."""
        assert reference == self.resolved(self.runner_reference), reference
        return self.entrypoint


@pytest.mark.usefixtures("provenance_contract")
async def test_a_tagged_runner_image_is_resolved_to_its_digest_at_launch(
    tmp_path: Path,
) -> None:
    """No digest is pinned in settings (principal, 2026-09-03): the tag is
    asked of the registry at every launch and the VM runs what it answered."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    [request] = h.batch.requests
    expected = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    assert request.image == expected
    assert request.plain_env["GE_RUNNER_IMAGE"] == expected
    # 187: submit preflights the tag once more before the phase resolves it.
    assert h.images.asked and set(h.images.asked) == {tag}
    assert h.images.metadata_reads and set(h.images.metadata_reads) == {expected}


@pytest.mark.usefixtures("provenance_contract")
async def test_an_image_that_still_bakes_code_refuses_the_submit(
    tmp_path: Path,
) -> None:
    """An image without the toolchain labels predates the bootstrap: it would
    ignore the shipped wheels and run the code baked into it."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    h.images.labels = {"ge.manifest_schema": "2d1b4e740f99fb6f"}
    spec = h.spec()

    with pytest.raises(GcpBatchRefused, match="predates per-job runner code"):
        await h.runner.submit(spec)

    assert h.batch.requests == []
    for phase in (BatchPhase.AGENT, BatchPhase.GRADER):
        assert not await h.named.exists(manifest_object(spec.job_id, phase))


@pytest.mark.usefixtures("provenance_contract")
async def test_a_stale_toolchain_refuses_the_submit(tmp_path: Path) -> None:
    """An image built for another Harbor pin or lock is refused before a
    manifest or Batch job exists."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={REQUIREMENTS_LABEL: "0" * 16}
    )
    spec = h.spec()

    with pytest.raises(
        GcpBatchRefused, match="runner_image_behind_contract"
    ) as excinfo:
        await h.runner.submit(spec)

    message = str(excinfo.value)
    assert "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64 in message
    assert "a compatible runner image is required" in message
    assert h.batch.requests == []
    for phase in (BatchPhase.AGENT, BatchPhase.GRADER):
        assert not await h.named.exists(manifest_object(spec.job_id, phase))


@pytest.mark.usefixtures("provenance_contract")
async def test_a_stale_toolchain_fails_the_grader_phase(tmp_path: Path) -> None:
    """The tag can move between phases; a stale image is refused at every
    phase's image resolution, not only at submit."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    created_before = len(h.batch.requests)

    h.images.digest = "sha256:" + "f" * 64
    h.images.labels = {**h.images.labels, HARBOR_COMMIT_LABEL: IMAGE_PIN}
    handle = await h.runner.status(handle)

    assert handle.status is RunStatus.FAILED
    assert handle.error is not None and "runner_image_behind_contract" in handle.error
    assert len(h.batch.requests) == created_before
    grader = _typed(handle).grader
    assert grader is None or grader.job_name is None
    # Devin (PR 252): the diagnostic must survive later polls of the settled handle.
    again = await h.runner.status(handle)
    assert again.status is RunStatus.FAILED
    assert again.error is not None and "runner_image_behind_contract" in again.error
    assert again.failure_reason == "runner_image_stale"
    assert again.failure_retryable is False


@pytest.mark.usefixtures("provenance_contract")
async def test_runner_image_provenance_labels_are_surfaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """233a: labels are read and exposed, never a launch gate."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings,
        "sha256:" + "e" * 64,
        labels={
            SOURCE_COMMIT_LABEL: "abc1234",
            SOURCE_BRANCH_LABEL: "main",
            BUILT_AT_LABEL: "2026-09-09T00:00:00Z",
        },
    )

    digest = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    with caplog.at_level("INFO"):
        handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    provenance = [
        record.message
        for record in caplog.records
        if record.levelname == "INFO" and "runner image" in record.message
    ]
    assert any(
        digest in message and "built from abc1234 at 2026-09-09T00:00:00Z" in message
        for message in provenance
    )


def _fixture_non_ancestor(candidate: str, descendant: str, *, cwd=None) -> bool:
    """Answer the specific non-ancestor pair named by the fixtures."""
    assert (candidate, descendant) == ("bbbbbbb", "aaaaaaa")
    return False


@pytest.mark.usefixtures("provenance_contract")
async def test_a_non_ancestor_source_commit_warns_naming_both_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """233a rescope: never a refusal -- a non-ancestor image still launches."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.is_ancestor",
        _fixture_non_ancestor,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "bbbbbbb"}
    )

    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("bbbbbbb" in m and "aaaaaaa" in m for m in warnings)


@pytest.mark.usefixtures("provenance_contract")
async def test_missing_source_commit_label_is_tolerated_silently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """233a: a pre-233a image (no label) launches clean, no warning at all."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64, labels={})

    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    assert not any(
        "not an ancestor" in r.message
        for r in caplog.records
        if r.levelname == "WARNING"
    )


@pytest.mark.usefixtures("provenance_contract")
@pytest.mark.parametrize(
    "malformed_commit",
    [12345670, ["abc1234"], "abc123\x00"],
    ids=["int", "list", "nul-byte"],
)
async def test_a_malformed_source_commit_label_never_raises(
    tmp_path: Path,
    malformed_commit: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """233a review round 3 #2: a syntactically valid config whose
    ge.source_commit is the wrong type or contains a NUL must not escape
    the awaited provenance probe -- it is treated as unreadable and
    launch continues."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: malformed_commit}
    )

    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec())  # must not raise

    assert handle.status is RunStatus.RUNNING
    assert any(
        "malformed ge.source_commit" in record.message
        for record in caplog.records
        if record.levelname == "WARNING"
    )


@pytest.mark.usefixtures("provenance_contract")
async def test_the_provenance_info_line_is_logged_once_per_digest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """233a: the INFO line does not repeat on every phase's own resolution."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "abc1234"}
    )
    spec = h.spec()

    with caplog.at_level("INFO"):
        handle = await h.launch(spec)
        agent = h.job_name(spec.job_id, BatchPhase.AGENT)
        h.batch.set_state(agent, SUCCEEDED)
        await h.ship_done(spec.job_id, BatchPhase.AGENT)
        grader = await h.runner.status(handle)
        assert grader.status is RunStatus.RUNNING
        assert len(h.batch.requests) == 2

    info_lines = [
        r.message
        for r in caplog.records
        if r.levelname == "INFO" and "built from" in r.message
    ]
    assert len(info_lines) == 1


@pytest.mark.usefixtures("provenance_contract")
async def test_a_new_digest_launch_does_not_reuse_stale_provenance(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed B config read cannot emit A's provenance as evidence for B."""
    from ge_core.gcp_batch.registry import ImageResolveError

    class MutableImages(ProvenanceImages):
        """The runner retains its clients, so change the image state in place."""

        def __init__(self, settings: GcpBatchSettings, digest: str) -> None:
            """Keep mutable image state for the two sequential launches."""
            super().__init__(settings, digest)
            self.fail_labels = False

        async def labels_for(self, reference: str) -> dict[str, str]:
            """Return the selected metadata or the modeled read failure."""
            labels = await super().labels_for(reference)
            if self.fail_labels:
                raise ImageResolveError("registry unreachable")
            return labels

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = MutableImages(h.settings, "sha256:" + "a" * 64)
    h.images.labels = {**h.images.labels, SOURCE_COMMIT_LABEL: "abc1234"}

    digest_a = tag.rsplit(":", 1)[0] + "@sha256:" + "a" * 64
    digest_b = tag.rsplit(":", 1)[0] + "@sha256:" + "b" * 64
    with caplog.at_level("INFO"):
        first = await h.launch(h.spec())
        assert first.status is RunStatus.RUNNING
        assert h.batch.requests[-1].image == digest_a
        assert any(
            digest_a in record.message and "built from abc1234" in record.message
            for record in caplog.records
            if record.levelname == "INFO"
        )
        h.images.digest = "sha256:" + "b" * 64
        h.images.fail_labels = True
        second = await h.launch(h.spec())
    assert second.status is RunStatus.RUNNING
    assert digest_a != digest_b
    assert h.batch.requests[-1].image == digest_b
    assert any(
        "runner image provenance not read: registry unreachable" in record.message
        for record in caplog.records
        if record.levelname == "WARNING"
    )
    assert not any(
        digest_b in record.message and "built from" in record.message
        for record in caplog.records
        if record.levelname == "INFO"
    )


async def test_a_label_read_failure_launches_the_resolved_digest(
    tmp_path: Path,
) -> None:
    """A registry outage while reading labels fails open: the digest the tag
    resolved to still launches, with no contract to compare."""
    from ge_core.gcp_batch.registry import ImageResolveError

    class OutageImages(FakeImages):
        async def labels_for(self, reference: str) -> dict[str, str]:
            raise ImageResolveError("registry unreachable")

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = OutageImages("sha256:" + "e" * 64)

    handle = await h.launch(h.spec())
    digest = tag.rsplit(":", 1)[0] + "@sha256:" + "e" * 64

    assert handle.status is RunStatus.RUNNING
    assert h.batch.requests[-1].image == digest


@pytest.mark.usefixtures("provenance_contract")
async def test_a_deleted_digest_pin_is_refused(
    tmp_path: Path,
) -> None:
    """Codex PR 616: only a fresh manifest HEAD proves a pinned digest survived the
    cleanup policy, so a 404 on that HEAD refuses the launch."""
    from ge_core.gcp_batch.registry import ImageNotFound

    class GoneImages(ProvenanceImages):
        async def confirm(self, reference: str) -> None:
            """The exact pinned image is absent."""
            await super().confirm(reference)
            raise ImageNotFound(f"{reference}: registry answered 404")

        async def digest_for(self, reference: str) -> str:
            """There is also no published replacement for the missing pin."""
            assert reference == self.publication_tag
            self.asked.append(reference)
            raise ImageNotFound(f"{reference}: registry answered 404")

    pinned = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    h = Harness(tmp_path, settings=batch_settings(runner_image=pinned))
    h.images = GoneImages(h.settings, "sha256:" + "e" * 64)

    with pytest.raises(GcpBatchRefused, match="GE_GCPBATCH__RUNNER_IMAGE"):
        await h.runner.submit(h.spec())
    assert h.images.asked == [pinned, h.images.publication_tag]
    assert not h.batch.requests


async def test_a_registry_fault_never_refuses_a_digest_pin(tmp_path: Path) -> None:
    """Codex PR 616: a token or network fault is not a deleted image; the launch
    proceeds as it does for a tag, and Batch's own pull is the final check."""
    from ge_core.gcp_batch.registry import ImageResolveError

    class FlakyImages(FakeImages):
        async def confirm(self, reference: str) -> None:
            raise ImageResolveError(f"{reference}: registry unreachable")

        async def labels_for(self, reference: str) -> dict[str, str]:
            raise ImageResolveError(f"{reference}: image labels unreadable")

    pinned = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    h = Harness(tmp_path, settings=batch_settings(runner_image=pinned))
    h.images = FlakyImages("sha256:" + "e" * 64)

    handle = await h.launch(h.spec())
    assert handle.status is RunStatus.RUNNING
    assert h.batch.requests[-1].image == pinned


@pytest.mark.usefixtures("provenance_contract")
async def test_the_non_ancestor_warning_is_logged_once_per_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """233a review #3: only the INFO line was gated per digest before; the
    WARNING must be too, or every phase's own resolution floods the log."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.build_info.is_ancestor",
        _fixture_non_ancestor,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "bbbbbbb"}
    )
    spec = h.spec()

    with caplog.at_level("WARNING"):
        handle = await h.launch(
            spec
        )  # 1st _runner_image() call: submit preflight + create
        agent = h.job_name(spec.job_id, BatchPhase.AGENT)
        h.batch.set_state(agent, SUCCEEDED)
        await h.ship_done(spec.job_id, BatchPhase.AGENT)
        grader = await h.runner.status(handle)
        assert grader.status is RunStatus.RUNNING
        assert len(h.batch.requests) == 2  # 2nd: grader's own resolve

    warnings = [
        r.message
        for r in caplog.records
        if r.levelname == "WARNING" and "not an ancestor" in r.message
    ]
    assert len(warnings) == 1


@pytest.mark.usefixtures("provenance_contract")
async def test_provenance_probes_run_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233a review #5: `subprocess.run` must never execute directly on the
    event loop thread -- asyncio.to_thread dispatches the git probes."""
    import subprocess
    import threading

    from ge_core import build_info

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={SOURCE_COMMIT_LABEL: "abc1234"}
    )
    main_thread = threading.get_ident()
    off_loop_calls: list[tuple[str, ...]] = []

    def guarded_run(
        argv: list[str],
        *,
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Model only the requested git probes, with subprocess error semantics."""
        assert threading.get_ident() != main_thread, "git ran on the event loop"
        assert argv[:2] == ["git", "-C"] and capture_output and text
        assert Path(argv[2]).is_dir() and timeout is not None
        command = tuple(argv[3:])
        outcomes = {
            ("rev-parse", "--git-dir"): (0, ".git\n"),
            ("rev-parse", "HEAD"): (0, "bbbbbbb\n"),
            ("merge-base", "--is-ancestor", "abc1234", "bbbbbbb"): (1, ""),
        }
        code, stdout = outcomes[command]
        off_loop_calls.append(command)
        result = subprocess.CompletedProcess(argv, code, stdout, "")
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr("ge_core.build_info.subprocess.run", guarded_run)
    monkeypatch.delenv("GE_SOURCE_COMMIT", raising=False)
    build_info.clear_caches()
    try:
        handle = await h.launch(h.spec())
        assert handle.status is RunStatus.RUNNING
        assert off_loop_calls == [
            ("rev-parse", "--git-dir"),
            ("rev-parse", "HEAD"),
            ("rev-parse", "--git-dir"),
            ("merge-base", "--is-ancestor", "abc1234", "bbbbbbb"),
        ]
    finally:
        build_info.clear_caches()


@pytest.mark.usefixtures("provenance_contract")
async def test_the_egress_sidecar_is_staged_under_harbors_name(tmp_path: Path) -> None:
    """A no-network verifier makes Harbor look for its content-addressed sidecar
    image; the VM stages our registry build under that exact name first."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
    h = Harness(tmp_path, settings=batch_settings(egress_sidecar_image=sidecar))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    task_image = "us-east1-docker.pkg.dev/proj/ge/task-env@sha256:" + "a" * 64
    spec = h.spec(images={"task-env:1": task_image})
    await h.launch(spec)

    for phase in (BatchPhase.AGENT, BatchPhase.GRADER):
        manifest = PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        )
        assert manifest.images["task-env:1"] == task_image
        assert manifest.images[sidecar_local_name()] == (
            "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar@sha256:" + "e" * 64
        )
    assert sidecar in h.images.asked


@pytest.mark.usefixtures("provenance_contract")
async def test_sandbox_images_may_not_override_the_platform_sidecar(
    tmp_path: Path,
) -> None:
    """A task-controlled images entry keyed by the sidecar's reserved local
    name would otherwise overwrite Harbor's trusted egress-control image."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
    h = Harness(tmp_path, settings=batch_settings(egress_sidecar_image=sidecar))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    other_image = "us-east1-docker.pkg.dev/proj/ge/other-image@sha256:" + "b" * 64
    spec = h.spec(images={sidecar_local_name(): other_image})

    with pytest.raises(GcpBatchRefused, match="platform image") as excinfo:
        await h.launch(spec)
    assert h.batch.requests == []
    assert sidecar_local_name() in str(excinfo.value)


@pytest.mark.usefixtures("provenance_contract")
async def test_sandbox_images_may_not_alias_the_platform_sidecar(
    tmp_path: Path,
) -> None:
    """A Docker alias of the sidecar's reserved name (`library/` or
    `docker.io/library/` prefix) must not evade the collision guard."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
    h = Harness(tmp_path, settings=batch_settings(egress_sidecar_image=sidecar))
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    other_image = "us-east1-docker.pkg.dev/proj/ge/other-image@sha256:" + "b" * 64
    alias = "library/" + sidecar_local_name()
    spec = h.spec(images={alias: other_image})

    with pytest.raises(GcpBatchRefused, match="platform image") as excinfo:
        await h.launch(spec)
    assert h.batch.requests == []
    assert alias in str(excinfo.value)


@pytest.mark.usefixtures("provenance_contract")
async def test_sandbox_images_may_not_claim_the_sidecar_name_when_unstaged(
    tmp_path: Path,
) -> None:
    """With no `egress_sidecar_image` configured, `_platform_images` reserves
    nothing on its own; the sidecar's local name must still be refused."""
    from ge_core.gcp_batch.egress import sidecar_local_name

    h = Harness(tmp_path, settings=batch_settings())
    h.images = ProvenanceImages(h.settings, "sha256:" + "e" * 64)
    other_image = "us-east1-docker.pkg.dev/proj/ge/other-image@sha256:" + "b" * 64
    spec = h.spec(images={sidecar_local_name(): other_image})

    with pytest.raises(GcpBatchRefused, match="platform image") as excinfo:
        await h.launch(spec)
    assert h.batch.requests == []
    assert sidecar_local_name() in str(excinfo.value)


@pytest.mark.parametrize("missing", [False, True])
async def test_an_unresolved_sidecar_tag_refuses_the_submit(
    tmp_path: Path, missing: bool
) -> None:
    """Without the staged sidecar Harbor would build it from Docker Hub on the
    VM; a tag the registry will not resolve refuses the launch instead."""
    from ge_core.gcp_batch.registry import ImageMissingError, ImageResolveError

    class Refusing:
        """A sidecar lookup fails with a classified registry response."""

        async def digest_for(self, reference: str) -> str:
            """Raise the missing or inaccessible manifest response."""
            fault = ImageMissingError if missing else ImageResolveError
            raise fault(f"{reference}: registry answered 404" if missing else "403")

    h = Harness(
        tmp_path,
        settings=batch_settings(
            egress_sidecar_image="us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
        ),
    )
    h.images = Refusing()
    with pytest.raises(GcpBatchRefused, match="egress sidecar image"):
        await h.launch(h.spec())
    assert h.batch.requests == []


async def test_a_bare_valueerror_from_split_reference_still_launches_by_tag(
    tmp_path: Path,
) -> None:
    """`split_reference` raises a plain `ValueError` (not `ImageResolveError`)
    for a malformed reference; that must degrade to the tag too."""

    class Malformed:
        async def digest_for(self, reference: str) -> str:
            raise ValueError(f"reference {reference!r} has no tag")

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = Malformed()  # type: ignore[assignment]
    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.RUNNING
    [request] = h.batch.requests
    assert request.image == tag


async def test_a_bare_valueerror_from_the_sidecar_lookup_refuses_the_submit(
    tmp_path: Path,
) -> None:
    """A plain `ValueError` resolving the sidecar image must still end in
    `GcpBatchRefused`, not escape `submit` uncaught."""

    class Malformed:
        async def digest_for(self, reference: str) -> str:
            raise ValueError(f"reference {reference!r} has no tag")

    h = Harness(
        tmp_path,
        settings=batch_settings(
            egress_sidecar_image="us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar:main"
        ),
    )
    h.images = Malformed()
    with pytest.raises(GcpBatchRefused, match="egress sidecar image"):
        await h.launch(h.spec())
    assert h.batch.requests == []


def test_regrade_reference_parses_an_algorithm_prefixed_digest() -> None:
    """Production references are `cas:sha256:<hex>:<job_id>`; splitting at the
    first colon misread them and sent every regrade down the agent path (PR 244)."""
    from ge_core.adapters.gcp_batch_runner import _foreign_regrade_reference

    job_id = uuid4()
    reference = _foreign_regrade_reference(
        {"source_jobs": [{"type": "cas", "path": f"cas:sha256:{'c' * 64}:{job_id}"}]}
    )
    assert reference is not None
    assert reference.source_output_digest == f"sha256:{'c' * 64}"
    assert reference.source_job_id == job_id


def test_regrade_reference_ignores_malformed_source_jobs() -> None:
    """A string, mapping, or non-mapping entry must reach Harbor's validation,
    not raise AttributeError at submit (PR 244)."""
    from ge_core.adapters.gcp_batch_runner import _foreign_regrade_reference

    assert _foreign_regrade_reference({"source_jobs": "cas:abc:def"}) is None
    assert _foreign_regrade_reference({"source_jobs": {"path": "cas:a:b"}}) is None
    assert _foreign_regrade_reference({"source_jobs": ["cas:a:b", 7, None]}) is None
    assert (
        _foreign_regrade_reference({"source_jobs": [{"path": "cas:onlydigest"}]})
        is None
    )


async def test_an_unresolved_tag_skips_the_contract_check_and_launches_the_tag(
    tmp_path: Path,
) -> None:
    """CodeRabbit (PR 252): when the tag lookup fails the launch uses the tag,
    so labels must not be checked against a digest Batch will not run."""
    from ge_core.gcp_batch.registry import ImageResolveError

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))

    class LookupFails(FakeImages):
        async def digest_for(self, reference: str) -> str:
            self.asked.append(reference)
            raise ImageResolveError("registry answered 403")

        async def labels_for(self, reference: str) -> dict[str, str]:
            raise AssertionError(f"labels checked for unresolved {reference}")

    h.images = LookupFails("sha256:" + "e" * 64)
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.status is RunStatus.RUNNING
    [request] = h.batch.requests
    assert request.image == tag


@pytest.mark.usefixtures("provenance_contract")
async def test_a_digest_pinned_runner_image_hint_describes_automatic_preparation(
    tmp_path: Path,
) -> None:
    """A pinned reference can prepare a replacement without an environment edit."""
    pinned = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    h = Harness(tmp_path, settings=batch_settings(runner_image=pinned))
    h.images = ProvenanceImages(
        h.settings, "sha256:" + "e" * 64, labels={REQUIREMENTS_LABEL: "0" * 16}
    )

    with pytest.raises(
        GcpBatchRefused, match="runner_image_behind_contract"
    ) as excinfo:
        await h.runner.submit(h.spec())

    assert "a compatible runner image is required" in str(excinfo.value)


async def test_runner_inspection_surfaces_a_behind_contract_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233c: a differing toolchain is returned by the fresh public inspection."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages(
        "sha256:" + "e" * 64,
        labels=image_labels(IMAGE_PIN),
    )

    reason, digest = await _inspect_reason(h.runner)

    assert reason is not None
    assert digest is None
    assert "runner_image_behind_contract" in reason
    assert contract_for(IMAGE_PIN) in reason
    assert contract_for(WORKER_PIN) in reason


async def test_runner_inspection_returns_the_verified_matching_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(SAME_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages(
        "sha256:" + "e" * 64,
        labels=image_labels(SAME_PIN),
    )

    reason, digest = await _inspect_reason(h.runner)
    assert reason is None
    assert digest == tag.rsplit(":", 1)[0] + "@sha256:" + "e" * 64


async def test_a_contract_mismatch_is_both_the_readiness_reason_and_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness and launch read the same verdict: no lane shows ready while
    its launches would be refused."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages("sha256:" + "e" * 64, labels=image_labels(IMAGE_PIN))

    reason, digest = await _inspect_reason(h.runner)

    assert reason is not None
    assert digest is None
    assert reason.startswith("runner_image_behind_contract:")
    with pytest.raises(GcpBatchRefused, match="runner_image_behind_contract"):
        await h.runner.submit(h.spec())


async def test_each_runner_inspection_reads_fresh_registry_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Separate inspections receive the registry's current digest and labels."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))

    class CountingImages(FreshFakeImages):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.fresh_reads = 0
            self.metadata_reads = 0

        async def fresh_digest_for(self, reference: str) -> str:
            self.fresh_reads += 1
            return await super().fresh_digest_for(reference)

        async def metadata_for(self, reference: str) -> ImageMetadata:
            self.metadata_reads += 1
            return await super().metadata_for(reference)

    h.images = CountingImages(
        "sha256:" + "e" * 64,
        labels=image_labels(WORKER_PIN),
    )

    first_reason, first_digest = await _inspect_reason(h.runner)
    second_reason, second_digest = await _inspect_reason(h.runner)
    assert first_reason is None and second_reason is None
    expected_first = tag.rsplit(":", 1)[0] + "@sha256:" + "e" * 64
    assert first_digest == second_digest == expected_first
    assert h.images.asked == [tag, tag]
    assert h.images.fresh_reads == 2
    assert h.images.metadata_reads == 2

    h.images.digest = "sha256:" + "f" * 64
    third_reason, third_digest = await _inspect_reason(h.runner)
    assert third_reason is None
    assert third_digest == tag.rsplit(":", 1)[0] + "@sha256:" + "f" * 64
    assert h.images.asked == [tag, tag, tag]
    assert h.images.fresh_reads == 3
    assert h.images.metadata_reads == 3


async def test_runner_inspection_observes_a_rotated_tag_on_the_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every inspection returns the current tag resolution without cached state."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages("sha256:" + "a" * 64, labels=image_labels(IMAGE_PIN))
    stale_reason, stale_digest = await _inspect_reason(h.runner)
    assert stale_reason is not None and "runner_image_behind_contract" in stale_reason
    assert stale_digest is None
    h.images.digest = "sha256:" + "b" * 64
    h.images.labels = image_labels(WORKER_PIN)
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None
    assert stale_digest is None
    assert digest == tag.rsplit(":", 1)[0] + "@sha256:" + "b" * 64


async def test_runner_inspection_rejects_a_repointed_ready_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later inspection sees a stale image replacing the previously ready tag."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages("sha256:" + "a" * 64, labels=image_labels(WORKER_PIN))
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest is not None
    assert digest == tag.rsplit(":", 1)[0] + "@sha256:" + "a" * 64
    h.images.digest = "sha256:" + "b" * 64
    h.images.labels = image_labels(IMAGE_PIN)
    reason, digest = await _inspect_reason(h.runner)
    assert reason is not None and "runner_image_behind_contract" in reason
    assert digest is None


async def test_runner_inspection_recalculates_contract_for_a_new_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new digest gets its own contract result, not the prior digest's reason."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages(
        "sha256:" + "a" * 64,
        labels=image_labels(IMAGE_PIN),
    )
    reason, digest_a = await _inspect_reason(h.runner)
    assert reason is not None

    h.images.digest = "sha256:" + "b" * 64
    h.images.labels = image_labels(WORKER_PIN)

    reason, digest_b = await _inspect_reason(h.runner)
    assert reason is None
    assert digest_b == tag.rsplit(":", 1)[0] + "@sha256:" + "b" * 64


async def test_an_unknown_worker_or_image_contract_logs_once_at_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """233c: an unknown worker contract means no reason, but the deployed-wheel
    case is visible in the log -- INFO only, never a WARNING."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages(
        "sha256:" + "e" * 64,
        labels=image_labels(IMAGE_PIN),
    )

    expected = tag.rsplit(":", 1)[0] + "@sha256:" + "e" * 64
    with caplog.at_level("INFO"):
        assert await h.runner._runner_image() == expected
        assert await h.runner._runner_image() == expected
    info_lines = [
        r
        for r in caplog.records
        if r.levelname == "INFO" and "contract not compared" in r.message
    ]
    assert len(info_lines) == 1
    assert "worker unknown" in info_lines[0].message
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_a_registry_failure_after_a_mismatch_returns_a_fresh_probe_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable current tag is reported without carrying a prior mismatch."""
    from ge_core.gcp_batch.registry import ImageResolveError

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(WORKER_PIN),
    )

    class FlakyImages(FreshFakeImages):
        def __init__(self, digest: str) -> None:
            super().__init__(digest)
            self.fail_resolve = False

        async def fresh_digest_for(self, reference: str) -> str:
            if self.fail_resolve:
                raise ImageResolveError("registry unreachable")
            return await super().fresh_digest_for(reference)

        async def digest_for(self, reference: str) -> str:
            if self.fail_resolve:
                raise ImageResolveError("registry unreachable")
            return await super().digest_for(reference)

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FlakyImages("sha256:" + "e" * 64)
    h.images.labels = image_labels(IMAGE_PIN)

    first, _ = await _inspect_reason(h.runner)
    assert first is not None  # a real mismatch was recorded

    h.images.fail_resolve = True

    second, digest = await _inspect_reason(h.runner)
    assert second is not None and second.startswith("gcpbatch_probe_failed:")
    assert digest is None


async def test_a_probe_setup_failure_surfaces_as_a_readiness_reason_not_a_crash(
    tmp_path: Path,
) -> None:
    """Codex review round 1 finding 2: a broken worker credential/secret must
    not 500 the whole readiness endpoint -- it becomes a named reason."""
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))

    async def broken_clients_factory() -> GcpBatchClients:
        raise ValueError("worker credential secret is malformed JSON")

    h.runner._clients_factory = broken_clients_factory

    reason, digest = await _inspect_reason(h.runner)

    assert reason is not None
    assert digest is None
    assert reason.startswith("gcpbatch_probe_failed: ValueError")
    assert "malformed JSON" in reason


async def test_two_concurrent_terminal_polls_both_succeed_without_error(
    tmp_path: Path,
) -> None:
    """Two pollers of one finished job (2026-09-14: a second worker process) both
    see it succeed; neither writes anything on this host (SN-U11)."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent_name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent_name, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert _typed(handle).phase is BatchPhase.GRADER
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    first, second = await asyncio.gather(
        h.runner.status(handle), h.runner.status(handle)
    )

    assert (first.status, second.status) == (RunStatus.SUCCEEDED, RunStatus.SUCCEEDED)
    assert first.error is None and second.error is None
    assert (await h.runner.collect(first))["phase"] == "grader"
    assert not h.runner.job_dir(spec.job_id).exists()


async def test_two_concurrent_terminal_polls_of_a_regrade_keep_the_source_layout(
    tmp_path: Path,
) -> None:
    """PR 386 review: a regrade's agent archive is keyed by its source job, and
    the phase tree ingest reads keeps that layout."""
    h = Harness(tmp_path)
    source_job_id = uuid4()
    retained = await h.ship_done(source_job_id, BatchPhase.AGENT)
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": (
                            f"{TASK_PATH_SCHEME}{retained.output_digest}:{source_job_id}"
                        ),
                    }
                ],
            }
        }
    )
    handle = await h.launch(spec)
    assert _typed(handle).phase is BatchPhase.GRADER
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    first, second = await asyncio.gather(
        h.runner.status(handle), h.runner.status(handle)
    )

    assert (first.status, second.status) == (RunStatus.SUCCEEDED, RunStatus.SUCCEEDED)
    assert first.error is None and second.error is None
    output = await h.runner.phase_tree(first)
    agent = (
        output.tree.root
        / str(spec.job_id)
        / "agent"
        / "jobs"
        / str(source_job_id)
        / "result.json"
    )
    assert json.loads(agent.read_text())["phase"] == "agent"


async def test_a_launch_names_its_boot_disk_and_the_default_is_fifty(
    tmp_path: Path,
) -> None:
    """Ticket 415: `disk_gb` in the sandbox kwargs sizes the VM boot disk and is
    kept on the handle; absent, the settings default (50 GB, not 100) applies."""
    sized = Harness(tmp_path / "sized")
    handle = await sized.launch(sized.spec(disk_gb="80"))
    assert sized.batch.requests[0].boot_disk_gb == 80
    assert _typed(handle).boot_disk_gb == 80

    plain = Harness(tmp_path / "plain")
    assert plain.settings.boot_disk_gb == 50
    await plain.launch(plain.spec())
    assert plain.batch.requests[0].boot_disk_gb == 50


def test_preflight_caps_a_launch_named_boot_disk_at_the_estate_maximum() -> None:
    """Codex (PR 392): the schema's 2000 GB is shape; the estate cap
    (`boot_disk_gb_max`, 500) refuses a larger disk at submit, and a malformed
    value never reaches Batch."""
    kwargs = {"project_id": PROJECT, "region": REGION}
    cas = CasLocation(bucket="b", project=PROJECT)
    assert (
        preflight_reasons(
            batch_settings(),
            task_cas=cas,
            environment_kwargs={**kwargs, "disk_gb": 400},
        )
        == []
    )
    over = preflight_reasons(
        batch_settings(), task_cas=cas, environment_kwargs={**kwargs, "disk_gb": 800}
    )
    assert any("exceeds the estate cap 500 GB" in r for r in over)
    bad = preflight_reasons(
        batch_settings(), task_cas=cas, environment_kwargs={**kwargs, "disk_gb": "big"}
    )
    assert any("not a whole number" in r for r in bad)


async def test_a_finished_job_keeps_nothing_on_the_worker(
    tmp_path: Path,
) -> None:
    """445 S4, then SN-U11: 61 GB of extracted trees had piled up; the bucket is
    the record, and a full two-phase run now writes nothing on this host."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED

    assert await h.runner.collect(handle)  # the bucket answers
    assert not h.runner.job_dir(spec.job_id).exists()
    assert spec.job_id in h.handles.rows  # SN-U10: the handle is a row


async def test_a_replica_adopts_a_submit_that_crashed_before_the_worker_committed(
    tmp_path: Path,
) -> None:
    """SN-U10: the handle written before the provider call is a shared row, so a
    worker on another host adopts the job without `external_ref` ever committed."""
    h = Harness(tmp_path)
    spec = h.spec()
    await h.launch(spec)  # Deciding, then the agent job is created
    replica = GcpBatchRunner(
        tmp_path / "another-host-runs",
        settings=h.settings,
        task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
        clients=h._clients,
        handles=h.handles,
        clock=lambda: h.now,
    )

    adopted = await replica.read_handle(spec.job_id)

    assert adopted is not None and adopted.external_ref is not None
    assert _typed(adopted).agent.job_name == h.job_name(spec.job_id, BatchPhase.AGENT)
    handle = await replica.status(RunHandle(job_id=spec.job_id))
    assert handle.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1  # adopted, never created twice
    # Read and polled from the row alone: the replica's work dir was never made.
    assert not (tmp_path / "another-host-runs").exists()


async def test_a_handle_file_on_the_worker_disk_is_never_read(
    tmp_path: Path,
) -> None:
    """The row is the only handle: a `handle.json` a worker from before the row
    existed left on disk reads as no handle, the same answer as an empty work dir."""
    h = Harness(tmp_path)
    spec = h.spec()
    await h.launch(spec)
    raw = h.handles.rows.pop(spec.job_id)
    left_on_disk = h.runner.job_dir(spec.job_id) / "handle.json"
    left_on_disk.parent.mkdir(parents=True, exist_ok=True)
    left_on_disk.write_text(raw)

    assert await h.runner.read_typed_handle(spec.job_id) is None
    assert await h.runner.read_handle(spec.job_id) is None
    assert spec.job_id not in h.handles.rows
    assert left_on_disk.read_text() == raw


async def test_collect_on_another_worker_recovers_from_the_durable_handle(
    tmp_path: Path,
) -> None:
    """Review C1 (445): recovery lands on whichever replica claims the row, which
    never held `handle.json`; `external_ref` is the handle, as `status` reads it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.external_ref is not None

    replica = GcpBatchRunner(
        tmp_path / "another-worker-runs",
        settings=h.settings,
        handles=MemoryHandleStore(),  # no row: only the claimed external_ref
        task_cas=CasLocation(bucket="proj-cas", project=PROJECT),
        clients=h._clients,
        n_concurrent_trials=2,
        clock=lambda: h.now,
    )
    # What the worker's terminalization lane builds from the database row.
    claimed = RunHandle(
        job_id=spec.job_id,
        status=RunStatus.RUNNING,
        external_ref=handle.external_ref,
        output_dir=replica._output_dir(_typed(handle)),
    )

    result = await replica.collect(claimed)

    assert isinstance(result, dict) and result
    assert not replica.job_dir(spec.job_id).exists()


@pytest.mark.usefixtures("provenance_contract")
async def test_every_phase_ships_the_workers_own_code_to_the_shared_cas(
    tmp_path: Path,
) -> None:
    """The VM installs the launching worker's wheels, so a code change never
    needs a new runner image; both phases name the same bytes in the CAS (U9)."""
    h = Harness(tmp_path)
    h.images = FakeImages("sha256:" + "e" * 64)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)

    agent, grader = h.batch.requests
    for request in (agent, grader):
        assert request.plain_env[CODE_STORE_ENV] == "gs://proj-cas"
        assert request.plain_env[CODE_WHEELS_ENV] == (
            f"{CODE_WHEEL_NAME}={h.wheel.digest}"
        )
    assert await h.tree_cas.get_bytes(h.wheel.digest) == h.wheel.path.read_bytes()


@pytest.mark.usefixtures("provenance_contract")
async def test_a_wheel_already_in_the_store_is_not_uploaded_again(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.images = FakeImages("sha256:" + "e" * 64)
    puts: list[str] = []
    put_file = h.tree_cas.put_file

    async def counting_put(source: Path, **kwargs: object):
        puts.append(str(source))
        return await put_file(source, **kwargs)  # type: ignore[arg-type]

    h.tree_cas.put_file = counting_put  # type: ignore[method-assign]
    await h.launch(h.spec())
    await h.launch(h.spec())

    assert puts == [str(h.wheel.path)]
    assert len(h.batch.requests) == 2


@pytest.mark.usefixtures("provenance_contract")
async def test_a_worker_that_cannot_build_its_code_fails_the_phase(
    tmp_path: Path,
) -> None:
    """Launching without the wheels would run whatever the image happens to
    hold; the phase fails, non-retryable, before any Batch job exists."""
    h = Harness(tmp_path)
    h.images = FakeImages("sha256:" + "e" * 64)

    def unavailable() -> tuple[CodeWheel, ...]:
        raise CodeBundleUnavailable("this worker is not running from a checkout")

    h.runner._code = RunnerCode(unavailable)
    handle = await h.launch(h.spec())

    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "runner_code_unavailable"
    assert handle.failure_retryable is False
    assert handle.error is not None and "not running from a checkout" in handle.error
    assert h.batch.requests == []


# --- one pass per poll, stock-out reports, insert failures (2026-09-28) ------

N2, C2D = "n2-standard-4", "c2d-standard-4"
#: The first three candidates of production's GE_GCPBATCH__PLACEMENTS.
PRODUCTION_THREE = [
    {
        "region": "us-east1",
        "zones": ["us-east1-b", "us-east1-c", "us-east1-d"],
        "subnetwork": "ge-batch-subnet",
        "machine_types": [N2, C2D],
    },
    {
        "region": "us-east4",
        "zones": ["us-east4-a", "us-east4-b", "us-east4-c"],
        "subnetwork": "ge-batch-subnet-us-east4",
        "machine_types": [N2, C2D],
    },
    {
        "region": "us-central1",
        "zones": ["us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"],
        "subnetwork": "ge-batch-subnet-us-central1",
        "machine_types": [N2, C2D],
    },
]
CENTRAL_ZONES = PRODUCTION_THREE[2]["zones"]


def _production_three(tmp_path: Path, available: set[tuple[str, str]]) -> Harness:
    """Reserving like production, with a probe costing the audited ~17 s."""
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True,
            machine_type=N2,
            fallback_machine_type=C2D,
            placements=PRODUCTION_THREE,
        ),
    )
    h.reservations = FakeReservations(available)  # type: ignore[attr-defined]
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]

    def tick() -> None:
        h.now += timedelta(seconds=17)

    h.reservations.tick = tick  # type: ignore[attr-defined]
    return h


def _inserts(h: Harness) -> list[tuple[str, str]]:
    return [(zone, shape) for _, zone, shape in h.reservations.attempts]  # type: ignore[attr-defined]


async def test_a_reshape_answer_does_not_restart_the_zone_cycle(
    tmp_path: Path,
) -> None:
    """The live loop: at c2d@a the group answered its n2 shape, and the rebuilt
    queue restarted n2@a,b,c,f until the budget ran out (107 inserts)."""
    h = _production_three(tmp_path, set())
    obs = RecordingObserver()
    obs.started_answer = SettledPlacement(2, N2)
    handle = await h.launch(
        h.spec(placement_candidate_index=2, machine_type=N2), observer=obs
    )
    assert _inserts(h) == [(zone, N2) for zone in CENTRAL_ZONES]
    assert obs.ended()[-1] == ("ended", 2, 0, "stalled", "ZONE_RESOURCE_POOL_EXHAUSTED")
    assert handle.failure_reason == "placement_no_capacity"


async def test_one_pass_then_the_runner_follows_a_backward_rerank(
    tmp_path: Path,
) -> None:
    h = _production_three(tmp_path, {("us-east1-b", N2)})
    obs = RecordingObserver()
    obs.answer = SettledPlacement(0, N2)  # the re-ranked candidate-left answer
    handle = await h.launch(
        h.spec(placement_candidate_index=2, machine_type=N2), observer=obs
    )
    assert _inserts(h) == [
        *((zone, shape) for shape in (N2, C2D) for zone in CENTRAL_ZONES),
        ("us-east1-b", N2),
    ]
    [request] = h.batch.requests
    assert (request.region, request.zone) == ("us-east1", "us-east1-b")
    assert handle.status is RunStatus.RUNNING


async def test_a_follow_to_a_candidate_that_gained_room_mid_poll_relists_it(
    tmp_path: Path,
) -> None:
    """us-east1 had no n2 room when the poll listed positions; the re-rank that sends
    the group back there must re-list it rather than refuse the job (review, P2)."""
    h = _production_three(tmp_path, {("us-east1-b", N2)})
    capacity = h.capacity
    assert capacity is not None
    reads = {"us-east1": 0}
    quotas = capacity.region_quotas

    async def region_quotas(region: str) -> dict[str, tuple[float, float]]:
        answer = await quotas(region)
        if region == "us-east1":
            reads[region] += 1
            if reads[region] == 1:
                answer["N2_CPUS"] = (0.0, 0.0)
        return answer

    capacity.region_quotas = region_quotas  # type: ignore[method-assign]
    obs = RecordingObserver()
    obs.answer = SettledPlacement(0, N2)
    handle = await h.launch(
        h.spec(placement_candidate_index=2, machine_type=N2), observer=obs
    )
    assert _inserts(h)[-1] == ("us-east1-b", N2)
    assert handle.status is RunStatus.RUNNING and handle.failure_reason is None


async def test_a_zero_wave_with_quota_back_since_the_sweep_waits_instead_of_refusing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A job told zero wave tried no position, so its own read finding room since
    the group's sweep means wait for the next poll, never a no-capacity refusal."""
    h = _production_three(tmp_path, {("us-east1-b", N2)})
    obs = RecordingObserver()
    # The `_persist_waiting` shape the observer writes on a global exhaustion.
    obs.zero_wave_answer = SettledPlacement(
        0,
        N2,
        {
            "metric": "CPUS_ALL_REGIONS",
            "headroom": 0.0,
            "limit": 256.0,
            "wave_size": 0,
            "group_size": 92,
        },
    )
    with caplog.at_level("WARNING"):
        handle = await h.launch(h.spec(machine_type=N2), observer=obs)
    assert h.batch.requests == [] and _inserts(h) == []
    assert handle.status is RunStatus.RUNNING and handle.failure_reason is None
    # The wait names its real cause, not a failed read (review residual risk).
    assert any("capacity returned since" in r.message for r in caplog.records)


async def test_stockout_and_held_reports_carry_zone_and_machine_type(
    tmp_path: Path,
) -> None:
    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})
    obs = RecordingObserver()
    await h.launch(h.spec(), observer=obs)
    ended = [e[3] for e in obs.ended()]
    assert list(zip(ended, obs.ended_where, strict=True)) == [
        ("stockout", ("us-east1-b", "e2-standard-4")),
        ("held", ("us-east1-c", "e2-standard-4")),
    ]


async def test_a_grader_keeps_its_hold_when_the_agent_group_waits_on_a_zero_wave(
    tmp_path: Path,
) -> None:
    """The grader never decides placement, so the agent group's zero-wave marker
    (the `_persist_waiting` shape) must not make it drop a hold it already has."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    obs = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=obs)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    obs.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {
            "metric": "CPUS",
            "headroom": 0.0,
            "limit": 0.0,
            "wave_size": 0,
            "group_size": 6,
        },
    )
    handle = await h.runner.status(handle, observer=obs)
    assert handle.status is RunStatus.RUNNING and handle.failure_reason is None
    grader = _typed(handle).grader
    assert grader is not None and grader.reservation_state == "held"
    assert h.batch.requests[-1].reservation == grader.reservation


#: The worker log's text for these failed inserts (2026-09-28, lines 426, 4856).
QUOTA_EXCEEDED = (
    "FORBIDDEN QUOTA_EXCEEDED: Quota 'CPUS_ALL_REGIONS' exceeded.  "
    "Limit: 128.0 globally."
)
INTERNAL_ERROR = (
    "SERVICE UNAVAILABLE INTERNAL_ERROR: Internal error. Please try again or "
    "contact Google Support. (Code: 'Internal error')"
)


async def test_a_global_quota_exceeded_insert_waits_instead_of_crashing_the_poll(
    tmp_path: Path,
) -> None:
    from google.api_core.exceptions import Forbidden

    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})
    error = Forbidden(QUOTA_EXCEEDED)
    assert str(error) == (
        "403 FORBIDDEN QUOTA_EXCEEDED: Quota 'CPUS_ALL_REGIONS' exceeded.  "
        "Limit: 128.0 globally."
    )
    h.reservations.errors[("us-east1-b", "e2-standard-4")] = error  # type: ignore[attr-defined]
    handle = await h.launch(h.spec())
    assert handle.status is RunStatus.RUNNING and handle.failure_reason is None
    assert h.batch.requests == []
    assert len(h.reservations.attempts) == 1  # type: ignore[attr-defined]


async def test_an_internal_error_insert_waits_for_the_next_poll(
    tmp_path: Path,
) -> None:
    from google.api_core.exceptions import ServiceUnavailable

    h = _reserving(tmp_path, {("us-east1-c", "e2-standard-4")})
    error = ServiceUnavailable(INTERNAL_ERROR)
    assert str(error).startswith("503 SERVICE UNAVAILABLE INTERNAL_ERROR:")
    h.reservations.errors[("us-east1-b", "e2-standard-4")] = error  # type: ignore[attr-defined]
    handle = await h.launch(h.spec())
    assert handle.status is RunStatus.RUNNING and handle.failure_reason is None
    assert h.batch.requests == []
    # No second insert this poll: the failed one may still create its name.
    assert len(h.reservations.attempts) == 1  # type: ignore[attr-defined]


async def test_a_reservation_delete_timeout_leaves_the_release_for_a_later_poll(
    tmp_path: Path,
) -> None:
    """`op.result(timeout=120)` on a slow delete (worker log 2026-09-28 line
    20399): the delete keeps running server-side, so the poll carries on."""
    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.launch(spec)
    agent_hold = _typed(handle).agent.reservation
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.reservations.release_errors.append(  # type: ignore[attr-defined]
        TimeoutError(
            "Operation did not complete within the designated timeout of 120 seconds."
        )
    )
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert handle.status is RunStatus.RUNNING
    assert typed.grader is not None and typed.grader.reservation_state == "held"
    # Still named, so the terminal release (or reconcile) deletes it again.
    assert typed.agent.reservation == agent_hold


async def test_a_failed_batch_phase_is_recorded_under_its_own_stage(
    tmp_path: Path,
) -> None:
    """2026-09-30: grader VMs that exited 2 were recorded as agent failures, so
    retry reran nine finished agents instead of regrading their retained output."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    assert _typed(handle).phase is BatchPhase.GRADER

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), FAILED)
    current = await h.runner.status(handle)

    assert current.status is RunStatus.FAILED
    assert current.error is not None and "batch grader job failed" in current.error
    assert (current.failure_stage, current.failure_reason) == (
        "grader",
        "batch_job_failed",
    )

    h2 = Harness(tmp_path / "agent")
    spec2 = h2.spec()
    handle2 = await h2.launch(spec2)
    h2.batch.set_state(h2.job_name(spec2.job_id, BatchPhase.AGENT), FAILED)
    agent = await h2.runner.status(handle2)
    assert (agent.failure_stage, agent.failure_reason) == ("agent", "batch_job_failed")


@pytest.mark.usefixtures("provenance_contract")
async def test_inspection_refuses_an_image_that_starts_another_providers_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-09-30: batch-runner:main was retagged to an awsbatch build; its graders
    exited 2 in argparse after the agent had run, 15 jobs lost."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages("sha256:" + "e" * 64)
    h.images.entrypoint = [
        "python",
        "/opt/ge/runner_bootstrap.py",
        "ge_core.aws_batch.runner",
    ]

    reason, digest = await _inspect_reason(h.runner)

    assert reason is not None and reason.startswith("runner_image_wrong_provider:")
    assert digest is None
    assert "ge_core.aws_batch.runner" in reason
    with pytest.raises(GcpBatchRefused, match="runner_image_wrong_provider"):
        await h.runner.submit(h.spec())


async def test_the_gcp_runner_image_passes_the_provider_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default fake image starts the gcpbatch target's runner and passes."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(SAME_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    h.images = FreshFakeImages("sha256:" + "e" * 64, labels=image_labels(SAME_PIN))

    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest is not None


@pytest.mark.parametrize(
    "image_module", ["ge_core.fixture.runner", "ge_core.gcp_batch.runner"]
)
async def test_the_gcp_provider_guard_tracks_the_registered_runner_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, image_module: str
) -> None:
    """An updated lane module accepts its image and refuses the former module."""
    from ge_core import runner_images
    from ge_core.config import RunnerEnvironment
    from ge_core.lanes import LANES

    original_namespace = vars(runner_images).copy()
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(SAME_PIN),
    )
    with monkeypatch.context() as registry:
        registry.setitem(
            LANES,
            RunnerEnvironment.GCPBATCH,
            replace(
                LANES[RunnerEnvironment.GCPBATCH],
                runner_module="ge_core.fixture.runner",
            ),
        )
        importlib.reload(runner_images)
        try:
            h = Harness(tmp_path)
            h.images = FreshFakeImages(
                "sha256:" + "e" * 64, labels=image_labels(SAME_PIN)
            )
            h.images.entrypoint = [
                "python",
                "/opt/ge/runner_bootstrap.py",
                image_module,
            ]
            reason, digest = await _inspect_reason(h.runner)
            if image_module == "ge_core.fixture.runner":
                assert reason is None and digest is not None
            else:
                assert reason is not None and reason.startswith(
                    "runner_image_wrong_provider:"
                )
                assert digest is None
                assert "ge_core.fixture.runner" in reason
                with pytest.raises(
                    GcpBatchRefused, match="runner_image_wrong_provider"
                ):
                    await h.runner.submit(h.spec())
        finally:
            registry.undo()
            vars(runner_images).clear()
            vars(runner_images).update(original_namespace)


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("fault", ["missing", "transport"])
@pytest.mark.usefixtures("provenance_contract")
async def test_the_gcp_metadata_read_keeps_its_fault_policy(
    tmp_path: Path, refresh: bool, fault: str
) -> None:
    """Ordinarily a missing image has no labels and a transport fault is unchecked;
    fresh probes raise both, to hold or to repair."""
    from ge_core.gcp_batch.registry import ImageMissingError, ImageResolveError

    error = ImageMissingError if fault == "missing" else ImageResolveError

    class UnreadableImages(FakeImages):
        """A pinned image whose one config read fails."""

        async def metadata_for(self, reference: str) -> ImageMetadata:
            """Model a deleted manifest or a registry transport fault."""
            raise error(f"{reference}: {fault}")

    h = Harness(tmp_path)
    h.images = UnreadableImages("sha256:" + "e" * 64)
    if refresh:
        with pytest.raises(error, match=fault):
            await h.runner._check_source_commit(IMAGE_PIN, IMAGE_PIN, refresh=True)
        return
    reason = await h.runner._check_source_commit(IMAGE_PIN, IMAGE_PIN)
    if fault == "missing":
        assert reason is not None
        assert reason.startswith("runner_image_behind_contract:")
    else:
        assert reason is None


def test_the_gcpbatch_target_starts_the_module_the_launch_checks() -> None:
    """The lane registry names the Dockerfile's gcpbatch ENTRYPOINT module."""
    from ge_core.runner_images import expected_entrypoint

    dockerfile = Path(__file__).resolve().parents[3] / "images/batch-runner/Dockerfile"
    target = dockerfile.read_text().split("FROM toolchain AS gcpbatch", 1)[1]
    entrypoint = target.split("ENTRYPOINT", 1)[1].splitlines()[0]
    assert f'"{expected_entrypoint("gcpbatch")[-1]}"' in entrypoint


async def test_a_gone_sidecar_pin_names_the_sidecar_setting(tmp_path: Path) -> None:
    """Codex PR 616: the runner is healthy here, so the refusal must point at
    `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE`, the one setting that can unblock it."""
    from ge_core.gcp_batch.registry import ImageNotFound

    sidecar = "us-east1-docker.pkg.dev/proj/ge/harbor-egress-sidecar@sha256:" + "c" * 64

    class GoneSidecar(FakeImages):
        async def confirm(self, reference: str) -> None:
            if reference == sidecar:
                raise ImageNotFound(f"{reference}: registry answered 404")

    h = Harness(tmp_path, settings=batch_settings(egress_sidecar_image=sidecar))
    h.images = GoneSidecar("sha256:" + "e" * 64)

    with pytest.raises(GcpBatchRefused) as refused:
        await h.runner._platform_images()
    assert "GE_GCPBATCH__EGRESS_SIDECAR_IMAGE" in str(refused.value)
    assert "GE_GCPBATCH__RUNNER_IMAGE" not in str(refused.value)


async def test_ingest_recognises_the_tree_the_runner_itself_materialised(
    tmp_path: Path,
) -> None:
    """Review (layer 4): with the handle a row, `batch_job_dir` must still see the
    runner's own tree as a batch job, or ingest loses its evidence."""
    from ge_core.harbor.batch_evidence import batch_job_dir, read_batch_handle

    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED

    job_dir = batch_job_dir(await h.runner.phase_tree(handle))

    assert job_dir is not None
    recorded = read_batch_handle(job_dir)
    assert recorded is not None and recorded.job_id == spec.job_id


@pytest.mark.parametrize("published", [True, False])
@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.usefixtures("provenance_contract")
async def test_a_missing_configured_image_adopts_a_verified_publication(
    tmp_path, published, trusted
):
    """A missing historical tag can use only the matching immutable toolchain."""
    from unittest.mock import AsyncMock

    from ge_core.gcp_batch.registry import ImageMissingError

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:old"
    repository = tag.rsplit(":", 1)[0]
    contract = "b7f4423fa649428e"
    pin = repository + "@sha256:" + "e" * 64
    published_tag = f"{repository}:toolchain-{contract}-gcpbatch"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))

    async def verify(provider, candidate_repository, candidate_contract, digest):
        """Trust only the requested publication when this case enables trust."""
        return trusted and (
            provider,
            candidate_repository,
            candidate_contract,
            digest,
        ) == ("gcpbatch", repository, contract, pin)

    verifier = AsyncMock(side_effect=verify)
    h.runner.publication_verifier = verifier

    class Publications(FreshFakeImages):
        """The old reference is gone; the contract tag may exist."""

        async def digest_for(self, reference):
            """Only a published toolchain or its immutable digest resolves."""
            if reference != published_tag or not published:
                raise ImageMissingError("manifest missing")
            return await super().digest_for(reference)

        async def confirm(self, reference):
            """Only the published immutable digest exists."""
            if reference != pin or not published:
                raise ImageMissingError("manifest missing")
            await super().confirm(reference)

        async def metadata_for(self, reference):
            """Read metadata only for the published immutable digest."""
            if reference != pin or not published:
                raise ImageMissingError("manifest missing")
            return await super().metadata_for(reference)

    h.images = Publications("sha256:" + "e" * 64)
    reason, digest = await _inspect_reason(h.runner)
    if published:
        verifier.assert_awaited_once_with("gcpbatch", repository, contract, pin)
    else:
        verifier.assert_not_awaited()
    if not published or not trusted:
        assert reason is not None and "runner_image_missing" in reason
        assert digest is None
        return
    assert reason is None
    assert digest == pin
    assert h.runner.runner_image_reference == tag


def _restart_preparation_runner(h: Harness, work_dir: Path) -> None:
    """A replacement host reads the same durable rows without its predecessor's disk."""
    previous = h.runner
    h.runner = GcpBatchRunner(
        work_dir,
        settings=h.settings,
        handles=h.handles,
        task_cas=previous._task_cas,
        clients=h._clients,
        n_concurrent_trials=previous._n_concurrent_trials,
        clock=lambda: h.now,
        code=previous._code,
    )
    assert h.runner._work_dir != previous._work_dir
    assert h.runner._handles is previous._handles


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
async def test_preparation_wait_releases_a_crashed_reserve_before_create(
    tmp_path, phase
):
    """A recovered phase releases its unrecorded reservation before an image wait."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    handle = await h.runner.submit(spec)
    if phase is BatchPhase.GRADER:
        typed = _typed(handle)
        typed.agent.output_digest = "sha256:" + "a" * 64
        typed = await h.runner._advance_to_grader(typed)
        await h.runner._write_handle(typed)
        handle = h.runner._run_handle(typed, RunStatus.RUNNING)
    name = f"{batch_job_id(spec.job_id, phase)}-res"
    h.reservations.held[name] = ("us-east1-b", "e2-standard-4")  # type: ignore[attr-defined]
    _restart_preparation_runner(h, tmp_path / "replacement-host")

    async def pending():
        """The runner publication is still being built."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.runner.status(handle)
    assert held.status is RunStatus.RUNNING
    assert _typed(held).live().runner_preparation_held_at == h.now
    assert h.batch.requests == []
    assert h.reservations.released == [name]  # type: ignore[attr-defined]
    assert h.reservations.held == {}  # type: ignore[attr-defined]


async def test_gcp_new_phase_waits_before_reserving_capacity(tmp_path):
    """A pending publication gates a new phase without requesting its VM."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())

    async def pending():
        """No verified publication has completed yet."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.runner.status(handle)
    assert held.status is RunStatus.RUNNING
    assert _typed(held).live().job_name is None
    assert h.batch.requests == []


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
async def test_preparation_pause_survives_restart_without_spending_placement_budget(
    tmp_path,
    phase,
):
    """An image wait survives restart and preserves the remaining placement budget."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())
    if phase is BatchPhase.GRADER:
        typed = _typed(handle)
        typed.agent.output_digest = "sha256:" + "a" * 64
        typed = await h.runner._advance_to_grader(typed)
        await h.runner._write_handle(typed)
        handle = h.runner._run_handle(typed, RunStatus.RUNNING)
    h.now += timedelta(seconds=20)

    async def pending():
        """The image build has not completed."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).live().job_name is None
    saved = await h.runner.read_typed_handle(handle.job_id)
    assert saved is not None
    held_at = h.now
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    restarted = h
    _restart_preparation_runner(restarted, tmp_path / "replacement-host")
    with runner_launch_preparation(pending):
        handle = await restarted.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).live().job_name is None
    saved = await restarted.runner.read_typed_handle(handle.job_id)
    assert saved is not None
    assert saved.live().runner_preparation_held_at == held_at
    launched = await restarted.runner.status(handle)
    resumed = _typed(launched)
    assert launched.status is RunStatus.RUNNING
    assert len(restarted.batch.requests) == 1
    assert resumed.live().runner_preparation_held_at is None
    restarted.now += timedelta(seconds=restarted.settings.placement_total_seconds - 21)
    assert restarted.runner._budget_expired(resumed) is False
    restarted.now += timedelta(seconds=1)
    assert restarted.runner._budget_expired(resumed) is True


async def test_a_hop_waiting_on_its_runner_image_joins_the_held_sweep(tmp_path):
    """A hop keeps the cancelled job's name, but no Batch job is left to send an event,
    so only `placement_held` brings it back."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending is not None
    h.batch.set_state(first, CANCELLED)

    async def pending():
        """The next zone's runner image is not ready to read."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert handle.status is RunStatus.RUNNING
    assert typed.live().job_name == first and typed.live().state == CANCELLED
    assert typed.advance_pending is not None and len(h.batch.requests) == 1
    assert handle.next_look_at is None
    assert handle.placement_held is True

    handle = await h.runner.status(handle)
    assert len(h.batch.requests) == 2
    assert handle.placement_held is False


async def _cancelled_placement_for_hop(tmp_path):
    """Leave a cancelled job ready to reserve a replacement in the next region."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    observer = RecordingObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    observer.current_answer = 1
    handle = await h.runner.status(handle, observer=observer)
    assert first.job_name in h.batch.cancelled
    h.batch.set_state(first.job_name, CANCELLED)
    return h, observer, handle


@pytest.mark.parametrize(
    "cancel_during_admission", [False, True], ids=["refused", "cancelled"]
)
async def test_a_stopped_replacement_releases_its_reservation(
    tmp_path, cancel_during_admission
):
    """A refusal or cancellation before create leaves no reservation to bill."""
    from ge_core.runner_images import (
        RunnerPreparationFailed,
        runner_launch_preparation,
    )

    h, observer, handle = await _cancelled_placement_for_hop(tmp_path)
    reservations = h.reservations
    first = _typed(handle).agent
    admission_entered = asyncio.Event()
    cancellation_committed = asyncio.Event()

    async def prepare():
        """The runner image and VM slot are ready."""

    async def admit():
        """Stop after the replacement has obtained its own hold."""
        assert list(reservations.held.values()) == [("us-central1-a", "e2-standard-4")]
        assert first.reservation not in reservations.held
        if not cancel_during_admission:
            raise RunnerPreparationFailed("refused replacement inputs")
        admission_entered.set()
        await cancellation_committed.wait()

    async def cancel_owner():
        """Commit owner cancellation while admission is waiting."""
        await admission_entered.wait()
        observer.cancel = True
        cancellation_committed.set()

    async def checkpoint(_external_ref, _preparing):
        """Mirror the worker's owner fence at the pre-intent checkpoint."""
        if observer.cancel:
            raise RuntimeError("owner cancelled during admission")

    async with asyncio.TaskGroup() as tasks:
        if cancel_during_admission:
            tasks.create_task(cancel_owner())
            error = pytest.raises(
                RuntimeError, match="owner cancelled during admission"
            )
        else:
            error = pytest.raises(
                RunnerPreparationFailed, match="refused replacement inputs"
            )
        with (
            runner_launch_preparation(prepare, admit=admit, checkpoint=checkpoint),
            error,
        ):
            await h.runner.status(handle, observer=observer)

    assert (
        await h.runner.cancel(handle, observer=observer)
    ).status is RunStatus.CANCELLED
    assert len(h.batch.requests) == 1
    assert reservations.held == {}


async def test_replacement_release_timeout_preserves_the_refusal(tmp_path, caplog):
    """An unconfirmed release leaves the original refusal for terminal cleanup."""
    from ge_core.runner_images import (
        RunnerPreparationFailed,
        runner_launch_preparation,
    )

    h, observer, handle = await _cancelled_placement_for_hop(tmp_path)
    reservations = h.reservations

    async def prepare():
        """The runner image and VM slot are ready."""

    async def refuse():
        """Refuse after reserve and fail only the replacement hold's release."""
        assert list(reservations.held.values()) == [("us-central1-a", "e2-standard-4")]
        reservations.release_errors.append(TimeoutError("replacement delete timed out"))
        raise RunnerPreparationFailed("refused replacement inputs")

    with (
        runner_launch_preparation(prepare, admit=refuse),
        pytest.raises(RunnerPreparationFailed, match="refused replacement inputs"),
    ):
        await h.runner.status(handle, observer=observer)

    assert "replacement delete timed out" in caplog.text
    [pending] = reservations.held
    cancelled = await h.runner.cancel(handle, observer=observer)
    assert cancelled.status is RunStatus.CANCELLED
    report = await h.runner.reconcile([], [handle.job_id])
    assert report.released_reservations == [pending]
    assert reservations.held == {} and len(h.batch.requests) == 1


async def test_cancelled_replacement_poll_joins_the_hold_release(tmp_path, monkeypatch):
    """Cancellation waits for the unrecorded hold release even when repeated."""
    from ge_core.runner_images import runner_launch_preparation

    h, observer, handle = await _cancelled_placement_for_hop(tmp_path)
    reservations = h.reservations
    original_release = reservations.release
    first = _typed(handle).agent
    admitting = asyncio.Event()
    releasing = asyncio.Event()
    allow_release = asyncio.Event()

    async def prepare():
        """The runner image and VM slot are ready."""

    async def admit():
        """Hold admission open with a real replacement reservation in hand."""
        assert list(reservations.held.values()) == [("us-central1-a", "e2-standard-4")]
        admitting.set()
        await asyncio.Future()

    async def release(name, *, zone):
        """Delay the new hold's deletion until the test repeats cancellation."""
        if name != first.reservation:
            releasing.set()
            await allow_release.wait()
        await original_release(name, zone=zone)

    monkeypatch.setattr(reservations, "release", release)
    with runner_launch_preparation(prepare, admit=admit):
        poll = asyncio.create_task(h.runner.status(handle, observer=observer))
        await admitting.wait()
        poll.cancel("poll stopped")
        release_started = asyncio.create_task(releasing.wait())
        try:
            await asyncio.wait(
                (poll, release_started), return_when=asyncio.FIRST_COMPLETED
            )
            assert releasing.is_set()
            poll.cancel("poll stopped again")
            await asyncio.sleep(0)
            assert not poll.done()
        finally:
            allow_release.set()
            release_started.cancel()
            await asyncio.gather(release_started, return_exceptions=True)
            with pytest.raises(asyncio.CancelledError, match="^poll stopped$"):
                await poll

    assert reservations.held == {} and len(h.batch.requests) == 1


async def test_replacement_admission_cannot_outlast_its_placement_deadline(tmp_path):
    """A deadline that expires during admission prevents a replacement create."""
    from ge_core.runner_images import runner_launch_preparation

    h, observer, handle = await _cancelled_placement_for_hop(tmp_path)
    reservations = h.reservations

    async def prepare():
        """The runner image and VM slot are ready."""

    async def admit():
        """Spend the remaining placement time after acquiring the new hold."""
        assert list(reservations.held.values()) == [("us-central1-a", "e2-standard-4")]
        h.now += timedelta(seconds=h.settings.placement_total_seconds + 1)

    with runner_launch_preparation(prepare, admit=admit):
        expired = await h.runner.status(handle, observer=observer)

    assert len(h.batch.requests) == 1
    assert expired.status is RunStatus.FAILED
    assert expired.failure_reason == "capacity_unavailable"
    assert expired.failure_retryable is True
    assert reservations.held == {}


async def test_preparation_cannot_revive_an_expired_placement_budget(tmp_path):
    """Capacity already spent before the image hold remains a terminal refusal."""
    from ge_core.runner_images import runner_launch_preparation

    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())
    h.now += timedelta(seconds=h.settings.placement_total_seconds)
    prepare = AsyncMock()
    with runner_launch_preparation(prepare):
        expired = await h.runner.status(handle)
    assert expired.status is RunStatus.FAILED
    assert expired.failure_reason == "capacity_unavailable"
    prepare.assert_not_awaited()
    assert h.batch.requests == []


async def test_preparation_and_quota_pauses_do_not_double_credit_placement(tmp_path):
    """Overlapping quota and preparation holds credit each elapsed second once."""
    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())
    typed = _typed(handle)
    started = h.now
    typed = h.runner._apply_quota_hold(typed, True)
    h.now += timedelta(seconds=10)
    typed = h.runner._apply_preparation_hold(typed, True)
    h.now += timedelta(seconds=100)
    typed = h.runner._apply_preparation_hold(typed, False)
    assert typed.live().quota_held_at == started + timedelta(seconds=100)
    h.now += timedelta(seconds=10)
    typed = h.runner._apply_quota_hold(typed, False)
    assert typed.placement_started_at == h.now
    h.now += timedelta(seconds=h.settings.placement_total_seconds)
    assert h.runner._budget_expired(typed) is True


@pytest.mark.usefixtures("provenance_contract")
async def test_fresh_runner_inspection_rechecks_configured_tag_availability(
    tmp_path, monkeypatch
):
    """Deleted compatible tags must not release preparation through a cached digest."""
    from unittest.mock import call

    from ge_core.gcp_batch.registry import ImageMissingError, RegistryImageResolver

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(SAME_PIN),
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    resolver = RegistryImageResolver(token=AsyncMock(return_value="token"))
    digest_value = "sha256:" + "e" * 64
    pin = tag.rsplit(":", 1)[0] + "@" + digest_value
    available = {"main": digest_value, digest_value: digest_value}

    async def head(host, path, reference):
        """Resolve only existing references in the configured repository."""
        if (host, path) != ("us-east1-docker.pkg.dev", "proj/ge/batch-runner"):
            raise ImageMissingError("repository missing")
        if reference not in available:
            raise ImageMissingError("manifest missing")
        return available[reference]

    async def metadata(reference):
        """Return metadata only for the surviving immutable image."""
        if reference != pin:
            raise ImageMissingError("manifest missing")
        return gcp_metadata(image_labels(SAME_PIN))

    resolver._head = AsyncMock(side_effect=head)
    resolver.metadata_for = AsyncMock(side_effect=metadata)
    h.images = resolver
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest is not None
    del available["main"]
    reason, digest = await _inspect_reason(h.runner)
    assert reason is not None and "runner_image_missing" in reason
    assert digest is None
    assert (
        resolver._head.await_args_list.count(
            call("us-east1-docker.pkg.dev", "proj/ge/batch-runner", "main")
        )
        == 2
    )


def gcp_metadata(labels: dict[str, str]) -> ImageMetadata:
    """One config read of a gcpbatch runner image that carries *labels*."""
    return ImageMetadata(labels, expected_entrypoint("gcpbatch"))


def _fresh_probe_harness(tmp_path, monkeypatch):
    """Serve a registry whose manifest availability each test can change."""
    import httpx

    from ge_core.gcp_batch.registry import RegistryImageResolver

    contract = contract_for(SAME_PIN)
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract,
    )
    monkeypatch.setattr(
        "ge_core.runner_images.worker_runner_contract_digest",
        lambda: contract,
    )
    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    repository = tag.rsplit(":", 1)[0]
    old = "sha256:" + "e" * 64
    new = "sha256:" + "f" * 64
    statuses = {"main": 200, old: 200, f"toolchain-{contract}-gcpbatch": 404, new: 404}
    calls = []

    def handler(request):
        """Serve compatible metadata independently of current manifest presence."""
        calls.append(request)
        name = request.url.path.rsplit("/", 1)[-1]
        if request.method == "HEAD":
            digest = new if name.startswith("toolchain-") or name == new else old
            return httpx.Response(
                statuses[name], headers={"Docker-Content-Digest": digest}
            )
        if "/manifests/" in request.url.path:
            return httpx.Response(200, json={"config": {"digest": name}})
        return httpx.Response(
            200,
            json={
                "config": {
                    "Labels": image_labels(SAME_PIN),
                    "Entrypoint": [
                        "python",
                        "/opt/ge/runner_bootstrap.py",
                        "ge_core.gcp_batch.runner",
                    ],
                }
            },
        )

    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    resolver = RegistryImageResolver(
        token=AsyncMock(return_value="token"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    h.images = resolver
    h.runner.publication_verifier = AsyncMock(return_value=True)
    return h, resolver, calls, statuses, repository, old, new, contract


async def test_one_inspection_reads_the_runner_config_once(tmp_path, monkeypatch):
    """Spec 43: labels and entrypoint come from one config read of the digest."""
    h, _, calls, _, repository, old, _, _ = _fresh_probe_harness(tmp_path, monkeypatch)
    reasons, _ = await h.runner.inspect_runner_image(repository + "@" + old)
    assert reasons == []
    config_reads = [r for r in calls if r.method == "GET" and "/blobs/" in r.url.path]
    assert [r.url.path.rsplit("/", 1)[-1] for r in config_reads] == [old]


async def test_fresh_inspection_rejects_a_deleted_exact_digest_after_a_config_read(
    tmp_path, monkeypatch
):
    """An adopted digest deleted after its config was read must reenter preparation."""
    h, resolver, calls, statuses, repository, old, _, _ = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    pinned = repository + "@" + old
    await resolver.metadata_for(pinned)
    reason, digest = await _inspect_reason(h.runner, pinned)
    assert reason is None and digest == pinned
    statuses[old] = 404
    before = len(calls)
    reason, digest = await _inspect_reason(h.runner, pinned)
    assert reason is not None and "runner_image_missing" in reason
    assert digest is None
    assert calls[before].method == "HEAD"
    assert calls[before].url.path.endswith(old)


@pytest.mark.parametrize(
    "replacement_status", ["missing_tag", "missing_digest", "available"]
)
async def test_fresh_probe_checks_the_publication_replacement_digest(
    tmp_path, monkeypatch, replacement_status
):
    """A contract tag can adopt only an independently available digest."""
    h, resolver, _, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    publication_tag = f"{repository}:toolchain-{contract}-gcpbatch"
    statuses[f"toolchain-{contract}-gcpbatch"] = 200
    await resolver.digest_for(publication_tag)
    await resolver.metadata_for(repository + "@" + new)
    h.settings.runner_image = repository + "@" + old
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + old
    statuses[old] = 404
    statuses[new] = 200 if replacement_status == "available" else 404
    if replacement_status == "missing_tag":
        statuses[f"toolchain-{contract}-gcpbatch"] = 404
    reason, digest = await _inspect_reason(h.runner)
    if replacement_status == "available":
        assert reason is None
        assert digest == repository + "@" + new
    else:
        assert "runner_image_missing" in reason
        assert digest is None


async def test_adopting_a_replacement_reads_its_config_once(tmp_path, monkeypatch):
    """Adopting a replacement reuses `compatible_publication`'s config read."""
    h, _, calls, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    statuses[f"toolchain-{contract}-gcpbatch"] = 200
    h.settings.runner_image = repository + "@" + old
    statuses[old] = 404
    statuses[new] = 200
    before = len(calls)
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + new
    config_reads = [
        r.url.path.rsplit("/", 1)[-1]
        for r in calls[before:]
        if r.method == "GET" and "/blobs/" in r.url.path
    ]
    assert config_reads == [new]


@pytest.mark.parametrize("status", [401, 500])
@pytest.mark.parametrize("replacement", [False, True])
async def test_fresh_probe_registry_faults_are_not_image_absence(
    tmp_path, monkeypatch, status, replacement
):
    """Unavailable primary or replacement lookups hold launch without rebuilding."""
    h, _, _, statuses, repository, old, _, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    h.settings.runner_image = repository + "@" + old
    statuses[old] = 404 if replacement else status
    if replacement:
        statuses[f"toolchain-{contract}-gcpbatch"] = status
    reason, digest = await _inspect_reason(h.runner)
    assert "gcpbatch_probe_failed" in reason
    assert "runner_image_missing" not in reason
    assert digest is None


async def test_fresh_probe_does_not_hide_unreadable_metadata(tmp_path, monkeypatch):
    """A fresh availability proof does not excuse unreadable compatibility metadata."""
    from ge_core.gcp_batch.registry import ImageResolveError

    h, resolver, _, _, repository, old, _, _ = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )
    monkeypatch.setattr(
        resolver, "metadata_for", AsyncMock(side_effect=ImageResolveError("401"))
    )
    reason, digest = await _inspect_reason(h.runner, repository + "@" + old)
    assert "gcpbatch_probe_failed" in reason
    assert digest is None


async def test_fresh_probe_reports_publication_trust_configuration_refusal(
    tmp_path, monkeypatch
):
    """Missing publication trust is an explicit configuration refusal."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    h, _, _, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    h.settings.runner_image = repository + "@" + old
    statuses[old] = 404
    statuses[new] = 200
    statuses[f"toolchain-{contract}-gcpbatch"] = 200
    h.runner.publication_verifier.side_effect = RunnerPublicationConfigurationError(
        "public key is not configured"
    )
    reason, digest = await _inspect_reason(h.runner)
    assert reason == "runner_publication_configuration: public key is not configured"
    assert digest is None


async def test_fresh_probe_checks_replacement_after_contract_mismatch(
    tmp_path, monkeypatch
):
    """A contract mismatch cannot adopt a cached but deleted replacement digest."""
    h, resolver, calls, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    statuses[f"toolchain-{contract}-gcpbatch"] = 200
    await resolver.digest_for(f"{repository}:toolchain-{contract}-gcpbatch")
    await resolver.metadata_for(repository + "@" + new)

    async def metadata_for(reference):
        """The configured image is behind while the replacement matches."""
        return gcp_metadata(
            image_labels(IMAGE_PIN if reference.endswith(old) else SAME_PIN)
        )

    monkeypatch.setattr(resolver, "metadata_for", metadata_for)
    reason, digest = await _inspect_reason(h.runner)
    assert "runner_image_behind_contract" in reason
    assert digest is None
    assert any(
        request.method == "HEAD" and request.url.path.endswith(new) for request in calls
    )
    statuses[new] = 200
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + new


async def test_fresh_tag_inspection_returns_the_digest_for_a_job_local_pin(
    tmp_path, monkeypatch
):
    """A moved tag is inspected twice.
    The pinned launch reads the registry no further."""
    h, resolver, _, _, repository, old, new, _ = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    resolver._head = AsyncMock(return_value=old)
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + old
    resolver._head.return_value = new
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + new
    candidate = h.runner.for_runner_image(digest)
    handle = await candidate.submit(h.spec())
    await candidate.status(handle)
    assert h.batch.requests[0].image == repository + "@" + new
    assert resolver._head.await_count == 2


@pytest.mark.parametrize("handoff", ["moved", "concurrent"])
async def test_phase_launch_keeps_its_fresh_digest_during_placement(
    tmp_path, monkeypatch, handoff
):
    """Placement delay or another probe cannot change the proven phase image."""
    from ge_core.runner_images import runner_launch_preparation

    h, resolver, _, _, repository, old, new, _ = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    resolver._head = AsyncMock(return_value=old)
    handle = await h.runner.submit(h.spec())
    spec = h.spec()
    positions = h.runner._positions

    async def prepare():
        """Select the fresh digest for this phase before placement starts."""
        reason, digest = await _inspect_reason(h.runner)
        assert reason is None and digest == repository + "@" + old
        h.runner.select_runner_image(digest)

    async def delayed_positions(*args, **kwargs):
        """Repoint the tag while placement is awaiting capacity information."""
        result = await positions(*args, **kwargs)
        resolver._head.return_value = new
        if handoff == "concurrent":
            reason, digest = await asyncio.create_task(_inspect_reason(h.runner))
            assert reason is None and digest == repository + "@" + new
        return result

    monkeypatch.setattr(h.runner, "_positions", delayed_positions)
    with runner_launch_preparation(prepare):
        launched = await h.runner.status(handle)
    assert launched.status is RunStatus.RUNNING
    assert h.batch.requests[0].image == repository + "@" + old
    assert h.runner.runner_image_reference.endswith(":main")
    monkeypatch.setattr(h.runner, "_positions", positions)
    next_handle = await h.runner.submit(spec)

    async def prepare_next():
        """Select the tag's new digest for the following phase."""
        reason, digest = await _inspect_reason(h.runner)
        assert reason is None and digest == repository + "@" + new
        h.runner.select_runner_image(digest)

    with runner_launch_preparation(prepare_next):
        await h.runner.status(next_handle)
    assert h.batch.requests[1].image == repository + "@" + new


@pytest.mark.usefixtures("provenance_contract")
async def test_fifty_simultaneous_launches_keep_exact_pins_and_call_counts(
    tmp_path, monkeypatch
):
    """Fifty pins stay off the shared adapter. Submit adds no registry read."""
    from ge_core.runner_images import runner_launch_preparation

    repository = "us-east1-docker.pkg.dev/proj/ge/batch-runner"
    tag = repository + ":main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    images = RecordingFreshImages("sha256:" + "e" * 64)
    h.images = images
    await h.runner.client_channels()
    configured_runner = h.runner
    shared_writes: list[str] = []
    original_setattr = GcpBatchRunner.__setattr__

    def guard_shared_writes(runner, name, value):
        """Record configured-adapter field assignments during the launches."""
        if runner is configured_runner:
            shared_writes.append(name)
        original_setattr(runner, name, value)

    monkeypatch.setattr(GcpBatchRunner, "__setattr__", guard_shared_writes)
    barrier = asyncio.Barrier(50)

    async def launch(index: int) -> tuple[str, str]:
        """Follow worker inspect, submit, phase inspect and the first create."""
        job_id = uuid4()
        pin = f"{repository}@sha256:{index + 1:064x}"
        await barrier.wait()
        reasons, verified = await configured_runner.inspect_runner_image(pin)
        assert reasons == [] and verified == pin
        candidate = configured_runner.for_runner_image(verified)
        submitted = await candidate.submit(h.spec(job_id=job_id))

        async def inspect_phase_pin() -> None:
            """Recheck the job's exact pin and select it only for this poll."""
            phase_reasons, phase_digest = await configured_runner.inspect_runner_image(
                pin
            )
            assert phase_reasons == [] and phase_digest == pin
            configured_runner.select_runner_image(phase_digest)

        with runner_launch_preparation(inspect_phase_pin):
            launched = await configured_runner.status(submitted)
        assert launched.status is RunStatus.RUNNING
        return str(job_id), pin

    launches = [
        asyncio.create_task(launch(index), name=f"runner-launch-{index}")
        for index in range(50)
    ]
    expected = dict(await asyncio.gather(*launches))

    assert len(h.batch.requests) == 50
    requests = {request.labels[JOB_LABEL]: request for request in h.batch.requests}
    assert {job_id: request.image for job_id, request in requests.items()} == expected
    assert {
        job_id: request.plain_env["GE_RUNNER_IMAGE"]
        for job_id, request in requests.items()
    } == expected
    assert configured_runner.runner_image_reference == tag
    assert shared_writes == []
    assert set(images.calls) == {f"runner-launch-{index}" for index in range(50)}
    for index in range(50):
        pin = f"{repository}@sha256:{index + 1:064x}"
        operations = images.calls[f"runner-launch-{index}"]
        assert operations == [
            ("fresh_digest_for", pin),
            ("confirm", pin),
            ("metadata_for", pin),
            ("fresh_digest_for", pin),
            ("confirm", pin),
            ("metadata_for", pin),
        ]


async def test_concurrent_exact_inspections_keep_their_own_contract_results(
    tmp_path, monkeypatch
):
    """A slow incompatible digest keeps its result beside a faster sibling pin."""
    h, resolver, _, statuses, repository, old, new, _ = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    h.runner.publication_verifier = None
    old_pin = repository + "@" + old
    new_pin = repository + "@" + new
    statuses[new] = 200
    old_metadata_started = asyncio.Event()
    release_old = asyncio.Event()

    async def metadata_for(reference):
        """Delay the stale image after obtaining its own registry metadata."""
        labels = image_labels(WORKER_PIN if reference == old_pin else SAME_PIN)
        if reference == old_pin:
            old_metadata_started.set()
            await release_old.wait()
        return gcp_metadata(labels)

    resolver.metadata_for = AsyncMock(side_effect=metadata_for)
    first = asyncio.create_task(_inspect_reason(h.runner, old_pin))
    try:
        await asyncio.wait_for(old_metadata_started.wait(), timeout=5)
        second_reason, second_digest = await _inspect_reason(h.runner, new_pin)
    finally:
        release_old.set()
        await asyncio.wait_for(first, timeout=5)
    first_reason, first_digest = first.result()
    assert first_reason is not None and "runner_image_behind_contract" in first_reason
    assert first_digest is None
    assert second_reason is None and second_digest == new_pin


@pytest.mark.parametrize(
    "older_path", ["missing_clear", "missing_fallback", "mismatch_fallback"]
)
async def test_reverse_order_signed_fallback_inspections_return_their_own_digest(
    tmp_path, monkeypatch, older_path
):
    """An older publication check returns its own result after newer fallback B."""
    from ge_core.gcp_batch.registry import ImageMissingError

    h, resolver, _, _, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    primary = repository + "@" + old
    candidate_a = repository + "@" + new
    candidate_b = repository + "@sha256:" + "d" * 64
    publication_tag = f"{repository}:toolchain-{contract}-gcpbatch"
    current_publication = [candidate_a]
    arrived = asyncio.Event()
    release = asyncio.Event()
    verified: list[str] = []

    async def fresh(reference):
        """Resolve this call's configured source or current publication digest."""
        if reference == publication_tag:
            return current_publication[0]
        if reference == h.settings.runner_image:
            if older_path.startswith("missing"):
                raise ImageMissingError("configured image absent")
            return primary
        return reference

    async def metadata(reference):
        """The primary is stale; each signed candidate has current metadata."""
        return gcp_metadata(
            image_labels(WORKER_PIN if reference == primary else SAME_PIN)
        )

    async def verify(provider, repo, verified_contract, digest):
        """Hold candidate A until the independent B inspection completes."""
        assert (provider, repo, verified_contract) == (
            "gcpbatch",
            repository,
            contract,
        )
        verified.append(digest)
        if digest == candidate_a:
            arrived.set()
            await release.wait()
            return older_path != "missing_clear"
        assert digest == candidate_b
        return True

    monkeypatch.setattr(resolver, "fresh_digest_for", fresh)
    monkeypatch.setattr(resolver, "metadata_for", metadata)
    h.runner.publication_verifier = verify
    older = asyncio.create_task(_inspect_reason(h.runner))
    try:
        await asyncio.wait_for(arrived.wait(), timeout=5)
        current_publication[0] = candidate_b
        newer_reason, newer_digest = await _inspect_reason(h.runner)
        assert newer_reason is None and newer_digest == candidate_b
    finally:
        release.set()
        await asyncio.wait_for(older, timeout=5)
    older_reason, older_digest = older.result()
    if older_path == "missing_clear":
        assert older_reason is not None and older_reason.startswith(
            "runner_image_missing:"
        )
        assert older_digest is None
    else:
        assert older_reason is None and older_digest == candidate_a
    assert verified == [candidate_a, candidate_b]
    assert h.runner.runner_image_reference.endswith(":main")


@pytest.mark.parametrize("path", ["ordinary", "fresh"])
@pytest.mark.parametrize(
    "command", ["missing", "empty", "custom", "wrapper", "direct", "extra", "exact"]
)
async def test_gcp_contract_gate_requires_the_exact_bootstrap(
    tmp_path, monkeypatch, path, command
):
    """Configured GCP images use the same exact bootstrap policy as publications."""
    h, resolver, _, _, _, _, _, _ = _fresh_probe_harness(tmp_path, monkeypatch)
    expected = expected_entrypoint("gcpbatch")
    entrypoint = {
        "missing": None,
        "empty": [],
        "custom": ["/custom-entrypoint"],
        "wrapper": ["/custom-wrapper", *expected],
        "direct": ["python", "-m", expected[-1]],
        "extra": [*expected, "--custom-argument"],
        "exact": expected,
    }[command]
    resolver.metadata_for = AsyncMock(
        return_value=ImageMetadata(image_labels(SAME_PIN), entrypoint)
    )
    if path == "fresh":
        reason, digest = await _inspect_reason(h.runner)
    else:
        try:
            digest = await h.runner._runner_image()
            reason = None
        except GcpBatchRefused as exc:
            reason, digest = str(exc), None
    if command == "exact":
        assert reason is None
        assert digest is not None
    else:
        assert reason is not None and reason.startswith("runner_image_wrong_provider:")
        assert digest is None


@pytest.mark.parametrize("reference_kind", ["pin", "tag"])
@pytest.mark.parametrize("capability", ["images", "fresh_digest_for", "metadata_for"])
@pytest.mark.parametrize("path", ["ordinary", "fresh"])
async def test_gcp_contract_gate_requires_metadata_capabilities(
    tmp_path, monkeypatch, capability, path, reference_kind
):
    """Fresh phase gates hold when the configured resolver cannot prove metadata."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: contract_for(SAME_PIN),
    )
    pinned = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "e" * 64
    reference = pinned if reference_kind == "pin" else pinned.split("@", 1)[0] + ":main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=reference))
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=pinned),
        fresh_digest_for=AsyncMock(return_value=pinned),
        metadata_for=AsyncMock(return_value=gcp_metadata(image_labels(SAME_PIN))),
    )
    if capability == "images":
        h.images = None
    else:
        delattr(images, capability)
        h.images = images
    if path == "fresh":
        reason, digest = await _inspect_reason(h.runner)
        assert reason is not None and reason.startswith("gcpbatch_probe_failed:")
        assert digest is None
    else:
        digest = await h.runner._runner_image()
        expected = (
            reference if capability == "images" and reference_kind == "tag" else pinned
        )
        assert digest == expected


@pytest.mark.parametrize("path", ["ordinary", "fresh"])
@pytest.mark.parametrize("fault", ["resolve", "value"])
async def test_gcp_fresh_probe_cannot_tolerate_ordinary_resolution_failure(
    tmp_path, monkeypatch, path, fault
):
    """An ordinary tag lookup failure cannot serve as fresh availability proof."""
    from ge_core.gcp_batch.registry import ImageResolveError

    tag = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    h = Harness(tmp_path, settings=batch_settings(runner_image=tag))
    error = (
        ImageResolveError("registry denied")
        if fault == "resolve"
        else ValueError("invalid reference")
    )
    h.images = SimpleNamespace(
        digest_for=AsyncMock(side_effect=error),
        fresh_digest_for=AsyncMock(side_effect=error),
    )
    if path == "fresh":
        reason, digest = await _inspect_reason(h.runner)
        assert reason is not None and reason.startswith("gcpbatch_probe_failed:")
        assert digest is None
        h.images.fresh_digest_for.assert_awaited_once_with(tag)
        h.images.digest_for.assert_not_awaited()
    else:
        assert await h.runner._runner_image() == tag
        h.images.digest_for.assert_awaited_once_with(tag)
        h.images.fresh_digest_for.assert_not_awaited()


async def test_preparation_checkpoint_precedes_wait_and_survives_host_loss(
    tmp_path, monkeypatch
):
    """Shared serialized holds and credited clocks outlive both local hosts."""
    from inspect import signature

    from ge_core.runner_images import runner_launch_preparation

    class HostLost(BaseException):
        """Stop the first poll during its external preparation await."""

    first = Harness(tmp_path / "first")
    handle = await first.runner.submit(first.spec())
    initial = _typed(handle)
    shared = LocalNamedObjectStore(tmp_path / "shared-checkpoint")
    key = f"jobs/{handle.job_id}/phase.json"

    async def checkpoint(external_ref, preparing):
        """Persist the provider handle in the shared store before callback return."""
        typed = GcpBatchHandle.model_validate_json(external_ref)
        assert (typed.live().runner_preparation_held_at is not None) == preparing
        await shared.write(key, external_ref.encode())

    async def external_wait():
        """The build wait observes a shared hold before the original host disappears."""
        assert await shared.exists(key)
        saved = GcpBatchHandle.model_validate_json(await shared.read(key))
        assert saved.live().runner_preparation_held_at == first.now
        assert await first.runner.read_typed_handle(handle.job_id) == saved
        await asyncio.sleep(0)
        raise HostLost()

    # Both public signatures drive the same durability assertions on baseline/fix.
    kwargs = (
        {"checkpoint": checkpoint}
        if "checkpoint" in signature(runner_launch_preparation).parameters
        else {}
    )
    with runner_launch_preparation(external_wait, **kwargs), pytest.raises(HostLost):
        await first.runner.status(handle)
    assert first.batch.requests == []
    recovered = handle.model_copy(
        update={"external_ref": (await shared.read(key)).decode()}
    )
    second = Harness(tmp_path / "second")
    second.handles = first.handles
    second.runner._handles = first.handles
    second.now = first.now + timedelta(
        seconds=first.settings.placement_total_seconds + 60
    )
    seen = []
    create = second.batch.create_job

    async def create_with_committed_clock(request):
        """Observe the shared resumed clock before actual Batch creation."""
        saved = GcpBatchHandle.model_validate_json(await shared.read(key))
        seen.append(saved)
        durable = await second.runner.read_typed_handle(handle.job_id)
        assert durable is not None
        assert durable.live().runner_preparation_held_at is None
        assert durable.placement_started_at == saved.placement_started_at
        assert saved.live().runner_preparation_held_at is None
        assert saved.placement_started_at == initial.placement_started_at + (
            second.now - first.now
        )
        return await create(request)

    async def ready():
        """The restarted callback sees the original hold before completing."""
        saved = GcpBatchHandle.model_validate_json(await shared.read(key))
        assert saved.live().runner_preparation_held_at == first.now

    monkeypatch.setattr(second.batch, "create_job", create_with_committed_clock)
    with runner_launch_preparation(ready, **kwargs):
        resumed = await second.runner.status(recovered)
    assert resumed.status is RunStatus.RUNNING
    assert len(second.batch.requests) == 1 and len(seen) == 1
    assert not second.runner._budget_expired(seen[0])


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("legacy_missing", [False, True])
async def test_configured_missing_runner_pin_recovers_only_verified_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
    trusted: bool,
    legacy_missing: bool,
) -> None:
    """A configured pin recovers only an authenticated compatible toolchain."""
    from ge_core.gcp_batch.registry import ImageMissingError, ImageNotFound

    h, resolver, _, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    pinned = repository + "@" + old
    h.settings.runner_image = pinned
    statuses[f"toolchain-{contract}-gcpbatch"] = 200 if published else 404
    statuses[new] = 200
    missing = ImageNotFound if legacy_missing else ImageMissingError
    confirm = resolver.confirm

    async def confirm_pin(reference):
        """Delete only the old pin, preserving live replacement confirmation."""
        if reference == pinned:
            raise missing("manifest missing")
        await confirm(reference)

    monkeypatch.setattr(resolver, "confirm", confirm_pin)
    h.runner.publication_verifier = AsyncMock(return_value=trusted)
    if published and trusted:
        digest = await h.runner._runner_image()
        assert digest == repository + "@" + new
        h.runner.publication_verifier.assert_awaited_once()
    else:
        with pytest.raises(GcpBatchRefused, match="runner_image_missing"):
            await h.runner._runner_image()
        if published:
            h.runner.publication_verifier.assert_awaited_once()
        else:
            h.runner.publication_verifier.assert_not_awaited()
    assert h.runner.runner_image_reference == pinned
    assert h.batch.requests == []


@pytest.mark.parametrize("intended_exists", [False, True])
async def test_failed_intended_adoption_preserves_preparation_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intended_exists: bool
) -> None:
    """A failed provider read cannot consume a durable pause or expire recovery."""
    from ge_core.gcp_batch.handle import AdvanceTarget, PhaseRecord

    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    spec = h.spec()
    created = _typed(await h.launch(spec))
    record = created.agent
    assert record.job_name is not None
    h.batch.set_state(record.job_name, RUNNING)
    h.now += timedelta(seconds=h.settings.placement_total_seconds - 1)
    held_at = h.now
    pending = created.model_copy(
        update={
            "agent": PhaseRecord(
                attempt=record.attempt, runner_preparation_held_at=held_at
            ),
            "advance_pending": AdvanceTarget(
                candidate_index=record.candidate_index,
                region=record.region,
                zone=record.zone,
                machine_type=record.machine_type,
                capacity_acquired_at=record.capacity_acquired_at,
            ),
        }
    )
    await h.runner._write_handle(pending)
    if not intended_exists:
        del h.batch.jobs[record.job_name]
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    read = h.batch.get_job
    failed = False

    async def interrupted_read(name):
        """Fail the first recovery read after more than the remaining active budget."""
        nonlocal failed
        if not failed:
            failed = True
            h.now += timedelta(seconds=2)
            raise RuntimeError("provider read unavailable")
        return await read(name)

    monkeypatch.setattr(h.batch, "get_job", interrupted_read)
    resumed = await h.runner.read_handle(spec.job_id)
    assert resumed is not None
    with pytest.raises(RuntimeError, match="provider read unavailable"):
        await h.runner.status(resumed)
    saved = await h.runner.read_typed_handle(spec.job_id)
    assert saved is not None
    assert saved.live().runner_preparation_held_at == held_at
    assert saved.placement_started_at == pending.placement_started_at
    h.now += timedelta(seconds=10)
    assert not h.runner._budget_expired(saved)
    recovered = await h.runner.status(resumed)
    typed = _typed(recovered)
    assert recovered.status is RunStatus.RUNNING
    assert typed.advance_pending is None
    assert typed.live().runner_preparation_held_at is None
    assert len(h.batch.requests) == (1 if intended_exists else 2)
    assert typed.placement_started_at == pending.placement_started_at + (
        h.now - held_at
    )
    assert not h.runner._budget_expired(typed)


async def _as_legacy_quota_recreate(h: Harness, handle: RunHandle) -> RunHandle:
    """Recreate the payload written before quota cancellation released the hold."""
    payload = _typed(handle).model_dump(mode="json")
    target = payload["advance_pending"]
    assert target["skip_quota_check"]
    del target["release_for_quota"]
    del target["quota_held_before_running"]
    payload["schema_version"] = 6
    await h.handles.save(handle.job_id, "gcp-batch", json.dumps(payload))
    legacy = await h.runner.read_handle(handle.job_id)
    assert legacy is not None
    return legacy


@pytest.mark.parametrize("legacy", [False, True])
async def test_preparation_wait_releases_a_recorded_quota_recreate_reservation(
    tmp_path,
    legacy,
):
    """An image wait releases the kept reservation and reacquires on resume."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    h.batch.async_cancel = True
    observer = RecordingObserver()
    handle = await h.launch(h.spec(), observer)
    first = _typed(handle).agent
    assert first.job_name and first.reservation
    quota = (
        "VM in Managed Instance Group meets error: Batch Error: code - "
        "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=quota)
    handle = await h.runner.status(handle, observer=observer)
    assert _typed(handle).advance_pending.skip_quota_check
    if legacy:
        handle = await _as_legacy_quota_recreate(h, handle)
    h.batch.set_state(first.job_name, CANCELLED)

    async def pending():
        """The next image is waiting for its publication."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.runner.status(handle, observer=observer)
    typed = _typed(held)
    assert typed.live().reservation is None
    assert typed.live().runner_preparation_held_at == h.now
    assert typed.advance_pending.skip_quota_check is not legacy
    assert h.reservations.released == [first.reservation]
    assert h.reservations.held == {}
    assert len(h.batch.requests) == 1

    resumed = await h.runner.status(held, observer=observer)
    assert resumed.status is RunStatus.RUNNING
    second = h.batch.requests[1]
    assert second.reservation and second.reservation != first.reservation
    assert ("goog-batch-skip-quota-check" in second.labels) is not legacy


class PreparationDeleteReservations(FakeReservations):
    """A Compute delete can time out before or after its server-side completion."""

    def __init__(self, *, completed: bool) -> None:
        """Start with one uncertain delete and optionally retain the billable hold."""
        super().__init__({("us-east1-b", "e2-standard-4")})
        self.completed = completed
        self.deleting = True
        self.delete_calls: list[str] = []

    async def release(self, name: str, *, zone: str) -> None:
        """Retrying a completed deletion confirms absence as Compute NotFound does."""
        self.delete_calls.append(name)
        if self.deleting:
            if self.completed:
                await super().release(name, zone=zone)
                self.deleting = False
            raise TimeoutError("Compute delete operation is still uncertain")
        await super().release(name, zone=zone)


async def _preparation_delete_wait(tmp_path, *, completed: bool):
    """Reach a preparation hold with a reservation carried by an older worker."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    h.reservations = PreparationDeleteReservations(completed=completed)
    h.batch.reservations = h.reservations
    h.batch.async_cancel = True
    handle = await h.launch(h.spec())
    first = _typed(handle).agent
    assert first.job_name and first.reservation
    h.batch.set_state(
        first.job_name,
        SCHEDULED,
        at=h.now,
        description=(
            "VM in Managed Instance Group meets error: Batch Error: code - "
            "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
        ),
    )
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending.skip_quota_check
    handle = await _as_legacy_quota_recreate(h, handle)
    h.batch.set_state(first.job_name, CANCELLED)

    async def pending():
        """Publication prevents a replacement from launching yet."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.runner.status(handle)
    typed = _typed(held)
    assert typed.live().reservation == first.reservation
    assert typed.live().runner_preparation_held_at == h.now
    assert typed.advance_pending.skip_quota_check
    assert len(h.batch.requests) == 1
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    return h, held, first


async def test_preparation_delete_timeout_confirmed_before_reacquiring(tmp_path):
    """A completed timed-out delete cannot become a stale skip-quota grant."""
    from ge_core.runner_images import runner_launch_preparation

    h, held, first = await _preparation_delete_wait(tmp_path, completed=True)
    assert first.reservation not in h.reservations.held
    h.now += timedelta(seconds=30)
    observed = []

    async def ready():
        """Fresh image validation sees cleanup already persisted without a grant."""
        durable = await h.runner.read_typed_handle(held.job_id)
        assert durable is not None and durable.advance_pending is not None
        observed.append(
            (
                durable.live().reservation,
                durable.live().capacity_acquired_at,
                durable.live().skip_quota_check,
                durable.advance_pending.capacity_acquired_at,
                durable.advance_pending.skip_quota_check,
            )
        )

    h.batch.simulate_placement = True
    with runner_launch_preparation(ready):
        resumed = await h.runner.status(held)
    assert h.batch.jobs[_typed(resumed).live().job_name].state == RUNNING
    assert observed == [(None, None, False, None, False)]
    assert h.reservations.delete_calls == [first.reservation, first.reservation]
    second = h.batch.requests[1]
    assert second.reservation and second.reservation != first.reservation
    assert second.reservation in h.reservations.held
    assert "goog-batch-skip-quota-check" not in second.labels
    assert _typed(resumed).live().capacity_acquired_at == h.now
    assert _typed(resumed).live().runner_preparation_held_at is None


async def test_preparation_delete_timeout_pending_blocks_replacement(tmp_path):
    """Unconfirmed cleanup retains billable accounting and never grants capacity."""
    from ge_core.runner_images import runner_launch_preparation

    h, held, first = await _preparation_delete_wait(tmp_path, completed=False)
    ready = AsyncMock()
    h.now += timedelta(seconds=30)
    with runner_launch_preparation(ready):
        waiting = await h.runner.status(held)
    assert len(h.batch.requests) == 1
    ready.assert_not_awaited()
    assert h.reservations.delete_calls == [first.reservation, first.reservation]
    durable = await h.runner.read_typed_handle(held.job_id)
    assert durable is not None
    assert durable.live().reservation == first.reservation
    assert (
        durable.live().runner_preparation_held_at
        == _typed(held).live().runner_preparation_held_at
    )
    assert durable.advance_pending.skip_quota_check
    assert first.reservation in h.reservations.held
    assert len(h.reservations.attempts) == 1

    h.reservations.deleting = False
    h.batch.simulate_placement = True
    with runner_launch_preparation(ready):
        resumed = await h.runner.status(waiting)
    assert h.batch.jobs[_typed(resumed).live().job_name].state == RUNNING
    ready.assert_awaited_once()
    assert len(h.batch.requests) == 2
    assert len(h.reservations.attempts) == 2
    assert _typed(resumed).live().reservation != first.reservation
    assert first.reservation not in h.reservations.held
    assert "goog-batch-skip-quota-check" not in h.batch.requests[1].labels


async def test_preparation_delete_timeout_adopts_accepted_job_first(tmp_path):
    """An accepted intended VM retains its hold before any cleanup retry."""
    from ge_core.runner_images import runner_launch_preparation

    h, held, first = await _preparation_delete_wait(tmp_path, completed=False)
    typed = _typed(held)
    target = typed.advance_pending
    assert target is not None and first.job_name and first.reservation
    name = (
        f"projects/{PROJECT}/locations/{target.region}/jobs/"
        f"{batch_job_id(held.job_id, typed.phase, first.attempt + 1)}"
    )
    h.batch.jobs[name] = replace(h.batch.jobs[first.job_name], name=name, state=RUNNING)
    h.reservations.consumed[first.reservation] = 1
    ready = AsyncMock(side_effect=RuntimeError("accepted VM needs no image probe"))
    with runner_launch_preparation(ready):
        adopted = await h.runner.status(held)
    ready.assert_not_awaited()
    assert h.reservations.delete_calls == [first.reservation]
    assert first.reservation in h.reservations.held
    assert h.reservations.consumed[first.reservation] == 1
    assert _typed(adopted).live().job_name == name
    assert _typed(adopted).live().reservation == first.reservation
    assert _typed(adopted).advance_pending is None
    assert len(h.batch.requests) == 1


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("already_claimed", [False, True])
async def test_worker_vm_slot_survives_copies_and_releases_on_new_wait(
    tmp_path, ready, already_claimed
):
    """A worker's durable slot survives launch copies but idle waits free it."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(tmp_path)

    async def pending():
        """The initial agent has no allocation while its image prepares."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.launch(h.spec())
    typed = _typed(held)
    stamp = h.now
    live = typed.live().model_copy(
        update={"runner_preparation_slot_acquired_at": stamp}
    )
    claimed = typed.model_copy(update={typed.phase.value: live})
    held = held.model_copy(update={"external_ref": claimed.model_dump_json()})
    if already_claimed:
        await h.runner.restore_preparation_slot(claimed.model_dump_json())
    original_create = h.batch.create_job
    observed = []

    async def create(request):
        """Provider creation sees the copied, persisted slot before allocating."""
        durable = await h.runner.read_typed_handle(held.job_id)
        observed.append(durable.live().runner_preparation_slot_acquired_at)
        return await original_create(request)

    h.batch.create_job = create

    async def prepare():
        """Sync the worker checkpoint into the adapter only after the DB commit."""
        await h.runner.restore_preparation_slot(claimed.model_dump_json())
        if not ready:
            raise RunnerPreparationPending()

    with runner_launch_preparation(prepare):
        resumed = await h.runner.status(held)
    if ready:
        assert observed == [stamp]
        assert len(h.batch.requests) == 1
    else:
        assert observed == []
        assert h.batch.requests == []
        assert _typed(resumed).live().runner_preparation_slot_acquired_at is None
        assert (
            _typed(resumed).live().runner_preparation_held_at
            == typed.live().runner_preparation_held_at
        )


async def test_confirmed_quota_wait_releases_worker_slot_without_resetting_clocks(
    tmp_path,
):
    """An idle quota wave frees its slot while retaining the original budgets."""
    from ge_core.runner_images import runner_launch_preparation

    h = _reserving(tmp_path, {("us-east1-b", "e2-standard-4")})
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)
    held = await h.launch(h.spec())
    typed = _typed(held)
    quota_started = typed.live().quota_held_at
    placement_started = typed.placement_started_at
    assert quota_started is not None and typed.live().job_name is None
    h.now += timedelta(seconds=60)

    async def claim():
        """The worker reacquires an idle quota phase before this placement pass."""
        current = await h.runner.read_typed_handle(held.job_id)
        live = current.live().model_copy(
            update={"runner_preparation_slot_acquired_at": h.now}
        )
        await h.runner.restore_preparation_slot(
            current.model_copy(update={current.phase.value: live}).model_dump_json()
        )

    with runner_launch_preparation(claim):
        waiting = await h.runner.status(held)
    live = _typed(waiting).live()
    assert live.runner_preparation_slot_acquired_at is None
    assert live.quota_held_at == quota_started
    assert live.capacity_acquired_at is None
    assert _typed(waiting).placement_started_at == placement_started
    assert h.batch.requests == []
    assert h.reservations.held == {}

    h.capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 0.0)
    with runner_launch_preparation(claim):
        resumed = await h.runner.status(waiting)
    assert _typed(resumed).live().job_name is not None
    assert len(h.batch.requests) == 1
    assert _typed(resumed).live().quota_held_at is None


@pytest.mark.parametrize("mode", ["reserve_disabled", "no_client", "spot"])
async def test_preparation_wait_preserves_quota_skip_without_a_reservation(
    tmp_path, mode
):
    """A no-hold quota recreate keeps its skip label through publication recovery."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(
        tmp_path,
        settings=batch_settings(reserve_first=mode != "reserve_disabled"),
    )
    reservations = FakeReservations({("us-east1-b", "e2-standard-4")})
    if mode != "no_client":
        h.reservations = reservations
        h.batch.reservations = reservations
    h.batch.async_cancel = True
    observer = RecordingObserver()
    spec = h.spec(provisioning_model="SPOT" if mode == "spot" else "STANDARD")
    handle = await h.launch(spec, observer)
    first = _typed(handle).agent
    assert first.job_name and first.reservation is None
    h.now += timedelta(seconds=20)
    h.batch.set_state(
        first.job_name,
        SCHEDULED,
        at=h.now,
        description=(
            "VM in Managed Instance Group meets error: Batch Error: code - "
            "CODE_QUOTA_CHECK_FAILED, description - quota check failed for CPUS"
        ),
    )
    handle = await h.runner.status(handle, observer=observer)
    before = _typed(handle)
    target = before.advance_pending
    assert target is not None and target.skip_quota_check
    assert observer.ended()[-1] == ("ended", 0, 0, "quota_recreate", "QUOTA_CHECK")
    h.batch.set_state(first.job_name, CANCELLED)

    async def pending():
        """The replacement's runner publication has not completed."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.runner.status(handle, observer=observer)
    typed = _typed(held)
    assert typed.advance_pending == target
    assert typed.live().reservation is None
    assert typed.live().attempt == first.attempt
    assert typed.live().created_at == first.created_at
    assert typed.live().scheduled_at == before.live().scheduled_at
    assert typed.live().quota_held_at is None
    assert typed.placement_started_at == before.placement_started_at
    assert typed.live().runner_preparation_held_at == h.now
    assert len(h.batch.requests) == 1
    assert reservations.attempts == reservations.released == []

    held_at = h.now
    h.now += timedelta(seconds=30)
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    with runner_launch_preparation(pending):
        held = await h.runner.status(held, observer=observer)
    assert _typed(held).advance_pending == target
    assert _typed(held).live().runner_preparation_held_at == held_at
    assert _typed(held).placement_started_at == before.placement_started_at
    assert len(h.batch.requests) == 1

    h.now += timedelta(seconds=30)
    resumed = await h.runner.status(held, observer=observer)
    typed = _typed(resumed)
    assert resumed.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 2
    second = h.batch.requests[1]
    assert second.labels["goog-batch-skip-quota-check"] == "true"
    assert second.job_id == batch_job_id(spec.job_id, BatchPhase.AGENT, 1)
    assert second.reservation is None
    assert typed.live().attempt == first.attempt + 1
    assert typed.live().skip_quota_check and typed.advance_pending is None
    assert typed.live().runner_preparation_held_at is None
    assert typed.placement_started_at == before.placement_started_at + (h.now - held_at)
    assert reservations.attempts == reservations.released == []


@pytest.mark.parametrize("completed", [False, True])
async def test_preparation_cleanup_without_a_reservation_client_stays_durable(
    tmp_path, monkeypatch, completed
):
    """A predecessor's hold remains recorded until a restored client confirms delete."""
    from ge_core.runner_images import runner_launch_preparation

    h, held, first = await _preparation_delete_wait(tmp_path, completed=completed)
    before = _typed(held)
    reservations = h.reservations
    attempts = list(reservations.attempts)
    h.settings.reserve_first = False
    del h.reservations
    _restart_preparation_runner(h, tmp_path / "host-without-compute")
    assert h.capacity is not None
    regional = AsyncMock(wraps=h.capacity.region_quotas)
    project = AsyncMock(wraps=h.capacity.project_quotas)
    monkeypatch.setattr(h.capacity, "region_quotas", regional)
    monkeypatch.setattr(h.capacity, "project_quotas", project)
    ready = AsyncMock()

    for attempt in range(2):
        h.now += timedelta(seconds=30)
        with runner_launch_preparation(ready):
            waiting = await h.runner.status(held)
        assert waiting.status is RunStatus.RUNNING
        durable = await h.runner.read_typed_handle(held.job_id)
        assert durable is not None
        assert durable.live() == before.live()
        assert durable.advance_pending == before.advance_pending
        assert durable.placement_started_at == before.placement_started_at
        assert reservations.delete_calls == [first.reservation]
        assert reservations.attempts == attempts
        assert len(h.batch.requests) == 1
        ready.assert_not_awaited()
        regional.assert_not_awaited()
        project.assert_not_awaited()
        held = waiting
        _restart_preparation_runner(h, tmp_path / f"retry-host-{attempt}")

    h.reservations = reservations
    reservations.deleting = False
    _restart_preparation_runner(h, tmp_path / "host-with-restored-compute")
    observed = []

    async def confirmed_cleanup():
        """Fresh preparation sees the confirmed deletion durably without old grants."""
        durable = await h.runner.read_typed_handle(held.job_id)
        assert durable is not None and durable.advance_pending is not None
        observed.append(durable)
        assert durable.live().reservation is None
        assert durable.live().reservation_state == "released"
        assert durable.live().capacity_acquired_at is None
        assert not durable.live().skip_quota_check
        assert durable.advance_pending.capacity_acquired_at is None
        assert not durable.advance_pending.skip_quota_check
        assert (
            durable.live().runner_preparation_held_at
            == before.live().runner_preparation_held_at
        )

    h.now += timedelta(seconds=30)
    with runner_launch_preparation(confirmed_cleanup):
        resumed = await h.runner.status(held)
    assert resumed.status is RunStatus.RUNNING
    assert len(observed) == 1
    assert reservations.delete_calls == [first.reservation, first.reservation]
    expected_releases = [first.reservation] * (2 if completed else 1)
    assert reservations.released == expected_releases
    assert reservations.held == {}
    assert reservations.attempts == attempts
    assert len(h.batch.requests) == 2
    request = h.batch.requests[1]
    assert request.reservation is None
    assert "goog-batch-skip-quota-check" not in request.labels
    after = _typed(resumed)
    assert after.live().attempt == first.attempt + 1
    assert after.live().runner_preparation_held_at is None
    assert after.placement_started_at == before.placement_started_at + (
        h.now - before.live().runner_preparation_held_at
    )


async def test_cancel_without_a_reservation_client_retains_its_cleanup_record(
    tmp_path, monkeypatch
):
    """Cancellation retains a named hold until later cleanup confirms deletion."""
    from ge_core.runner_images import runner_launch_preparation

    h, held, first = await _preparation_delete_wait(tmp_path, completed=False)
    reservations = h.reservations
    h.settings.reserve_first = False
    del h.reservations
    _restart_preparation_runner(h, tmp_path / "cancel-host-without-compute")
    assert h.capacity is not None
    regional = AsyncMock(wraps=h.capacity.region_quotas)
    project = AsyncMock(wraps=h.capacity.project_quotas)
    monkeypatch.setattr(h.capacity, "region_quotas", regional)
    monkeypatch.setattr(h.capacity, "project_quotas", project)
    ready = AsyncMock()
    with runner_launch_preparation(ready):
        cancelled = await h.runner.cancel(held)
    assert cancelled.status is RunStatus.CANCELLED
    durable = await h.runner.read_typed_handle(held.job_id)
    assert durable is not None and durable.cancel_requested
    assert durable.live().reservation == first.reservation
    assert durable.live().reservation_state == _typed(held).live().reservation_state
    assert first.reservation in reservations.held
    assert reservations.delete_calls == [first.reservation]
    assert len(h.batch.requests) == 1
    regional.assert_not_awaited()
    project.assert_not_awaited()
    ready.assert_not_awaited()

    h.reservations = reservations
    reservations.deleting = False
    _restart_preparation_runner(h, tmp_path / "cancel-host-with-restored-compute")
    with runner_launch_preparation(ready):
        settled = await h.runner.status(cancelled)
    assert settled.status is RunStatus.CANCELLED
    durable = await h.runner.read_typed_handle(held.job_id)
    assert durable is not None and durable.live().reservation is None
    assert durable.live().reservation_state == "released"
    assert reservations.delete_calls == [first.reservation, first.reservation]
    assert first.reservation not in reservations.held
    assert len(h.batch.requests) == 1
    regional.assert_not_awaited()
    project.assert_not_awaited()
    ready.assert_not_awaited()


@pytest.mark.parametrize("selection", ["tag", "configured_pin"])
@pytest.mark.parametrize("publication", ["absent", "untrusted", "trusted"])
async def test_metadata_deletion_uses_authenticated_missing_image_recovery(
    tmp_path, monkeypatch, selection, publication
):
    """Deletion after a successful HEAD follows the authenticated recovery path."""
    from ge_core.gcp_batch.registry import ImageMissingError

    h, resolver, _, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    pinned = repository + "@" + old
    if selection == "configured_pin":
        h.settings.runner_image = pinned
    statuses[f"toolchain-{contract}-gcpbatch"] = 404 if publication == "absent" else 200
    statuses[new] = 200
    metadata = resolver.metadata_for

    async def deleted_metadata(reference):
        """Only the original digest disappears between HEAD and metadata GET."""
        if reference == pinned:
            raise ImageMissingError("manifest deleted after HEAD")
        return await metadata(reference)

    monkeypatch.setattr(resolver, "metadata_for", deleted_metadata)
    h.runner.publication_verifier = AsyncMock(return_value=publication == "trusted")
    reason, digest = await _inspect_reason(h.runner)
    if publication == "trusted":
        assert reason is None
        assert digest == repository + "@" + new
        h.runner.publication_verifier.assert_awaited_once()
    else:
        assert reason is not None and reason.startswith("runner_image_missing:")
        assert "gcpbatch_probe_failed" not in reason
        assert digest is None
    assert h.batch.requests == []


async def test_unknown_worker_contract_refuses_inspection_but_keeps_launch_path(
    tmp_path, monkeypatch
):
    """A fresh inspection needs a known contract while the adapter can launch."""
    h, _, _, _, repository, old, _, _ = _fresh_probe_harness(tmp_path, monkeypatch)
    h.runner.publication_verifier = None
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest", lambda: None
    )
    reason, digest = await _inspect_reason(h.runner)
    assert reason is not None and reason.startswith("gcpbatch_probe_failed:")
    assert "worker runner contract unavailable" in reason
    assert digest is None
    handle = await h.launch(h.spec())
    assert handle.status is RunStatus.RUNNING
    assert h.batch.requests[0].image == f"{repository}@{old}"


@pytest.mark.parametrize("failure", ["save", "checkpoint"])
async def test_authoritative_resumed_save_precedes_checkpoint_and_single_credit(
    tmp_path, monkeypatch, failure
):
    """Failed resumed writes publish no checkpoint; persisted resumes credit once."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())
    original = _typed(handle)

    async def pending():
        """Establish the durable preparation pause."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        handle = await h.runner.status(handle)
    held_at = h.now
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    first_resume_at = h.now
    checkpoints = []
    save = h.handles.save
    failed = False

    async def failing_save(job_id, provider, payload):
        """Fail only the first authoritative resume, after the held write succeeds."""
        nonlocal failed
        typed = GcpBatchHandle.model_validate_json(payload)
        if (
            failure == "save"
            and not failed
            and typed.live().runner_preparation_held_at is None
        ):
            failed = True
            raise RuntimeError("authoritative resume save unavailable")
        await save(job_id, provider, payload)

    async def checkpoint(payload, preparing):
        """A resumed checkpoint must already match the authoritative provider row."""
        nonlocal failed
        typed = GcpBatchHandle.model_validate_json(payload)
        checkpoints.append((preparing, typed))
        if not preparing:
            assert await h.runner.read_typed_handle(handle.job_id) == typed
            if failure == "checkpoint" and not failed:
                failed = True
                raise RuntimeError("resume checkpoint unavailable")

    async def ready():
        """The runner publication is ready."""

    monkeypatch.setattr(h.handles, "save", failing_save)
    with (
        runner_launch_preparation(ready, checkpoint=checkpoint),
        pytest.raises(RuntimeError, match="resume .* unavailable"),
    ):
        await h.runner.status(handle)
    durable = await h.runner.read_typed_handle(handle.job_id)
    assert durable is not None
    if failure == "save":
        assert all(preparing for preparing, _ in checkpoints)
        assert durable.live().runner_preparation_held_at == held_at
        assert durable.placement_started_at == original.placement_started_at
    else:
        assert durable.live().runner_preparation_held_at is None
        assert durable.placement_started_at == original.placement_started_at + (
            first_resume_at - held_at
        )
    assert h.batch.requests == []
    h.now += timedelta(seconds=10)
    with runner_launch_preparation(ready, checkpoint=checkpoint):
        recovered = await h.runner.status(handle)
    resumed = _typed(recovered)
    credited_until = h.now if failure == "save" else first_resume_at
    assert resumed.placement_started_at == original.placement_started_at + (
        credited_until - held_at
    )
    assert resumed.live().runner_preparation_held_at is None
    assert len(h.batch.requests) == 1
    assert all(
        saved.live().runner_preparation_held_at is None
        for preparing, saved in checkpoints
        if not preparing
    )


async def _ordinary_advance_cleanup_harness(tmp_path, mode):
    """Cancel a real zone-stall advance while the old named hold cannot be confirmed."""
    h = _reserving(
        tmp_path, {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.async_cancel = True
    observer = RecordingObserver()
    handle = await h.launch(h.spec(), observer)
    first = _typed(handle).live()
    assert first.job_name and first.reservation and first.zone
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle, observer=observer)
    assert _typed(handle).advance_pending is not None
    assert not _typed(handle).advance_pending.skip_quota_check
    h.batch.set_state(first.job_name, CANCELLED)
    reservations = h.reservations
    unresolved = [True]
    release = reservations.release

    async def uncertain_release(name, *, zone):
        """Compute may complete deletion while the client observes only a timeout."""
        if unresolved[0]:
            if mode == "timeout_completed" and name in reservations.held:
                await release(name, zone=zone)
            raise TimeoutError("reservation deletion unconfirmed")
        await release(name, zone=zone)

    if mode.startswith("timeout"):
        reservations.release = uncertain_release
    elif mode.startswith("no_client"):
        del h.reservations
        h.settings.reserve_first = mode != "no_client_disabled"
    elif mode == "missing_zone":
        typed = _typed(handle)
        typed = typed.model_copy(
            update={"agent": typed.agent.model_copy(update={"zone": None})}
        )
        await h.runner._write_handle(typed)
        handle = h.runner._run_handle(typed, RunStatus.RUNNING)
    _restart_preparation_runner(h, tmp_path / "first-recovery-host")
    return h, handle, first, reservations, unresolved, observer


async def _restore_ordinary_advance_cleanup(h, handle, first, reservations, unresolved):
    """Restore the client and zone so a retried delete can confirm absence."""
    h.reservations = reservations
    unresolved[0] = False
    typed = await h.runner.read_typed_handle(handle.job_id)
    assert typed is not None
    if typed.live().zone is None:
        typed = typed.model_copy(
            update={"agent": typed.agent.model_copy(update={"zone": first.zone})}
        )
        await h.runner._write_handle(typed)
    _restart_preparation_runner(h, h.runner._work_dir.parent / "restored-client-host")


@pytest.mark.parametrize(
    "mode",
    [
        "no_client",
        "no_client_disabled",
        "timeout_pending",
        "timeout_completed",
        "missing_zone",
    ],
)
async def test_ordinary_advance_waits_for_recorded_release_without_pausing_budget(
    tmp_path, mode
):
    """Unconfirmed old capacity blocks replacement across polls and host restarts."""
    from ge_core.runner_images import runner_launch_preparation

    (
        h,
        handle,
        first,
        reservations,
        unresolved,
        observer,
    ) = await _ordinary_advance_cleanup_harness(tmp_path, mode)
    before = _typed(handle)
    ready = AsyncMock(side_effect=RuntimeError("cleanup must precede preparation"))
    for attempt in range(2):
        h.now += timedelta(seconds=30)
        with runner_launch_preparation(ready):
            waiting = await h.runner.status(handle, observer=observer)
        assert waiting.status is RunStatus.RUNNING
        durable = await h.runner.read_typed_handle(handle.job_id)
        assert durable is not None
        assert durable.advance_pending == before.advance_pending
        assert durable.live().reservation == first.reservation
        assert durable.live().reservation_state == first.reservation_state
        assert durable.live().capacity_acquired_at == first.capacity_acquired_at
        assert durable.live().runner_preparation_held_at is None
        assert durable.placement_started_at == before.placement_started_at
        assert len(h.batch.requests) == 1 and len(reservations.attempts) == 1
        ready.assert_not_awaited()
        assert (first.reservation in reservations.held) == (mode != "timeout_completed")
        handle = waiting
        _restart_preparation_runner(h, tmp_path / f"repeat-host-{attempt}")
    await _restore_ordinary_advance_cleanup(h, handle, first, reservations, unresolved)
    ready = AsyncMock()
    with runner_launch_preparation(ready):
        resumed = await h.runner.status(handle, observer=observer)
    typed = _typed(resumed)
    assert resumed.status is RunStatus.RUNNING and len(h.batch.requests) == 2
    assert typed.advance_pending is None
    assert typed.live().reservation != first.reservation
    assert first.reservation not in reservations.held
    assert typed.placement_started_at == before.placement_started_at
    assert typed.live().runner_preparation_held_at is None
    ready.assert_awaited_once()
    assert h.batch.requests[-1].zone == (
        None if mode == "no_client_disabled" else "us-east1-c"
    )


@pytest.mark.parametrize("mode", ["no_client", "timeout_pending", "missing_zone"])
@pytest.mark.parametrize("bound", ["budget", "cancel"])
@pytest.mark.parametrize("confirmed", [False, True])
async def test_ordinary_advance_cleanup_preserves_budget_and_cancel_bounds(
    tmp_path, mode, bound, confirmed
):
    """Cleanup waiting preserves cancellation and the active placement budget."""
    from ge_core.runner_images import runner_launch_preparation

    (
        h,
        handle,
        first,
        reservations,
        unresolved,
        observer,
    ) = await _ordinary_advance_cleanup_harness(tmp_path, mode)
    waiting = await h.runner.status(handle, observer=observer)
    durable = await h.runner.read_typed_handle(handle.job_id)
    assert durable is not None and durable.advance_pending is not None
    assert durable.live().reservation == first.reservation
    assert durable.live().runner_preparation_held_at is None
    original_clock = durable.placement_started_at
    if confirmed:
        await _restore_ordinary_advance_cleanup(
            h, waiting, first, reservations, unresolved
        )
    ready = AsyncMock(
        side_effect=RuntimeError("bounded jobs cannot prepare or replace")
    )
    with runner_launch_preparation(ready):
        if bound == "budget":
            h.now = original_clock + timedelta(
                seconds=h.settings.placement_total_seconds + 1
            )
            bounded = await h.runner.status(waiting, observer=observer)
            assert bounded.status is RunStatus.FAILED
        else:
            bounded = await h.runner.cancel(waiting, observer=observer)
            assert bounded.status is RunStatus.CANCELLED
    saved = await h.runner.read_typed_handle(handle.job_id)
    assert saved is not None and saved.advance_pending is None
    assert saved.placement_started_at == original_clock
    assert saved.live().runner_preparation_held_at is None
    assert saved.live().reservation == (None if confirmed else first.reservation)
    assert (first.reservation in reservations.held) == (not confirmed)
    assert len(h.batch.requests) == 1 and len(reservations.attempts) == 1
    ready.assert_not_awaited()


@pytest.mark.parametrize("mode", ["no_client", "timeout_pending"])
async def test_ordinary_advance_recovers_accepted_target_after_old_hold_cleanup(
    tmp_path, mode
):
    """An accepted target cannot erase the old hold before its deletion is confirmed."""
    from ge_core.runner_images import runner_launch_preparation

    (
        h,
        handle,
        first,
        reservations,
        unresolved,
        observer,
    ) = await _ordinary_advance_cleanup_harness(tmp_path, mode)
    before = _typed(handle)
    target = before.advance_pending
    assert target is not None
    name = (
        f"projects/{PROJECT}/locations/{target.region}/jobs/"
        f"{batch_job_id(handle.job_id, before.phase, first.attempt + 1)}"
    )
    h.batch.jobs[name] = replace(h.batch.jobs[first.job_name], name=name, state=RUNNING)
    ready = AsyncMock(
        side_effect=RuntimeError("accepted target needs no new preparation")
    )
    with runner_launch_preparation(ready):
        waiting = await h.runner.status(handle, observer=observer)
    durable = await h.runner.read_typed_handle(handle.job_id)
    assert durable is not None
    assert durable.live().reservation == first.reservation
    assert durable.live().job_name == first.job_name
    assert durable.advance_pending == target
    assert durable.live().runner_preparation_held_at is None
    assert durable.placement_started_at == before.placement_started_at
    assert len(h.batch.requests) == 1
    await _restore_ordinary_advance_cleanup(h, waiting, first, reservations, unresolved)
    with runner_launch_preparation(ready):
        adopted = await h.runner.status(waiting, observer=observer)
    assert adopted.status is RunStatus.RUNNING
    assert _typed(adopted).live().job_name == name
    assert _typed(adopted).live().reservation is None
    assert _typed(adopted).advance_pending is None
    assert first.reservation not in reservations.held
    assert len(h.batch.requests) == 1
    ready.assert_not_awaited()


async def _held_capacity_schema_fixture(tmp_path, phase):
    """Create the persisted preparation hold for either active provider phase."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())
    if phase is BatchPhase.GRADER:
        typed = _typed(handle)
        typed.agent.output_digest = DIGEST
        typed = await h.runner._advance_to_grader(typed)
        await h.runner._write_handle(typed)
        handle = h.runner._run_handle(typed, RunStatus.RUNNING)

    async def pending():
        """Persist an idle phase before any provider VM is allocated."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await h.runner.status(handle)
    assert _typed(held).live().runner_preparation_held_at == h.now
    return h, held


@pytest.mark.parametrize("phase", list(BatchPhase))
@pytest.mark.parametrize("operation", ["inspect", "claim", "restore"])
@pytest.mark.parametrize("future_shape", ["additional_state", "changed_required_state"])
async def test_capacity_helpers_refuse_future_schema_without_writes(
    tmp_path, monkeypatch, phase, operation, future_shape
):
    """Future provider state is refused before it can be validated or truncated."""
    h, held = await _held_capacity_schema_fixture(tmp_path, phase)
    payload = json.loads(held.external_ref)
    payload["schema_version"] = HANDLE_SCHEMA_VERSION + 1
    payload["future_provider_state"] = {"capacity_owner": "next-worker-generation"}
    payload[phase.value]["runner_preparation_slot_acquired_at"] = h.now.isoformat()
    payload[phase.value]["future_capacity_lease"] = {"owner": "newer-worker"}
    if future_shape == "changed_required_state":
        payload.pop("agent")
    raw = json.dumps(payload)
    h.handles.rows[held.job_id] = raw
    original_rows = dict(h.handles.rows)
    save = AsyncMock(wraps=h.handles.save)
    monkeypatch.setattr(h.handles, "save", save)
    with pytest.raises(
        GcpBatchRefused, match=f"schema_version {HANDLE_SCHEMA_VERSION + 1} is newer"
    ):
        if operation == "inspect":
            h.runner.inspect_preparation_slot(raw)
        elif operation == "claim":
            h.runner.claim_preparation_slot(raw, h.now + timedelta(seconds=30))
        else:
            await h.runner.restore_preparation_slot(raw)
    save.assert_not_awaited()
    assert h.handles.rows == original_rows
    assert h.handles.rows[held.job_id] == raw
    assert h.batch.requests == []


@pytest.mark.parametrize("phase", list(BatchPhase))
async def test_current_capacity_claim_roundtrips_only_active_slot(tmp_path, phase):
    """Claiming and restoring a current hold changes only its active phase's slot."""
    h, held = await _held_capacity_schema_fixture(tmp_path, phase)
    original = json.loads(held.external_ref)
    original_rows = dict(h.handles.rows)
    slot = h.runner.inspect_preparation_slot(held.external_ref)
    assert slot.idle and slot.acquired_at is None
    acquired_at = h.now + timedelta(seconds=30)
    raw = h.runner.claim_preparation_slot(held.external_ref, acquired_at)
    expected = json.loads(held.external_ref)
    expected[phase.value]["runner_preparation_slot_acquired_at"] = (
        acquired_at.isoformat().replace("+00:00", "Z")
    )
    assert json.loads(raw) == expected
    claimed_slot = h.runner.inspect_preparation_slot(raw)
    assert claimed_slot.idle and claimed_slot.acquired_at == acquired_at
    assert h.handles.rows == original_rows
    await h.runner.restore_preparation_slot(raw)
    durable = await h.runner.read_typed_handle(held.job_id)
    assert durable is not None
    assert durable.model_dump(mode="json") == expected
    assert durable.placement_started_at == _typed(held).placement_started_at
    assert durable.live().runner_preparation_held_at == h.now
    assert durable.trees is not None
    assert durable.trees.model_dump(mode="json") == original["trees"]
    assert h.batch.requests == []


@pytest.mark.parametrize("path", ["tag", "exact"])
@pytest.mark.parametrize("trusted", [False, True])
async def test_primary_and_exact_runner_digests_require_signed_provenance(
    tmp_path, monkeypatch, path, trusted
):
    """Copied labels cannot authorize a tag or an independently retained digest."""
    h, _, _, _, repository, old, _, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    digest = repository + "@" + old
    verifier = AsyncMock(return_value=trusted)
    h.runner.publication_verifier = verifier
    reasons, inspected = await h.runner.inspect_runner_image(
        digest if path == "exact" else None
    )
    if trusted:
        assert (reasons, inspected) == ([], digest)
    else:
        assert reasons and reasons[0].startswith("runner_image_unverified:")
        assert inspected is None
    verifier.assert_awaited_once_with("gcpbatch", repository, contract, digest)


@pytest.mark.parametrize("path", ["configured", "unsigned_exact", "signed_exact"])
async def test_unsigned_tag_fallback_keeps_exact_inspections_exact(
    tmp_path, monkeypatch, path
):
    """Configured probes may recover a signed digest; exact probes stay exact."""
    h, _, _, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    unsigned, signed = repository + "@" + old, repository + "@" + new
    statuses[new] = 200
    statuses[f"toolchain-{contract}-gcpbatch"] = 200

    async def verified(provider, repo, actual_contract, digest):
        """Only the independently published digest has a signed receipt."""
        assert (provider, repo, actual_contract) == ("gcpbatch", repository, contract)
        return digest == signed

    h.runner.publication_verifier = verified
    reference = {
        "configured": None,
        "unsigned_exact": unsigned,
        "signed_exact": signed,
    }[path]
    reasons, inspected = await h.runner.inspect_runner_image(reference)
    if path == "unsigned_exact":
        assert reasons and reasons[0].startswith("runner_image_unverified:")
        assert inspected is None
    else:
        assert (reasons, inspected) == ([], signed)


async def test_explicit_immutable_configured_pin_keeps_operator_authority(
    tmp_path, monkeypatch
):
    """The configured exact digest itself is immutable operator-selected authority."""
    h, _, _, _, repository, old, _, _ = _fresh_probe_harness(tmp_path, monkeypatch)
    digest = repository + "@" + old
    h.runner._settings = h.runner._settings.model_copy(update={"runner_image": digest})
    h.runner.publication_verifier = AsyncMock(return_value=False)
    assert await h.runner.inspect_runner_image(digest) == ([], digest)
    h.runner.publication_verifier.assert_not_awaited()


async def test_unknown_contract_cannot_authorize_a_fresh_mutable_runner_tag(
    tmp_path, monkeypatch
):
    """A fresh tag inspection cannot verify a publication without its contract."""
    h, _, _, _, _, _, _, _ = _fresh_probe_harness(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest", lambda: None
    )
    reason, digest = await _inspect_reason(h.runner)
    assert reason is not None and reason.startswith("gcpbatch_probe_failed:")
    assert "worker runner contract unavailable" in reason
    assert digest is None
    h.runner.publication_verifier.assert_not_awaited()


async def test_each_fresh_inspection_uses_the_current_publication_verifier(
    tmp_path, monkeypatch
) -> None:
    """A later fresh call can verify the signed replacement and return its pin."""
    h, resolver, _, statuses, repository, old, new, contract = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    h.runner.publication_verifier = None
    statuses[f"toolchain-{contract}-gcpbatch"] = 200
    statuses[new] = 200
    resolver.metadata_for = AsyncMock(
        side_effect=lambda digest: gcp_metadata(
            image_labels(IMAGE_PIN if digest == repository + "@" + old else SAME_PIN)
        )
    )
    reason, digest = await _inspect_reason(h.runner)
    assert reason is not None and "runner_image_behind_contract" in reason
    assert digest is None
    verifier = AsyncMock(return_value=True)
    h.runner.publication_verifier = verifier
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + new
    verifier.assert_awaited_once_with(
        "gcpbatch", repository, contract, repository + "@" + new
    )
    reason, digest = await _inspect_reason(h.runner)
    assert reason is None and digest == repository + "@" + new
    assert verifier.await_count == 2
    assert h.batch.requests == []


async def test_inflight_inspection_uses_its_captured_publication_verifier(
    tmp_path, monkeypatch
) -> None:
    """Trust attached during a probe applies to its next call, not the first."""
    h, resolver, _, statuses, repository, old, new, _ = _fresh_probe_harness(
        tmp_path, monkeypatch
    )
    h.runner.publication_verifier = None
    statuses[f"toolchain-{contract_for(SAME_PIN)}-gcpbatch"] = 200
    statuses[new] = 200
    resolver.metadata_for = AsyncMock(
        side_effect=lambda digest: gcp_metadata(
            image_labels(IMAGE_PIN if digest == repository + "@" + old else SAME_PIN)
        )
    )
    original_fresh = resolver.fresh_digest_for
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_fresh(reference):
        """Pause the configured-tag lookup until the verifier is attached."""
        if reference == h.runner.runner_image_reference:
            entered.set()
            await release.wait()
            return repository + "@" + old
        return await original_fresh(reference)

    monkeypatch.setattr(resolver, "fresh_digest_for", delayed_fresh)
    older = asyncio.create_task(_inspect_reason(h.runner))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        verifier = AsyncMock(return_value=True)
        h.runner.publication_verifier = verifier
    finally:
        release.set()
    old_reason, old_digest = await older
    assert old_reason is not None and "runner_image_behind_contract" in old_reason
    assert old_digest is None
    verifier.assert_not_awaited()
    new_reason, new_digest = await _inspect_reason(h.runner)
    assert new_reason is None and new_digest == repository + "@" + new
    verifier.assert_awaited_once()


async def test_task_secrets_cross_the_secret_payload_and_stay_out_of_repr(
    tmp_path: Path,
) -> None:
    """The lane writes them to Secret Manager only; the VM restores them."""
    from ge_core.gcp_batch.runner import _build_spec, resolve_job_config

    token = "hf_" + "Kq3Zr8Tn" * 5
    h = Harness(tmp_path)
    spec = h.spec().model_copy(update={"task_secrets": {"HF_TOKEN": token}})
    await h.launch(spec)

    secret_id = f"ge-job-{spec.job_id}"
    raw = h.secrets.payloads[secret_id]
    payload = SecretPayload.model_validate_json(raw)
    assert payload.task_secrets == {"HF_TOKEN": token}
    assert token not in repr(payload)
    for phase in (BatchPhase.AGENT, BatchPhase.GRADER):
        manifest_raw = await h.named.read(manifest_object(spec.job_id, phase))
        assert token not in manifest_raw.decode()
        manifest = PhaseManifest.model_validate_json(manifest_raw)
        config = resolve_job_config(
            manifest, bundle_root=tmp_path / "b", source_root=tmp_path / "s"
        )
        assert _build_spec(manifest, config, payload).task_secrets == {
            "HF_TOKEN": token
        }


def test_phase_request_uses_another_projects_settings(tmp_path: Path) -> None:
    """An independent project supplies the phase image, bucket and VM identity."""
    settings = batch_settings(
        project="other-proj-123",
        region="us-central1",
        bucket="other-proj-output",
        runner_image="us-central1-docker.pkg.dev/other-proj-123/ge/runner:stable",
        runner_service_account="runner@other-proj-123.iam.gserviceaccount.com",
        network="other-network",
        subnetwork="other-subnet",
        events_topic="projects/other-proj-123/topics/batch-events",
    )
    request = Harness(tmp_path, settings=settings).runner._job_request(
        uuid4(),
        BatchPhase.AGENT,
        secret_version="version",
        machine_type="e2-standard-4",
        boot_image="other-image",
        provisioning_model="STANDARD",
    )
    assert request.args[4:8] == [
        "--bucket",
        "other-proj-output",
        "--project",
        "other-proj-123",
    ]
    assert request.image == "us-central1-docker.pkg.dev/other-proj-123/ge/runner:stable"
    assert request.service_account == "runner@other-proj-123.iam.gserviceaccount.com"
    assert request.network == "global/networks/other-network"
    assert request.subnetwork == "regions/us-central1/subnetworks/other-subnet"
    assert request.region == "us-central1"
    assert request.notification_topic == "projects/other-proj-123/topics/batch-events"
