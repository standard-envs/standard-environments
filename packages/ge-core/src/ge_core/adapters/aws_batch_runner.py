"""AWS Batch orchestration on immediately acquired, single-use EC2 hosts."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from botocore.exceptions import ClientError
from pydantic import TypeAdapter

from ge_core import build_info
from ge_core.adapters.s3_storage import S3Storage, copy_bundle
from ge_core.aws_batch.capacity import AllocationJournal, CapacityAcquirer
from ge_core.aws_batch.client import AwsClients, AwsFleetClient, regional_capacity
from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
from ge_core.aws_batch.image_schema import read_runner_image_labels
from ge_core.aws_batch.journal import S3AllocationJournal
from ge_core.aws_batch.models import (
    MANUAL_RETRY_REASONS,
    AllocationIntent,
    AwsBatchSettings,
    RegionConfig,
    Resources,
)
from ge_core.aws_batch.objects import S3NamedObjectStore
from ge_core.aws_batch.registry_credentials import (
    RegistryCredentials,
    WorkerTokenSource,
)
from ge_core.batch_scratch import discard_phase_trees, extract_phase_tree
from ge_core.bundle import digest_from_bundle_path
from ge_core.gcp_batch.egress import require_workload_image_names, sidecar_local_name
from ge_core.gcp_batch.manifest import (
    BUILT_AT_LABEL,
    SOURCE_BRANCH_LABEL,
    SOURCE_COMMIT_LABEL,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    done_object,
    manifest_object,
)
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.gcp_batch.registry import (
    ImageMissingError,
    ImageResolveError,
    ImageResolver,
    RegistryImageResolver,
)
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR
from ge_core.models.sandbox_images import require_registry_digest
from ge_core.ports.model_gateway import ModelRoute
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.ports.storage import ObjectStorage
from ge_core.runner_code import CodeBundleUnavailable, RunnerCode
from ge_core.runner_contract import (
    READINESS_CACHE_TTL_SECONDS,
    contract_mismatch_reason,
    image_contract_digest,
    worker_runner_contract_digest,
)
from ge_core.runner_images import (
    PublicationVerifier,
    RunnerPreparationPending,
    compatible_publication,
    prepare_before_launch,
    provider_reason,
)
from ge_core.runner_publications import RunnerPublicationConfigurationError

_TERMINAL = {"SUCCEEDED", "FAILED", "STOPPED"}
#: 233c review round 1: a module attribute, not `time.monotonic` inline, so
#: tests can monkeypatch the readiness-cache clock without touching real time.
_monotonic = time.monotonic


@dataclass
class ReconcileReport:
    deleted_jobs: list[str] = field(default_factory=list)
    deleted_secrets: list[str] = field(default_factory=list)
    released_instances: list[str] = field(default_factory=list)
    #: Allocation and job ids whose sweep raised; the others still ran.
    failed: list[str] = field(default_factory=list)


logger = logging.getLogger(__name__)
#: Where a region\'s digest-pinned runner image is configured (233c-1 review #5).
_AWS_RUNNER_IMAGE_SETTING = (
    "the region's runner_image in GE_AWSBATCH (regenerate with "
    "`scripts/aws_batch_estate.py outputs`)"
)


def _digest_of(image: str) -> str:
    """233a review #4: the `sha256:...` half of `repo@digest` -- the same
    digest replicated to two regions' ECRs must dedupe by this, not the URL."""
    return image.rpartition("@")[2] or image


def _unique_runner_images(
    regions: Mapping[str, RegionConfig],
) -> Iterator[tuple[str, str, str]]:
    """One `(region, runner_image, digest)` per distinct image digest (233b
    review): admission can place a job in any enabled region, not only home,
    so every region's image needs the schema check -- but regions sharing one
    digest cost a single ECR fetch rather than one per region."""
    seen: set[str] = set()
    for region in sorted(regions):
        digest = regions[region].runner_image.rpartition("@")[2]
        if digest and digest not in seen:
            seen.add(digest)
            yield region, regions[region].runner_image, digest


class AwsBatchRunner:
    materialises_remote_bundles = True

    def __init__(
        self,
        work_dir: Path,
        *,
        settings: AwsBatchSettings,
        storage: ObjectStorage,
        clients: AwsClients | None = None,
        journal: AllocationJournal | None = None,
        code: RunnerCode | None = None,
    ) -> None:
        self.work_dir, self.settings, self.storage = Path(work_dir), settings, storage
        self._code = code or RunnerCode()
        self.clients = clients or AwsClients(settings)
        self.fleet = AwsFleetClient(self.clients)
        self.regions = {r.region: r for r in settings.regions if r.enabled}
        self.home = self.regions.get(settings.home_region)
        self._original_images = {
            name: config.runner_image for name, config in self.regions.items()
        }
        self._prepared_definitions: dict[tuple[str, str, str], str] = {}
        self.publication_verifier: PublicationVerifier | None = None
        self._handles: dict[UUID, AwsBatchHandle] = {}
        self._allocation_journal = journal
        self._image_checked = False
        #: 233a review #4: per enabled region -- regions may pin different
        #: digests. {digest, source_commit, source_branch, built_at} each.
        self.runner_image_info: dict[str, dict[str, str | None]] = {}
        #: 233a review #3: gate the INFO/WARNING lines per digest, not per call.
        self._provenance_logged: set[str] = set()
        self._provenance_warned: set[str] = set()
        #: 233a review round 3 #2: digests whose malformed-label WARNING
        #: has already been logged.
        self._provenance_invalid_logged: set[str] = set()
        #: 233c: digests whose "contract side unknown" INFO line has
        #: already been logged.
        self._contract_unknown_logged: set[str] = set()
        #: 233c review round 1: (expiry, reasons) for `contract_reasons()`'s
        #: own read-only probe -- a readiness poll must not add a per-request
        #: registry round trip.
        self._contract_reasons_cache: tuple[float, list[str]] | None = None
        #: One token source per lane: every registry read and mint shares its
        #: cached pull token instead of impersonating the puller again.
        self._token_source = (
            WorkerTokenSource(settings.registry.puller_service_account)
            if settings.registry is not None
            else None
        )
        self.registry_credentials = (
            RegistryCredentials(self.clients, mint=self._token_source)
            if self._token_source is not None
            else None
        )

    @property
    def allocation_journal(self) -> AllocationJournal:
        if self._allocation_journal is None:
            self._allocation_journal = S3AllocationJournal(self._control())
        return self._allocation_journal

    @allocation_journal.setter
    def allocation_journal(self, journal: AllocationJournal) -> None:
        self._allocation_journal = journal

    def _named(self, region: str, prefix: str = "control") -> S3NamedObjectStore:
        return S3NamedObjectStore(
            self.regions[region].bucket,
            client=self.clients.get("s3", region),
            prefix=prefix,
        )

    def _cas(self, region: str, prefix: str) -> S3Storage:
        return S3Storage(
            self.regions[region].bucket,
            client=self.clients.get("s3", region),
            prefix=prefix,
        )

    def _control(self) -> S3NamedObjectStore:
        if self.home is None:
            raise ValueError("AWS home-region estate is not ready")
        return self._named(self.home.region)

    def job_dir(self, job_id: UUID) -> Path:
        return self.work_dir / str(job_id)

    def _output(self, job_id: UUID, phase: BatchPhase = BatchPhase.GRADER) -> Path:
        return self.job_dir(job_id) / phase.value / LOCAL_JOBS_SUBDIR / str(job_id)

    def _local_save(self, typed: AwsBatchHandle) -> None:
        root = self.job_dir(typed.job_id)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / "handle.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(typed.model_dump_json())
        temporary.chmod(0o600)
        temporary.replace(path)
        self._handles[typed.job_id] = typed

    async def _save(self, typed: AwsBatchHandle) -> None:
        await self._control().write(
            f"jobs/{typed.job_id}/handle.json", typed.model_dump_json().encode()
        )
        self._local_save(typed)

    def _handle(self, typed: AwsBatchHandle) -> RunHandle:
        return RunHandle(
            job_id=typed.job_id,
            status=typed.terminal_status or RunStatus.RUNNING,
            external_ref=typed.model_dump_json(),
            output_dir=self._output(
                typed.job_id,
                BatchPhase.AGENT
                if (
                    typed.agent.harbor_status
                    and typed.agent.harbor_status != RunStatus.SUCCEEDED.value
                )
                else BatchPhase.GRADER,
            ),
            started_at=typed.agent.created_at,
            error=typed.error,
            failure_stage=typed.failure_stage,
            failure_reason=typed.failure_reason,
            failure_retryable=typed.failure_retryable,
        )

    def read_handle(self, job_id: UUID) -> RunHandle | None:
        path = self.job_dir(job_id) / "handle.json"
        if not path.exists():
            return None
        return self._handle(AwsBatchHandle.model_validate_json(path.read_text()))

    async def _load(self, job_id: UUID) -> AwsBatchHandle | None:
        try:
            raw = await self._control().read(f"jobs/{job_id}/handle.json")
        except NamedObjectMissing:
            return None
        typed = AwsBatchHandle.model_validate_json(raw)
        if typed.job_id != job_id:
            raise ValueError("AWS handle belongs to a different job")
        self._local_save(typed)
        return typed

    async def ensure_ready(self) -> None:
        if reasons := self.settings.missing():
            raise ValueError("; ".join(reasons))
        await self.clients.check_account()
        self._control()
        if self.registry_credentials is not None:
            for region in self.regions.values():
                await self.registry_credentials.ensure(
                    region.region, region.registry_secret_arn
                )
        if not self._image_checked:
            # Refuse a runner image whose toolchain disagrees, the way the
            # GCP lane does before launch.
            assert self._token_source is not None
            source = self._token_source

            async def token() -> str:
                return (await source()).value

            images = RegistryImageResolver(token=token)
            # 233b: every enabled region's image is read once per digest, and
            # 233a: those labels feed provenance with no second read.
            labels_by_digest = await self._adopt_publications(images)
            provider_reasons = self._provider_reasons
            await self._surface_runner_image_provenance(labels_by_digest)
            mismatches = provider_reasons + [
                reason
                for entry in self.runner_image_info.values()
                if (reason := entry.get("contract_mismatch")) is not None
            ]
            if mismatches:
                raise ValueError("; ".join(mismatches))
            # An unreadable registry fails open for this call only.
            self._image_checked = None not in labels_by_digest.values()

    @property
    def runner_image_reference(self) -> str:
        """Preparation requires one configured repository across enabled regions."""
        from ge_core.runner_images import repository_of

        references = list(self._original_images.values())
        if len({repository_of(reference) for reference in references}) != 1:
            raise ValueError("AWS runner regions must share a runner image repository")
        return references[0]

    def adopt_runner_image(self, reference: str) -> None:
        """Select the verified digest for every enabled region in this worker."""
        self.regions = {
            name: config.model_copy(update={"runner_image": reference})
            for name, config in self.regions.items()
        }
        self.home = self.regions.get(self.settings.home_region)
        self._image_checked = False
        self._contract_reasons_cache = None

    async def _adopt_publications(
        self, images: ImageResolver, *, refresh: bool = False
    ) -> dict[str, dict[str, str] | None]:
        """Read each image once, reusing compatible contract publications."""
        wanted = await asyncio.to_thread(worker_runner_contract_digest)
        provider_reasons: list[str] = []
        providers: dict[str, str | None] = {}
        labels_by_digest: dict[str, dict[str, str] | None] = {}
        publications: dict[str, str | None] = {}
        for name, config in list(self.regions.items()):
            digest = _digest_of(config.runner_image)
            if digest not in labels_by_digest:
                try:
                    if refresh:
                        resolve = getattr(images, "fresh_digest_for", None)
                        if resolve is None:
                            raise ImageResolveError(
                                "runner image fresh resolution unavailable"
                            )
                        await resolve(config.runner_image)
                    labels_by_digest[digest] = await read_runner_image_labels(
                        images, config.runner_image
                    )
                except ImageMissingError:
                    labels_by_digest[digest] = {}
                    providers[digest] = f"runner_image_missing: {config.runner_image}"
            labels = labels_by_digest[digest]
            if labels is None:
                if refresh:
                    raise ImageResolveError(
                        f"runner image metadata unreadable: {config.runner_image}"
                    )
                continue
            if digest not in providers:
                providers[digest] = await provider_reason(
                    images, config.runner_image, "awsbatch", refresh=refresh
                )
            if image_contract_digest(labels) == wanted and not providers[digest]:
                continue
            if digest not in publications:
                publications[digest] = await compatible_publication(
                    images,
                    config.runner_image,
                    "awsbatch",
                    contract=wanted,
                    publication_verifier=self.publication_verifier,
                    refresh=refresh,
                )
            candidate = publications[digest]
            if candidate is not None:
                selected = _digest_of(candidate)
                if selected not in labels_by_digest:
                    labels_by_digest[selected] = await read_runner_image_labels(
                        images, candidate
                    )
                if refresh and labels_by_digest[selected] is None:
                    raise ImageResolveError(
                        f"runner image metadata unreadable: {candidate}"
                    )
                self.regions[name] = config.model_copy(
                    update={"runner_image": candidate}
                )
                self._image_checked = False
            elif (reason := providers[digest]) and reason not in provider_reasons:
                provider_reasons.append(reason)
        self.home = self.regions.get(self.settings.home_region)
        self._provider_reasons = provider_reasons
        return {
            _digest_of(config.runner_image): labels_by_digest[
                _digest_of(config.runner_image)
            ]
            for config in self.regions.values()
        }

    async def _phase_definition(self, config: RegionConfig, phase: BatchPhase) -> str:
        """A selected image needs a definition revision that actually runs it."""
        original = (
            config.agent_definition
            if phase is BatchPhase.AGENT
            else config.grader_definition
        )
        if config.runner_image == self._original_images[config.region]:
            return original
        key = (config.region, original, config.runner_image)
        if key in self._prepared_definitions:
            return self._prepared_definitions[key]
        response = await self.clients.call(
            "batch",
            config.region,
            "describe_job_definitions",
            jobDefinitions=[original],
        )
        definition = response["jobDefinitions"][0]
        properties = {**definition["containerProperties"], "image": config.runner_image}
        name = (
            definition["jobDefinitionName"][:100]
            + "-ge-"
            + config.runner_image.rsplit(":", 1)[-1][:16]
        )
        # Preserve the estate's roles, network, mounts and execution policy.
        fields = (
            "type",
            "parameters",
            "retryStrategy",
            "timeout",
            "platformCapabilities",
            "propagateTags",
            "tags",
        )
        desired = {
            "containerProperties": properties,
            **{k: definition[k] for k in fields if k in definition},
        }
        # Restarting a worker reuses a matching revision rather than registering again.
        token: str | None = None
        while True:
            response = await self.clients.call(
                "batch",
                config.region,
                "describe_job_definitions",
                jobDefinitionName=name,
                status="ACTIVE",
                **({"nextToken": token} if token else {}),
            )
            for existing in response.get("jobDefinitions", []):
                if all(existing.get(key) == value for key, value in desired.items()):
                    arn = existing["jobDefinitionArn"]
                    self._prepared_definitions[key] = arn
                    return arn
            token = response.get("nextToken")
            if not token:
                break
        registered = await self.clients.call(
            "batch",
            config.region,
            "register_job_definition",
            jobDefinitionName=name,
            **desired,
        )
        self._prepared_definitions[key] = registered["jobDefinitionArn"]
        return registered["jobDefinitionArn"]

    async def _surface_runner_image_provenance(
        self, by_digest: dict[str, dict[str, str] | None]
    ) -> None:
        """233a: one entry per enabled region, keyed by digest; `by_digest` holds the
        schema check's labels (None = failed read sentinel) so nothing is read twice."""
        info: dict[str, dict[str, str | None]] = {}
        #: 233c: hashed once for the whole call, not once per region; kept
        #: off the event loop like the other git probes here (#5).
        worker_contract = await asyncio.to_thread(worker_runner_contract_digest)
        for region_name, config in self.regions.items():
            image = config.runner_image
            digest = _digest_of(image)
            labels = by_digest[digest]
            if labels is None:
                continue
            info[region_name] = await self._provenance_entry(
                image, labels, worker_contract
            )
        self.runner_image_info = info

    async def _provenance_entry(
        self, image: str, labels: dict[str, str], worker_contract: str | None
    ) -> dict[str, str | None]:
        """Log the INFO/WARNING lines at most once per digest (review #3),
        not per reference -- regions sharing a digest must not double-log.
        Git probes run off the event loop (#5)."""
        digest = _digest_of(image)
        raw_commit = labels.get(SOURCE_COMMIT_LABEL)
        image_commit = build_info.validate_commit(raw_commit)
        # 233a review round 3 #2: a malformed label is unreadable provenance,
        # never a value that reaches a git call.
        if (
            raw_commit is not None
            and image_commit is None
            and digest not in self._provenance_invalid_logged
        ):
            self._provenance_invalid_logged.add(digest)
            logger.warning(
                "runner image %s has a malformed ge.source_commit label: %r",
                image,
                raw_commit,
            )
        built_at = labels.get(BUILT_AT_LABEL)
        if digest not in self._provenance_logged:
            self._provenance_logged.add(digest)
            logger.info(
                "runner image %s built from %s at %s",
                image,
                image_commit or "unknown",
                built_at or "unknown",
            )
        worker_commit = await asyncio.to_thread(build_info.worker_source_commit)
        warning = await asyncio.to_thread(
            build_info.provenance_warning, image_commit, worker_commit
        )
        if warning is not None and digest not in self._provenance_warned:
            self._provenance_warned.add(digest)
            logger.warning("%s: %s", image, warning)
        image_contract = image_contract_digest(labels)
        if worker_contract is None and digest not in self._contract_unknown_logged:
            self._contract_unknown_logged.add(digest)
            logger.info("runner contract not compared for %s: worker unknown", image)
        return {
            "digest": image,
            "source_commit": image_commit,
            "source_branch": labels.get(SOURCE_BRANCH_LABEL),
            "built_at": built_at,
            "contract_mismatch": contract_mismatch_reason(
                image_digest=image,
                image_contract=image_contract,
                worker_contract=worker_contract,
                source_commit=image_commit,
                built_at=built_at,
                configured_reference=image,
                reference_setting=_AWS_RUNNER_IMAGE_SETTING,
            ),
        }

    async def contract_reasons(self, *, refresh: bool = False) -> list[str]:
        """Cache readiness probes unless preparation requests fresh image metadata."""
        now = _monotonic()
        cached = self._contract_reasons_cache
        if not refresh and cached is not None and cached[0] > now:
            return cached[1]
        reasons = await self._probe_contract_reasons(refresh=refresh)
        self._contract_reasons_cache = (now + READINESS_CACHE_TTL_SECONDS, reasons)
        return reasons

    async def _probe_contract_reasons(self, *, refresh: bool = False) -> list[str]:
        """Fresh preparation holds when a digest's metadata cannot be read."""
        if self.settings.registry is None:
            return []
        try:
            source = self._token_source
            assert source is not None

            async def token() -> str:
                return (await source()).value

            images = RegistryImageResolver(token=token)
            worker_contract = await asyncio.to_thread(worker_runner_contract_digest)
            reasons: list[str] = []
            labels_by_digest = await self._adopt_publications(images, refresh=refresh)
            reasons.extend(self._provider_reasons)
            for _, runner_image, digest in _unique_runner_images(self.regions):
                labels = labels_by_digest[digest]
                if labels is None or f"runner_image_missing: {runner_image}" in reasons:
                    continue
                if worker_contract is None:
                    if digest not in self._contract_unknown_logged:
                        self._contract_unknown_logged.add(digest)
                        logger.info(
                            "runner contract not compared for %s: worker unknown",
                            runner_image,
                        )
                    continue
                reason = contract_mismatch_reason(
                    image_digest=runner_image,
                    image_contract=image_contract_digest(labels),
                    worker_contract=worker_contract,
                    source_commit=build_info.validate_commit(
                        labels.get(SOURCE_COMMIT_LABEL)
                    ),
                    built_at=labels.get(BUILT_AT_LABEL),
                    configured_reference=runner_image,
                    reference_setting=_AWS_RUNNER_IMAGE_SETTING,
                )
                if reason is not None:
                    reasons.append(reason)
            return reasons
        except RunnerPublicationConfigurationError as exc:
            return [f"runner_publication_configuration: {exc}"]
        except Exception as exc:  # Codex review round 1 #2: never 500 readiness
            logger.warning(
                "awsbatch contract probe failed: %s: %s", type(exc).__name__, exc
            )
            return [f"awsbatch_probe_failed: {type(exc).__name__}: {exc}"]

    async def admit(
        self,
        group_id: UUID,
        jobs: dict[UUID, Resources],
        *,
        phase: str = "agent",
        deadline: datetime | None = None,
    ) -> dict[UUID, dict]:
        await self.ensure_ready()
        latest = datetime.now(UTC) + timedelta(
            seconds=self.settings.acquisition_seconds
        )
        deadline = min(deadline, latest) if deadline is not None else latest
        groups: dict[str, list[UUID]] = {}
        known: dict[UUID, dict[str, Any]] = {}
        semaphore = asyncio.Semaphore(self.settings.api_concurrency)

        async def lookup(job_id: UUID) -> dict | None:
            async with semaphore:
                return await self._existing_allocation(job_id, phase)

        existing_records = await asyncio.gather(*(lookup(job_id) for job_id in jobs))
        for (job_id, resources), existing in zip(
            jobs.items(), existing_records, strict=True
        ):
            if existing is not None:
                known[job_id] = existing
                continue
            groups.setdefault(resources.model_dump_json(), []).append(job_id)

        async def acquire(raw: str, selected: list[UUID]) -> dict[UUID, dict]:
            resources = Resources.model_validate_json(raw)

            async def inspect(region: str):
                async with semaphore:
                    try:
                        async with asyncio.timeout(
                            min(5, self.settings.acquisition_seconds)
                        ):
                            return await regional_capacity(
                                self.clients, region, resources
                            )
                    except Exception as exc:  # noqa: BLE001 - one region must not sink the rest
                        logger.error(
                            "regional inspection of %s failed for group %s: %s: %s",
                            region,
                            group_id,
                            getattr(exc, "response", {}).get("Error", {}).get("Code")
                            or type(exc).__name__,
                            exc,
                        )
                        return None

            candidates = (
                await asyncio.gather(*(inspect(r) for r in self.regions))
                if datetime.now(UTC) < deadline
                else []
            )
            journal = self.allocation_journal
            acquirer = CapacityAcquirer(
                self.fleet,
                journal,
                seconds=self.settings.acquisition_seconds,
                home_region=self.settings.home_region,
            )
            result = await acquirer.acquire(
                group_id,
                selected,
                resources,
                [c for c in candidates if c is not None],
                phase=phase,
                deadline=deadline,
            )
            allocated: dict[UUID, dict[str, Any]] = {}
            now = datetime.now(UTC).isoformat()
            for job_id in selected:
                assignment = result.assignments.get(job_id)
                allocated[job_id] = (
                    {
                        "status": "acquired",
                        "region": assignment[0],
                        "instance_id": assignment[1],
                        "created_at": now,
                        "resources": resources.model_dump(),
                    }
                    if assignment
                    else {
                        "status": "unknown" if job_id in result.unknown else "refused",
                        "reason": result.unknown_reasons.get(
                            job_id, "capacity_unavailable"
                        ),
                    }
                )
                allocated[job_id]["allocation_id"] = (
                    str(result.allocation_ids[job_id])
                    if job_id in result.allocation_ids
                    else None
                )

            async def persist(job_id: UUID) -> None:
                async with semaphore:
                    await persist_one(job_id)

            async def persist_one(job_id: UUID) -> None:
                assignment = result.assignments.get(job_id)
                if assignment:
                    await self._control().create(
                        f"hosts/{assignment[1]}/reservation.json",
                        json.dumps(
                            {
                                "region": assignment[0],
                                "phase": phase,
                                "vcpus": resources.vcpus,
                                "created_at": now,
                            }
                        ).encode(),
                    )
                await self._control().write(
                    f"jobs/{job_id}/{phase}/allocation.json",
                    json.dumps(allocated[job_id]).encode(),
                )

            await asyncio.gather(*(persist(job_id) for job_id in selected))
            return allocated

        results = await asyncio.gather(
            *(acquire(raw, selected) for raw, selected in groups.items())
        )
        return known | {
            job_id: allocation
            for group in results
            for job_id, allocation in group.items()
        }

    async def _existing_allocation(self, job_id: UUID, phase: str) -> dict | None:
        intent = await self.allocation_journal.lookup(job_id, phase)
        if intent is not None:
            ordinal = intent.slot_ids.index(job_id)
            timely = (
                intent.settled_at is not None and intent.settled_at <= intent.deadline
            )
            known = timely and intent.state in {"acquired", "partial"}
            acquired = known and ordinal < len(intent.instance_ids)
            record = {
                "allocation_id": str(intent.id),
                "region": intent.region,
                "created_at": (
                    intent.settled_at
                    or intent.deadline
                    - timedelta(seconds=self.settings.acquisition_seconds)
                ).isoformat(),
                "resources": intent.resources.model_dump(),
                "status": "acquired"
                if acquired
                else "refused"
                if known or intent.state == "released"
                else "unknown",
            }
            if acquired:
                record["instance_id"] = intent.instance_ids[ordinal]
            elif record["status"] == "unknown":
                record["reason"] = await self._recorded_reason(job_id, phase)
            return record
        try:
            return json.loads(
                await self._control().read(f"jobs/{job_id}/{phase}/allocation.json")
            )
        except NamedObjectMissing:
            try:
                intent = json.loads(
                    await self._control().read(
                        f"jobs/{job_id}/{phase}/acquisition.json"
                    )
                )
            except NamedObjectMissing:
                intent = None
            if intent:
                return {
                    **intent,
                    "status": "unknown",
                    "created_at": (
                        datetime.fromisoformat(intent["deadline"])
                        - timedelta(seconds=self.settings.acquisition_seconds)
                    ).isoformat(),
                }
            return None

    async def _recorded_reason(self, job_id: UUID, phase: str) -> str:
        """The journal row cannot hold the AWS error code; admit's record does."""
        try:
            recorded = json.loads(
                await self._control().read(f"jobs/{job_id}/{phase}/allocation.json")
            )
        except NamedObjectMissing:
            return "capacity_unavailable"
        return recorded.get("reason", "capacity_unavailable")

    async def _allocation(
        self, job_id: UUID, resources: Resources, phase: str = "agent"
    ) -> dict:
        existing = await self._existing_allocation(job_id, phase)
        if existing is not None:
            return existing
        return (await self.admit(job_id, {job_id: resources}, phase=phase))[job_id]

    async def submit(self, spec: JobSpec) -> RunHandle:
        require_workload_image_names(spec.environment_kwargs.get("images", {}))
        await self.ensure_ready()
        existing = await self._load(spec.job_id)
        if existing and (existing.staged or existing.terminal_status):
            return self._handle(existing)
        resources = Resources.model_validate(spec.environment_kwargs["resources"])
        allocation = await self._allocation(spec.job_id, resources)
        region = allocation.get("region", self.settings.home_region)
        record = AwsPhaseRecord(
            region=region,
            bucket=self.regions[region].bucket,
            instance_id=allocation.get("instance_id", ""),
            allocation_id=allocation.get("allocation_id") or uuid4(),
            allocation_status=allocation["status"],
        )
        if allocation.get("created_at"):
            record.created_at = datetime.fromisoformat(allocation["created_at"])
        if record.instance_id and record.allocation_status == "acquired":
            # 229a #4: the fleet already granted a host; sandbox_stage() must
            # see BOOTING, not ACQUIRING_CAPACITY, through PENDING/RUNNABLE.
            record.granted_at = record.created_at
        typed = existing or AwsBatchHandle(
            job_id=spec.job_id, resources=resources, agent=record
        )
        record = typed.agent
        region = record.region
        if record.instance_id:
            await self._control().create(
                f"hosts/{record.instance_id}/reservation.json",
                json.dumps(
                    {
                        "region": region,
                        "phase": "agent",
                        "vcpus": resources.vcpus,
                        "created_at": record.created_at.isoformat(),
                    }
                ).encode(),
            )
        await self._save(typed)
        if allocation["status"] != "acquired":
            reason = allocation.get("reason", "capacity_unavailable")
            if allocation["status"] == "unknown" and reason == "capacity_unavailable":
                typed.error = (
                    "AWS acquisition outcome is unknown; reconciliation required"
                )
                await self._save(typed)
                return self._handle(typed)
            if allocation["status"] == "unknown":
                return await self._fail(
                    typed, reason, error=f"AWS rejected the acquisition: {reason}"
                )
            return await self._fail(typed, reason)
        agent = copy.deepcopy(spec.harbor_job_config)
        digests = []
        for task in agent.get("tasks", []):
            digest = digest_from_bundle_path(task["path"])
            if digest is None:
                raise ValueError("AWS tasks require a stored bundle digest")
            digests.append(digest)
            task["path"] = TASK_PATH_SCHEME + digest
            await copy_bundle(self.storage, self._cas(region, "inputs"), digest)
        if not digests:
            raise ValueError("AWS job has no task bundles")
        agent.pop("source_jobs", None)
        agent["verifier"] = {**agent.get("verifier", {}), "disable": True}
        grader = copy.deepcopy(agent)
        grader["verifier"].pop("disable", None)
        grader.pop("agents", None)
        grader.pop("n_attempts", None)
        grader["source_jobs"] = [
            {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
        ]
        frozen_images = dict(spec.environment_kwargs.get("images", {}))
        assert self.settings.registry is not None
        try:
            images = {
                ref: require_registry_digest(image, self.settings.registry.repository)
                for ref, image in frozen_images.items()
            }
            images[sidecar_local_name()] = require_registry_digest(
                self.regions[region].egress_sidecar_image,
                self.settings.registry.repository,
            )
        except ValueError:
            return await self._fail(typed, "task_images_unavailable")
        for phase, config, payload in (
            (
                BatchPhase.AGENT,
                agent,
                SecretPayload(
                    credential=spec.credential,
                    litellm_key=spec.litellm_key,
                    gateway_runtime=spec.gateway_runtime,
                ),
            ),
            (
                BatchPhase.GRADER,
                grader,
                SecretPayload(
                    judge_credential=spec.judge_credential,
                    litellm_key=spec.litellm_key,
                    gateway_runtime=spec.gateway_runtime,
                ),
            ),
        ):
            manifest = PhaseManifest(
                job_id=spec.job_id,
                phase=phase,
                harbor_job_config=config,
                task_archive_digests=digests,
                task_cas=CasLocation(
                    bucket=record.bucket, project=self.settings.account_id
                ),
                extra_env=spec.extra_env,
                images=images,
                submitted_by=spec.submitted_by,
                model_route=TypeAdapter(ModelRoute).dump_python(
                    spec.model_route, mode="json"
                )
                if spec.model_route is not None and phase is BatchPhase.AGENT
                else None,
                gateway_channel=config.get("gateway_channel"),
            )
            await self._named(region).write(
                manifest_object(spec.job_id, phase), manifest.model_dump_json().encode()
            )
            await self._secret(spec.job_id, phase, region, payload)
        typed.staged = True
        # 229a #5: a large first-run bundle can spend most of the startup
        # budget in copy_bundle above; the deadline starts once this is done.
        typed.agent.staged_at = datetime.now(UTC)
        await self._save(typed)
        return self._handle(typed)

    async def _secret(
        self, job_id: UUID, phase: BatchPhase, region: str, payload: SecretPayload
    ) -> str:
        name = f"ge/awsbatch/{job_id}/{phase.value}"
        try:
            response = await self.clients.call(
                "secretsmanager",
                region,
                "create_secret",
                Name=name,
                SecretString=payload.model_dump_json(),
                Tags=[{"Key": "ge:managed", "Value": "awsbatch"}],
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceExistsException":
                raise
            # PR 248r7 PRRT_...tEN8: a staging retry must refresh material
            # that may have rotated since the first attempt, not describe it.
            response = await self.clients.call(
                "secretsmanager",
                region,
                "put_secret_value",
                SecretId=name,
                SecretString=payload.model_dump_json(),
            )
        return response["ARN"]

    async def _fail(
        self, typed: AwsBatchHandle, reason: str, *, error: str | None = None
    ) -> RunHandle:
        typed.failure_stage, typed.failure_reason = typed.phase.value, reason
        typed.failure_retryable = reason in MANUAL_RETRY_REASONS
        typed.error = error or reason
        typed.terminal_status = RunStatus.FAILED
        await self._save(typed)
        await self._stop(typed, reason)
        return self._handle(typed)

    async def _stop(self, typed: AwsBatchHandle, reason: str) -> None:
        for phase, record in (
            (BatchPhase.AGENT, typed.agent),
            (BatchPhase.GRADER, typed.grader),
        ):
            if record is None:
                continue
            await self._named(record.region).delete(
                f"jobs/{typed.job_id}/{phase.value}/grant.json"
            )
            if record.submission_intended:
                await self._discover_submissions(typed, phase, record)
            for job_id in [record.job_name, *record.duplicate_job_ids]:
                if job_id:
                    await self.clients.call(
                        "batch",
                        record.region,
                        "terminate_job",
                        jobId=job_id,
                        reason=reason,
                    )
            retired: bool | None = None
            if record.instance_id:
                retired = await self._retire_instance(
                    typed, phase, record, record.instance_id
                )
            if (
                record.reserved_instance_id
                and record.reserved_instance_id != record.instance_id
            ):
                spare = await self._retire_instance(
                    typed, phase, record, record.reserved_instance_id
                )
                retired = spare if retired is None else retired and spare
            if retired:
                # 229a #1: persist what retirement proved, or a stop that
                # outlives AWS's record aging leaves runtime_state UNKNOWN
                # forever (`terminated` false, `state` never terminal).
                record.terminated = True
                if record.state not in _TERMINAL:
                    record.state = "STOPPED"
        await self._save(typed)

    async def _retire_instance(
        self,
        typed: AwsBatchHandle,
        phase: BatchPhase,
        record: AwsPhaseRecord,
        instance_id: str,
    ) -> bool:
        name = f"hosts/{instance_id}/lease.json"
        try:
            claim = json.loads(await self._control().read(name))
        except NamedObjectMissing:
            pool = self.regions[record.region].pool(typed.resources.vcpus)
            if pool is None:
                return False
            cluster = (
                pool.agent_cluster if phase is BatchPhase.AGENT else pool.grader_cluster
            )
            found = await self.clients.call(
                "ecs",
                record.region,
                "list_container_instances",
                cluster=cluster,
                filter=f"ec2InstanceId == {instance_id}",
            )
            arns = found.get("containerInstanceArns", [])
            if arns:
                view = await self.clients.call(
                    "ecs",
                    record.region,
                    "describe_container_instances",
                    cluster=cluster,
                    containerInstances=arns,
                )
                if any(
                    i.get("runningTasksCount", 0) or i.get("pendingTasksCount", 0)
                    for i in view.get("containerInstances", [])
                ):
                    return False
                await self.clients.call(
                    "ecs",
                    record.region,
                    "update_container_instances_state",
                    cluster=cluster,
                    containerInstances=arns,
                    status="DRAINING",
                )
            if not await self._control().create(name, b'{"retired":true}'):
                return False
            claim = {"retired": True}
        if not claim.get("retired") and claim != {
            "job_id": str(typed.job_id),
            "phase": phase.value,
        }:
            return False
        await self.fleet.terminate(record.region, [instance_id])
        return True

    async def _delete_secrets(self, typed: AwsBatchHandle) -> list[str]:
        deleted = []
        locations = {(typed.agent.region, "agent"), (typed.agent.region, "grader")}
        if typed.grader:
            locations.add((typed.grader.region, "grader"))
        for region, phase in sorted(locations):
            name = f"ge/awsbatch/{typed.job_id}/{phase}"
            try:
                await self.clients.call(
                    "secretsmanager",
                    region,
                    "delete_secret",
                    SecretId=name,
                    ForceDeleteWithoutRecovery=True,
                )
                # 229c: already gone from a prior sweep is not a fresh delete.
                deleted.append(name)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                    raise
        return deleted

    async def status(self, handle: RunHandle) -> RunHandle:
        typed = await self._load(handle.job_id)
        if typed is None:
            raise ValueError("missing AWS durable handle")
        if typed.cancel_requested:
            return await self.cancel(handle)
        if typed.terminal_status:
            if await self.runtime_state(typed.job_id) is RuntimeState.INACTIVE:
                await self._delete_secrets(typed)
            return self._handle(typed)
        record = typed.live()
        if (
            typed.phase is BatchPhase.AGENT
            and record.harbor_status == RunStatus.SUCCEEDED.value
        ) or (typed.phase is BatchPhase.GRADER and not typed.staged):
            with suppress(RunnerPreparationPending):
                await self._advance(typed)
            return self._handle(typed)
        # 229a #5: staging (copy_bundle) can precede submission by minutes on
        # a large first run; the startup budget starts once it is done.
        deadline = (record.staged_at or record.created_at) + timedelta(
            seconds=self.settings.startup_seconds + record.startup_pause_seconds
        )
        if record.running_at is None and record.job_name:
            try:
                started = json.loads(
                    await self._named(record.region, typed.phase.value).read(
                        f"jobs/{typed.job_id}/{typed.phase.value}/started.json"
                    )
                )
            except NamedObjectMissing:
                started = None
            if started and started.get("aws_job_id") == record.job_name:
                timestamp = datetime.fromisoformat(started["started_at"])
                if timestamp <= deadline:
                    record.running_at = timestamp
        if (
            record.running_at is None
            and record.runner_preparation_held_at is None
            and datetime.now(UTC) >= deadline
        ):
            return await self._fail(typed, "startup_timeout")
        if not record.instance_id:
            return self._handle(typed)
        if not typed.staged:
            typed.error = "AWS input staging is incomplete"
            return self._handle(typed)
        if record.job_name is None:
            try:
                await self._submit_phase(typed, deadline)
            except RunnerPreparationPending:
                return self._handle(typed)
            except CodeBundleUnavailable as exc:
                return await self._fail(
                    typed, "runner_code_unavailable", error=str(exc)
                )
            return self._handle(typed)
        response = await self.clients.call(
            "batch", record.region, "describe_jobs", jobs=[record.job_name]
        )
        if not response["jobs"]:
            typed.error = "AWS job visibility is unknown"
            return self._handle(typed)
        job = response["jobs"][0]
        record.state = job["status"]
        if record.state == "RUNNING" and record.running_at is None:
            await self._grant(typed, job, deadline)
        if record.state in _TERMINAL:
            record.ended_at = datetime.now(UTC)
            record.terminated = await self._retire_instance(
                typed, typed.phase, record, record.instance_id
            )
            if record.state != "SUCCEEDED":
                return await self._fail(typed, "provider_execution_failed")
            try:
                done = PhaseDone.model_validate_json(
                    await self._named(record.region, typed.phase.value).read(
                        done_object(typed.job_id, typed.phase)
                    )
                )
            except NamedObjectMissing:
                return await self._fail(typed, "phase_completion_missing")
            if done.job_id != typed.job_id or done.phase != typed.phase:
                return await self._fail(typed, "phase_completion_invalid")
            record.output_digest, record.harbor_status = (
                done.output_digest,
                done.status.value,
            )
            record.harbor_exit_code, record.image_digests = (
                done.harbor_exit_code,
                done.image_digests,
            )
            record.error = done.error
            if done.status is not RunStatus.SUCCEEDED:
                return await self._fail(typed, f"harbor_{typed.phase.value}_failed")
            if typed.phase is BatchPhase.AGENT:
                await self._save(typed)
                with suppress(RunnerPreparationPending):
                    await self._advance(typed)
            else:
                await self._materialise(typed)
                typed.terminal_status = RunStatus.SUCCEEDED
        await self._save(typed)
        return self._handle(typed)

    async def _submit_phase(self, typed: AwsBatchHandle, deadline: datetime) -> None:
        """Submit a new phase with the image selected by its preparation callback."""
        record = typed.live()
        if record.submission_intended:
            await self._discover_submissions(typed, typed.phase, record)
            for duplicate in record.duplicate_job_ids:
                await self.clients.call(
                    "batch",
                    record.region,
                    "terminate_job",
                    jobId=duplicate,
                    reason="duplicate submission",
                )
            return
        try:
            await prepare_before_launch()
        except RunnerPreparationPending:
            if record.runner_preparation_held_at is None:
                record.runner_preparation_held_at = datetime.now(UTC)
                await self._save(typed)
            raise
        if record.runner_preparation_held_at is not None:
            paused_seconds = max(
                0,
                (datetime.now(UTC) - record.runner_preparation_held_at).total_seconds(),
            )
            record.startup_pause_seconds += paused_seconds
            record.runner_preparation_held_at = None
            deadline += timedelta(seconds=paused_seconds)
            await self._save(typed)
        config = self.regions[record.region]
        pool = config.pool(typed.resources.vcpus)
        if pool is None:
            raise ValueError("AWS host class has no Batch pool")
        if self.registry_credentials is not None:
            await self.registry_credentials.ensure(
                record.region, config.registry_secret_arn
            )
        assert self.settings.registry is not None
        # The phase role reads `inputs/` already, so the wheels need no new grant.
        code_env = await self._code.env(
            self._cas(record.region, "inputs"), f"s3://{config.bucket}/inputs"
        )
        definition = await self._phase_definition(config, typed.phase)
        record.submission_name = f"ge-{typed.job_id}-{typed.phase.value}"
        record.submission_intended = True
        await self._save(typed)
        response = await self.clients.call(
            "batch",
            record.region,
            "submit_job",
            jobName=record.submission_name,
            jobQueue=pool.agent_queue
            if typed.phase is BatchPhase.AGENT
            else pool.grader_queue,
            jobDefinition=definition,
            retryStrategy={"attempts": 1},
            timeout={"attemptDurationSeconds": self.settings.max_run_seconds},
            containerOverrides={
                "command": [
                    "--job-id",
                    str(typed.job_id),
                    "--phase",
                    typed.phase.value,
                    "--region",
                    record.region,
                    "--bucket",
                    record.bucket,
                    "--runner-image",
                    config.runner_image,
                    "--registry-repository",
                    self.settings.registry.repository,
                    "--registry-audience",
                    self.settings.registry.audience,
                    "--registry-puller",
                    self.settings.registry.puller_service_account,
                    "--start-deadline",
                    deadline.isoformat(),
                ],
                "environment": [
                    {"name": name, "value": value} for name, value in code_env.items()
                ],
                "resourceRequirements": [
                    {"type": "VCPU", "value": str(typed.resources.vcpus)},
                    {"type": "MEMORY", "value": str(typed.resources.memory_mib - 1024)},
                ],
            },
            tags={
                "ge:managed": "awsbatch",
                "ge:job": str(typed.job_id),
                "ge:phase": typed.phase.value,
            },
        )
        record.job_name = record.uid = response["jobId"]
        record.scheduled_at = datetime.now(UTC)
        await self._save(typed)

    async def _discover_submissions(
        self, typed: AwsBatchHandle, phase: BatchPhase, record: AwsPhaseRecord
    ) -> None:
        if not record.submission_name:
            return
        pool = self.regions[record.region].pool(typed.resources.vcpus)
        if pool is None:
            raise ValueError("AWS host class has no Batch pool")
        token = None
        candidates = {}
        while True:
            response = await self.clients.call(
                "batch",
                record.region,
                "list_jobs",
                jobQueue=pool.agent_queue
                if phase is BatchPhase.AGENT
                else pool.grader_queue,
                filters=[{"name": "JOB_NAME", "values": [record.submission_name]}],
                **({"nextToken": token} if token else {}),
            )
            for job in response.get("jobSummaryList", []):
                if job.get("jobName") == record.submission_name:
                    candidates[job["jobId"]] = job
            token = response.get("nextToken")
            if not token:
                break
        ordered = sorted(
            candidates.values(), key=lambda j: (j["createdAt"], j["jobId"])
        )
        if ordered:
            record.job_name = record.job_name or ordered[0]["jobId"]
            record.duplicate_job_ids = sorted(
                set(record.duplicate_job_ids) | (set(candidates) - {record.job_name})
            )
            await self._save(typed)

    async def _grant(
        self, typed: AwsBatchHandle, job: dict, deadline: datetime
    ) -> None:
        record = typed.live()
        config = self.regions[record.region]
        pool = config.pool(typed.resources.vcpus)
        if pool is None:
            raise ValueError("AWS host class has no Batch pool")
        container = job.get("container", {})
        arn = container.get("containerInstanceArn")
        if not arn:
            return
        cluster = (
            pool.agent_cluster
            if typed.phase is BatchPhase.AGENT
            else pool.grader_cluster
        )
        instances = await self.clients.call(
            "ecs",
            record.region,
            "describe_container_instances",
            cluster=cluster,
            containerInstances=[arn],
        )
        entries = instances.get("containerInstances", [])
        if not entries:
            return
        actual = entries[0]["ec2InstanceId"]
        registered = {
            r["name"]: r.get("integerValue", 0)
            for r in entries[0].get("registeredResources", [])
        }
        if (
            registered.get("CPU") != typed.resources.vcpus * 1024
            or registered.get("MEMORY", 0) < typed.resources.memory_mib - 1024
        ):
            await self._fail(typed, "host_resources_mismatch")
            return
        if actual != record.instance_id:
            try:
                reservation = json.loads(
                    await self._control().read(f"hosts/{actual}/reservation.json")
                )
            except NamedObjectMissing:
                return
            if (reservation["region"], reservation["phase"], reservation["vcpus"]) != (
                record.region,
                typed.phase.value,
                typed.resources.vcpus,
            ):
                await self._fail(typed, "host_assignment_mismatch")
                return
        claim = {"job_id": str(typed.job_id), "phase": typed.phase.value}
        lease_name = f"hosts/{actual}/lease.json"
        if (
            not await self._control().create(lease_name, json.dumps(claim).encode())
            and json.loads(await self._control().read(lease_name)) != claim
        ):
            await self._fail(typed, "host_already_used")
            return
        record.reserved_instance_id = record.reserved_instance_id or record.instance_id
        record.instance_id = actual
        await self._save(typed)
        if not record.drained:
            await self.clients.call(
                "ecs",
                record.region,
                "update_container_instances_state",
                cluster=cluster,
                containerInstances=[arn],
                status="DRAINING",
            )
        record.container_instance_arn, record.drained = arn, True
        record.granted_at = record.granted_at or datetime.now(UTC)
        secret = await self.clients.call(
            "secretsmanager",
            record.region,
            "describe_secret",
            SecretId=f"ge/awsbatch/{typed.job_id}/{typed.phase.value}",
        )
        record.secret_id = secret["ARN"]
        await self._save(typed)
        await self._named(record.region).write(
            f"jobs/{typed.job_id}/{typed.phase.value}/grant.json",
            json.dumps(
                {
                    "aws_job_id": record.job_name,
                    "secret_arn": record.secret_id,
                    "expires_at": deadline.isoformat(),
                }
            ).encode(),
        )

    async def _advance(self, typed: AwsBatchHandle) -> None:
        """Persist grader intent before preparing or allocating its capacity."""
        if typed.phase is BatchPhase.AGENT:
            typed.grader = AwsPhaseRecord(
                region=typed.agent.region,
                bucket=typed.agent.bucket,
                instance_id="",
                allocation_id=uuid4(),
                allocation_requested=False,
            )
            typed.phase = BatchPhase.GRADER
            typed.staged = False
            await self._save(typed)
        await prepare_before_launch()
        assert typed.grader is not None
        typed.grader.allocation_requested = True
        await self._save(typed)
        allocation = await self._allocation(typed.job_id, typed.resources, "grader")
        agent = typed.agent
        region = allocation.get("region", agent.region)
        typed.grader = AwsPhaseRecord(
            region=region,
            bucket=self.regions[region].bucket,
            instance_id=allocation.get("instance_id", ""),
            allocation_id=allocation.get("allocation_id") or uuid4(),
            allocation_status=allocation["status"],
            created_at=datetime.fromisoformat(allocation["created_at"])
            if allocation.get("created_at")
            else datetime.now(UTC),
        )
        if typed.grader.instance_id and typed.grader.allocation_status == "acquired":
            # 229a #4: mirrors the agent path -- the fleet already granted a host.
            typed.grader.granted_at = typed.grader.created_at
        typed.phase = BatchPhase.GRADER
        typed.staged = False
        await self._save(typed)
        if allocation["status"] != "acquired":
            reason = allocation.get("reason", "capacity_unavailable")
            if allocation["status"] == "unknown" and reason == "capacity_unavailable":
                # 229a #2: the fleet request may still land; a terminal
                # failure here would double-spend once it does.
                typed.error = (
                    "AWS grader acquisition outcome is unknown; reconciliation required"
                )
                await self._save(typed)
                return
            if reason == "capacity_unavailable":
                await self._fail(typed, "grader_capacity_unavailable")
            else:
                await self._fail(
                    typed,
                    reason,
                    error=f"AWS rejected the grader acquisition: {reason}",
                )
            return
        assert agent.output_digest
        manifest = PhaseManifest.model_validate_json(
            await self._named(agent.region).read(
                manifest_object(typed.job_id, BatchPhase.GRADER)
            )
        )
        if region != agent.region:
            destination = self.regions[region]
            manifest.task_cas = CasLocation(
                bucket=destination.bucket, project=self.settings.account_id
            )
            for digest in manifest.task_archive_digests:
                await copy_bundle(
                    self._cas(agent.region, "inputs"),
                    self._cas(region, "inputs"),
                    digest,
                )
            await copy_bundle(
                self._cas(agent.region, "agent"),
                self._cas(region, "agent"),
                agent.output_digest,
            )
            secret = await self.clients.call(
                "secretsmanager",
                agent.region,
                "get_secret_value",
                SecretId=f"ge/awsbatch/{typed.job_id}/grader",
            )
            payload = SecretPayload.model_validate_json(secret["SecretString"])
            await self._secret(typed.job_id, BatchPhase.GRADER, region, payload)
        manifest.source_output_digest = agent.output_digest
        await self._named(region).write(
            manifest_object(typed.job_id, BatchPhase.GRADER),
            manifest.model_dump_json().encode(),
        )
        typed.phase = BatchPhase.GRADER
        typed.staged = True
        typed.grader.staged_at = datetime.now(UTC)
        await self._save(typed)

    async def _materialise(self, typed: AwsBatchHandle) -> None:
        for phase, record in (
            (BatchPhase.AGENT, typed.agent),
            (BatchPhase.GRADER, typed.grader),
        ):
            if record is None or record.output_digest is None:
                if typed.terminal_status is RunStatus.SUCCEEDED:
                    raise ValueError("cannot collect incomplete phase evidence")
                continue
            target = self.job_dir(typed.job_id) / phase.value
            cas = self._cas(record.region, phase.value)
            await extract_phase_tree(cas, record.output_digest, target)
        typed.materialised = True

    async def cancel(self, handle: RunHandle) -> RunHandle:
        typed = await self._load(handle.job_id)
        if typed is None:
            raise ValueError("missing AWS cancellation handle")
        typed.cancel_requested = True
        await self._save(typed)
        await self._stop(typed, "user cancellation")
        if await self.runtime_state(typed.job_id) is RuntimeState.INACTIVE:
            typed.terminal_status = RunStatus.CANCELLED
            await self._delete_secrets(typed)
        await self._save(typed)
        return self._handle(typed)

    async def runtime_state(
        self, job_id: UUID, *, external_ref: str | None = None
    ) -> RuntimeState:
        try:
            typed = await self._load(job_id)
            if typed is None:
                if external_ref:
                    return RuntimeState.UNKNOWN
                for phase in ("agent", "grader"):
                    intent = await self.allocation_journal.lookup(job_id, phase)
                    if intent is not None and intent.state != "released":
                        return RuntimeState.UNKNOWN
                return RuntimeState.INACTIVE
            for phase, record in (("agent", typed.agent), ("grader", typed.grader)):
                if record is None or not record.allocation_requested:
                    continue
                if record.submission_intended and not record.job_name:
                    # PR 248r7 PRRT_...tEOG: a submit_job that never reached
                    # AWS must age out of UNKNOWN, not stay stuck in it.
                    await self._discover_submissions(typed, BatchPhase(phase), record)
                    if not record.job_name:
                        deadline = (record.staged_at or record.created_at) + timedelta(
                            seconds=self.settings.startup_seconds
                            + record.startup_pause_seconds
                        )
                        if (
                            record.runner_preparation_held_at is not None
                            or datetime.now(UTC) < deadline
                        ):
                            return RuntimeState.UNKNOWN
                        return RuntimeState.INACTIVE
                if not record.instance_id and record.allocation_status != "refused":
                    intent = await self.allocation_journal.lookup(typed.job_id, phase)
                    if intent is None or intent.state != "released":
                        return RuntimeState.UNKNOWN
                    instance_ids = intent.instance_ids
                else:
                    instance_ids = [record.instance_id] if record.instance_id else []
                # AWS ages out terminated hosts and finished jobs; the durable
                # terminated flag and terminal state then stand in as proof.
                settled = record.terminated and record.state in _TERMINAL
                for instance_id in instance_ids:
                    try:
                        response = await self.clients.call(
                            "ec2",
                            record.region,
                            "describe_instances",
                            InstanceIds=[instance_id],
                        )
                    except ClientError as exc:
                        if (
                            exc.response["Error"]["Code"]
                            != "InvalidInstanceID.NotFound"
                        ):
                            raise
                        response = {"Reservations": []}
                    instances = [
                        i for r in response["Reservations"] for i in r["Instances"]
                    ]
                    if not instances and not settled:
                        return RuntimeState.UNKNOWN
                    if any(i["State"]["Name"] != "terminated" for i in instances):
                        return RuntimeState.ACTIVE
                for provider_job_id in [record.job_name, *record.duplicate_job_ids]:
                    if provider_job_id:
                        response = await self.clients.call(
                            "batch",
                            record.region,
                            "describe_jobs",
                            jobs=[provider_job_id],
                        )
                        if not response["jobs"] and not settled:
                            return RuntimeState.UNKNOWN
                        if response["jobs"] and (
                            response["jobs"][0]["status"] not in _TERMINAL
                        ):
                            return RuntimeState.ACTIVE
            return RuntimeState.INACTIVE
        except Exception:
            return RuntimeState.UNKNOWN

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        typed = await self._load(handle.job_id)
        if typed is None or typed.terminal_status is None:
            raise FileNotFoundError("AWS results are not complete")
        output = self._handle(typed).output_dir
        assert output is not None
        result = output / "result.json"
        if not typed.materialised or not result.exists():
            await self._materialise(typed)
            await self._save(typed)
        return json.loads(result.read_text())

    def discard_output(self, job_id: UUID) -> list[str]:
        """445: the phase trees were scratch for ingest; the bucket keeps the record."""
        return discard_phase_trees(self.job_dir(job_id))

    def provider_metadata(self, job_id: UUID) -> dict[str, Any] | None:
        typed = self._handles.get(job_id)
        if typed is None:
            return None
        return {
            "provider": "awsbatch",
            "artifact_ref": f"s3://{typed.agent.bucket}/control/jobs/{job_id}/",
            "output_digests": {
                "agent": typed.agent.output_digest,
                "grader": typed.grader.output_digest if typed.grader else None,
            },
            "phases": {
                name: record.model_dump(mode="json")
                for name, record in (("agent", typed.agent), ("grader", typed.grader))
                if record is not None
            },
        }

    async def close(self) -> None:
        await self.clients.close()

    async def reconcile(
        self, active_job_ids: Iterable[UUID], known_job_ids: Iterable[UUID]
    ) -> ReconcileReport:
        active, known = set(active_job_ids), set(known_job_ids)
        known |= active
        report = ReconcileReport()
        if self.registry_credentials is not None:
            for region in self.regions.values():
                try:
                    await self.registry_credentials.ensure(
                        region.region, region.registry_secret_arn
                    )
                except Exception:
                    logger.exception(
                        "registry credential refresh failed for %s", region.region
                    )
                    report.failed.append(f"registry/{region.region}")
        async for intent in self.allocation_journal.intents():
            if not set(intent.slot_ids) <= known:
                continue
            if intent.state == "released" or datetime.now(UTC) < intent.deadline:
                continue
            try:
                await self._reconcile_intent(intent, active, report)
            except Exception:  # noqa: BLE001 -- one allocation must not stop the sweep
                logger.exception("reconcile: allocation %s failed", intent.id)
                report.failed.append(str(intent.id))
        for job_id in known - active:
            try:
                await self._reconcile_job(job_id, report)
            except Exception:  # noqa: BLE001 -- one job must not stop the sweep
                logger.exception("reconcile: job %s failed", job_id)
                report.failed.append(str(job_id))
        return report

    async def _reconcile_intent(
        self, intent: AllocationIntent, active: set[UUID], report: ReconcileReport
    ) -> None:
        if intent.state in {"intended", "unknown"}:
            found = await self.fleet.recover(intent)
            instances = sorted(set(intent.instance_ids) | set(found.instance_ids))
            await self.fleet.terminate(intent.region, instances)
            report.released_instances.extend(instances)
            intent.instance_ids = instances
            intent.state = "released"
            await self.allocation_journal.settle(intent)
            return
        if datetime.now(UTC) < intent.deadline + timedelta(
            seconds=self.settings.startup_seconds
        ):
            return
        retired = True
        for index, instance_id in enumerate(intent.instance_ids):
            job_id = intent.slot_ids[min(index, len(intent.slot_ids) - 1)]
            typed = await self._load(job_id)
            if typed is not None and job_id in active and not typed.terminal_status:
                phase_record = typed.agent if intent.phase == "agent" else typed.grader
                if phase_record and phase_record.instance_id == instance_id:
                    retired = False
                    continue
            record = AwsPhaseRecord(
                region=intent.region,
                bucket=self.regions[intent.region].bucket,
                instance_id=instance_id,
                allocation_id=intent.id,
            )
            owner = typed or AwsBatchHandle(
                job_id=job_id,
                resources=intent.resources,
                agent=record,
            )
            if await self._retire_instance(
                owner, BatchPhase(intent.phase), record, instance_id
            ):
                report.released_instances.append(instance_id)
            else:
                retired = False
        # Settled once, so the next sweep never re-terminates aged-out hosts.
        if retired:
            intent.state = "released"
            await self.allocation_journal.settle(intent)

    async def _reconcile_job(self, job_id: UUID, report: ReconcileReport) -> None:
        typed = await self._load(job_id)
        # 229a #3: cleanup already proved settled; skip it every sweep after.
        if typed is None or typed.reconcile_settled:
            return
        await self._stop(typed, "job is no longer active")
        if await self.runtime_state(typed.job_id) is RuntimeState.INACTIVE:
            report.deleted_secrets.extend(await self._delete_secrets(typed))
            typed.reconcile_settled = True
            await self._save(typed)
