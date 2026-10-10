"""Private NVIDIA task creation and requested exact-version Harbor validation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath

from harbor.models.task.config import NetworkMode, TaskConfig
from harbor.publisher.packager import Packager

from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.source_approval import (
    approved_source_images,
    image_digest,
    normalized_image,
)
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.layer_manifest import digest_bytes, encode_layer_manifest, tree_entries
from ge_core.plugins.skill2env._upstream.axes import sample_axes
from ge_core.plugins.skill2env._upstream.buildaudit import (
    BuildAuditor,
    RegistryResolutionError,
    TaskAuditor,
    pin_dockerfile_digests,
)
from ge_core.plugins.skill2env._upstream.bundle import load_skill_bundle
from ge_core.plugins.skill2env._upstream.generator import (
    ContainerizedCodexRunner,
    GeneratorError,
    _login_scrubber,
)
from ge_core.plugins.skill2env._upstream.models import CreatorResult
from ge_core.plugins.skill2env._upstream.pipeline import _effective_axes
from ge_core.plugins.skill2env._upstream.task_config import (
    validate_harbor_task_toml,
    write_authoritative_task_toml,
)
from ge_core.plugins.skill2env._upstream.validation import (
    TaskPostChecker,
    reward_mean,
    reward_passes,
)
from ge_core.plugins.skill2env.contracts import (
    CREATION_SUMMARY,
    MAX_CANDIDATE_BYTES,
    MAX_CANDIDATE_FILES,
    MAX_SOURCE_BYTES,
    MAX_SOURCE_FILES,
    MAX_VARIANTS,
    PASSING_VALIDATION_SUMMARY,
    CandidateResult,
    GenerationInput,
    GenerationResult,
    validate_regular_tree,
)
from ge_core.plugins.skill2env.project import (
    snapshot_digest,
    verify_project_world,
    verify_task_project,
)
from ge_core.plugins.skill2env.sources import safe_path
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)
MAX_INVENTORY_BYTES = 64 * 1024


def _log_generation_failure(exc: Exception, auth: Path, phase: str) -> None:
    """Keep bounded, login-masked causes in host logs, outside candidate artifacts."""
    try:
        mask = _login_scrubber(auth)
    except GeneratorError:
        detail = "login masking unavailable; diagnostic withheld"
    else:
        code = exc.code if isinstance(exc, GeneratorError) else type(exc).__name__
        detail = f"{mask(code)[:100]}: {mask(str(exc))[-3800:]}"
    logger.warning("Skill2Env %s failed: %s", phase, detail)


def task_digest(root: Path) -> str:
    """Use Harbor's content hash to match trial locks and portfolio versions."""
    # The pinned Harbor Packager reads only the root ignore file; nested files
    # are ordinary task content and cannot change its filtering rules.
    if (root / ".gitignore").exists():
        raise ValueError("candidate root cannot override Harbor's content inventory")
    return "sha256:" + Packager.compute_content_hash(root)[0]


def archive_digest(root: Path) -> str:
    """Match canonical storage identity, including executable file modes."""
    return digest_bytes(encode_layer_manifest(tree_entries(root)))


def generate_candidates(
    request: GenerationInput,
    auth_json: Path,
    work_dir: Path,
    progress: Callable[[dict], None] | None = None,
    *,
    container_args: Sequence[str] = (),
    generator_image: str,
    max_parallel_workers: int = 4,
) -> Path:
    """Plan and create bounded variants without granting any validation authority."""
    bundle = load_skill_bundle(work_dir / "source")
    if bundle.digest != request.source.bundle_digest.removeprefix("sha256:"):
        raise ValueError("source snapshot differs from admitted conversion")
    state = work_dir / "private-state"
    output = work_dir / "candidates"
    state.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    # The owned phase runtime admits image pins and supplies isolation arguments.
    # Neither source content nor user options can choose Docker launch arguments.
    runner = ContainerizedCodexRunner(
        auth_json=auth_json,
        model=request.options.model,
        reasoning_effort=request.options.reasoning_effort,
        image=generator_image,
        container_args=tuple(container_args),
        max_parallel_workers=max_parallel_workers,
    )
    try:
        runner.prepare()
        project_evidence = None
        runner.generation_options = request.options
        if request.options.project is not None:
            runner.project_snapshot = runner.acquire_project(
                request.options, work_dir / "project-acquisition"
            )
            shutil.copytree(runner.project_snapshot, output / "project-input")
            project_evidence = {
                "project": request.options.project.model_dump(mode="json"),
                "assignment": request.options.assignment,
                "checkout_representation": "git-core-symlinks-false",
                "snapshot_digest": snapshot_digest(output / "project-input"),
            }
        limit = request.options.max_tasks_per_skill or MAX_VARIANTS
        try:
            workflows = list(
                runner.analyze(bundle, state_dir=state, max_workflows=limit)
            )
        except (RuntimeError, ValueError, OSError) as exc:
            _log_generation_failure(exc, auth_json, "planner")
            workflows = []
        count = min(limit, max(1, len(workflows)))

        def create(variant: int) -> dict:
            """Hand off checked tasks and keep creator diagnostics private."""
            name = f"generation-{request.job_id.hex}-v{variant}"
            attempt: dict = {"variant": variant, "task_name": name, "path": None}
            workspace = None
            try:
                workflow = workflows[variant] if variant < len(workflows) else None
                axes = sample_axes(bundle, variant, workflow)
                run = runner.create(
                    bundle,
                    task_name=name,
                    variant_index=variant,
                    state_dir=state,
                    axes=axes,
                    workflow=workflow,
                )
                workspace = run.workspace
                if run.result.status != "created" or run.task_dir is None:
                    attempt.update(status="skipped", reason_code="creator_skipped")
                    return attempt
                validate_regular_tree(run.task_dir)
                if request.options.project is not None:
                    verify_task_project(output / "project-input", run.task_dir)
                    (run.task_dir / "project-input.json").write_text(
                        json.dumps(project_evidence, sort_keys=True)
                    )
                effective_axes = _effective_axes(axes, run.result)
                write_authoritative_task_toml(
                    run.task_dir,
                    task_name=name,
                    bundle=bundle,
                    creator_result=run.result,
                    axes=effective_axes,
                    project_input=request.options.project is not None,
                )
                checked = TaskPostChecker().check(
                    run.task_dir,
                    expected_name=name,
                    bundle=bundle,
                    creator_result=run.result,
                    axes=effective_axes,
                    check_grading_separation=False,
                )
                if not checked.ok:
                    attempt.update(status="failed", reason_code="postcheck_failed")
                    return attempt
                validate_regular_tree(run.task_dir)
                shutil.copytree(run.task_dir, output / name)
                attempt.update(status="candidate", path=name)
            except GeneratorError as exc:
                workspace = getattr(exc, "workspace", None)
                _log_generation_failure(exc, auth_json, "creator")
                attempt.update(status="failed", reason_code="creation_failed")
            except (RuntimeError, ValueError, OSError) as exc:
                _log_generation_failure(exc, auth_json, "creator")
                attempt.update(status="failed", reason_code="creation_failed")
            finally:
                if workspace is not None:
                    shutil.rmtree(workspace, ignore_errors=True)
                if progress:
                    try:
                        progress(attempt)
                    except Exception:
                        logger.warning("Skill2Env progress publication failed")
            return attempt

        with ThreadPoolExecutor(max_workers=max_parallel_workers) as pool:
            try:
                futures = {
                    pool.submit(create, variant): variant for variant in range(count)
                }
                results = {}
                for future in as_completed(futures):
                    results[futures[future]] = future.result()
                attempts = [results[variant] for variant in range(count)]
            except BaseException:
                runner.cancel_all()
                pool.shutdown(wait=True, cancel_futures=True)
                raise
        (output / "inventory.json").write_text(
            json.dumps(
                {
                    "job_id": str(request.job_id),
                    "owner_id": request.owner_id,
                    "source_bundle_digest": request.source.bundle_digest,
                    "attempts": attempts,
                    **({"project_input": project_evidence} if project_evidence else {}),
                }
            )
        )
        return output
    finally:
        try:
            runner.cancel_all()
        finally:
            runner.close()


def _write_config(root: Path, config: TaskConfig) -> None:
    """Serialize with Harbor's schema before any isolated build or trial."""
    text = config.model_dump_toml().rstrip() + "\n"
    validate_harbor_task_toml(text)
    (root / "task.toml").write_text(text)


def prepare_task_for_validation(
    root: Path,
    request: GenerationInput,
    variant: int,
    resolver: BuildAuditor,
    build_allowed_hosts: tuple[str, ...],
) -> None:
    """Freeze public image dependencies and inject GE's restrictive build policy."""
    config = validate_harbor_task_toml((root / "task.toml").read_text())
    metadata = dict(config.metadata or {})
    metadata["ge"] = {"image_policy": "on_demand"}
    org = "skill2env-" + hashlib.sha256(request.owner_id.encode()).hexdigest()[:16]
    name = f"{org}/generation-{request.job_id.hex}-v{variant}"
    config.task.name = name
    for role in (
        config.agent,
        config.verifier,
        config.environment,
        config.verifier.environment,
    ):
        if role is None:
            continue
        role.network_mode = NetworkMode.NO_NETWORK
        role.allowed_hosts = []
    _write_config(root, config.model_copy(update={"metadata": metadata}))
    sources = inspect_image_sources(root)
    if sources is None or not sources.recipes:
        raise ValueError("candidate requires a source Dockerfile")
    dependencies = list(dict.fromkeys((*sources.base_images, *sources.external_images)))
    resolver._check_base_policy(dependencies)
    pins = resolver._resolve_bases(dependencies)
    for recipe in sources.recipes:
        pin_dockerfile_digests(recipe.dockerfile, pins)
    sources = inspect_image_sources(root)
    if sources is None:
        raise ValueError("missing inspected image sources")
    references = (*sources.base_images, *sources.external_images)
    source_images = {}
    for reference in references:
        digest = reference.split("@", 1)[1] if "@" in reference else pins[reference]
        source_images[reference] = (
            normalized_image(reference.split("@", 1)[0]).rsplit(":", 1)[0]
            + "@"
            + digest
        )
    # The phase runtime injects SecuredHarborTrialRunner, whose GE source builder
    # enforces this policy; the upstream offline runner is not that execution path.
    metadata["ge"].update(
        {
            "source_images": source_images,
            "build_network": {
                "mode": "allowlist",
                "allowed_hosts": list(build_allowed_hosts),
            }
            if build_allowed_hosts
            else {"mode": "none"},
        }
    )
    _write_config(root, config.model_copy(update={"metadata": metadata}))
    approved_source_images(root, sources)


async def validate_candidates(
    request: GenerationInput,
    work_dir: Path,
    candidate_root: Path,
    storage: ObjectStorage,
    *,
    auditor: TaskAuditor | None = None,
    build_allowed_hosts: tuple[str, ...] = (),
    run_trials: bool = True,
) -> GenerationResult:
    """Retain structurally checked bytes, optionally requiring Oracle/NOP evidence."""
    if request.revalidate_task_id and not run_trials:
        raise ValueError("explicit revalidation requires Harbor trials")
    if run_trials and auditor is None:
        raise ValueError("a secured Harbor auditor is required")
    has_project = (
        request.options.project is not None and request.revalidate_task_id is None
    )
    await asyncio.to_thread(
        validate_regular_tree,
        candidate_root,
        max_files=MAX_VARIANTS * (MAX_CANDIDATE_FILES + 1)
        + 1
        + ((MAX_SOURCE_FILES + 1) if has_project else 0),
        max_bytes=MAX_VARIANTS * MAX_CANDIDATE_BYTES
        + MAX_INVENTORY_BYTES
        + (MAX_SOURCE_BYTES if has_project else 0),
    )
    inventory_path = candidate_root / "inventory.json"
    if inventory_path.stat().st_size > MAX_INVENTORY_BYTES:
        raise ValueError("candidate inventory exceeds byte limit")
    inventory = json.loads(inventory_path.read_text())
    if any(
        inventory.get(key) != value
        for key, value in {
            "job_id": str(request.job_id),
            "owner_id": request.owner_id,
            "source_bundle_digest": request.source.bundle_digest,
        }.items()
    ):
        raise ValueError("candidate inventory is not bound to the admitted request")
    project_evidence = None
    if request.options.project is not None and request.revalidate_task_id is None:
        project_evidence = inventory.get("project_input")
        if not isinstance(project_evidence, dict) or (
            project_evidence.get("project")
            != request.options.project.model_dump(mode="json")
            or project_evidence.get("assignment") != request.options.assignment
            or project_evidence.get("snapshot_digest")
            != await asyncio.to_thread(
                snapshot_digest, candidate_root / "project-input"
            )
        ):
            raise ValueError("project inventory differs from the admitted request")
        original = await storage.put_dir_layered(candidate_root / "project-input")
        if original.digest != project_evidence["snapshot_digest"]:
            raise ValueError("stored project differs from the acquired snapshot")
    limit = (
        1
        if request.revalidate_task_id
        else request.options.max_tasks_per_skill or MAX_VARIANTS
    )
    attempts = inventory.get("attempts")
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= limit:
        raise ValueError("invalid candidate inventory")
    variants = [attempt.get("variant") for attempt in attempts]
    if any(type(v) is not int or not 0 <= v < limit for v in variants) or len(
        set(variants)
    ) != len(variants):
        raise ValueError("invalid candidate variants")
    paths: list[PurePosixPath] = []
    for attempt in attempts:
        if attempt.get("status") != "candidate":
            continue
        relative = safe_path(attempt.get("path", ""))
        if any(
            relative.is_relative_to(previous) or previous.is_relative_to(relative)
            for previous in paths
        ):
            raise ValueError("candidate paths overlap")
        paths.append(relative)
    bundle = await asyncio.to_thread(load_skill_bundle, work_dir / "source")
    if bundle.digest != request.source.bundle_digest.removeprefix("sha256:"):
        raise ValueError("validation source snapshot differs from admitted request")
    candidates = []
    resolver = BuildAuditor()
    for attempt in attempts:
        variant = attempt["variant"]
        name = f"generation-{request.job_id.hex}-v{variant}"
        candidate = CandidateResult(variant=variant, task_name=name, status="failed")
        if attempt.get("status") != "candidate":
            candidate.status = (
                "skipped" if attempt.get("status") == "skipped" else "failed"
            )
            candidate.reason_code = (
                "creator_skipped"
                if candidate.status == "skipped"
                else "postcheck_failed"
                if attempt.get("status") == "failed"
                and attempt.get("reason_code") == "postcheck_failed"
                else "creation_failed"
            )
            candidates.append(candidate)
            continue
        relative = safe_path(attempt.get("path", ""))
        root = candidate_root.joinpath(*relative.parts)
        if root == candidate_root or not root.is_relative_to(candidate_root):
            raise ValueError("candidate path escapes its inventory")
        try:
            await asyncio.to_thread(validate_regular_tree, root)
            original_config = (root / "task.toml").read_bytes()
            before_digest = await asyncio.to_thread(task_digest, root)
            if request.revalidate_task_id:
                if before_digest != request.revalidate_task_digest:
                    raise ValueError(
                        "revalidation candidate differs from the pinned version"
                    )
                if (
                    await asyncio.to_thread(archive_digest, root)
                    != request.revalidate_archive_digest
                ):
                    raise ValueError("revalidation archive differs from admitted bytes")
                sources = inspect_image_sources(root)
                if sources is None:
                    raise ValueError("revalidation requires an approved source build")
                config = validate_harbor_task_toml(original_config.decode())
                if any(
                    role.network_mode != "no-network" or role.allowed_hosts
                    for role in (
                        config.agent,
                        config.verifier,
                        config.environment,
                        config.verifier.environment,
                    )
                    if role is not None
                ):
                    raise ValueError(
                        "revalidation task must deny runtime network access"
                    )
                # The auditor admits only FROM dependencies, refusing Compose,
                # external COPY images and Dockerfile frontends before retention.
                approvals = approved_source_images(root, sources)
                for reference, approved in approvals.items():
                    name, _, digest = reference.partition("@")
                    pinned = normalized_image(name).rsplit(":", 1)[0] + "@" + digest
                    if image_digest(pinned) != image_digest(approved):
                        raise ValueError(
                            "revalidation source image differs from approval"
                        )
                build_policy = read_build_network_policy(root)
                if not set(build_policy.allowed_hosts).issubset(build_allowed_hosts):
                    raise ValueError(
                        "revalidation build network exceeds the operator allowlist"
                    )
            else:
                await asyncio.to_thread(
                    prepare_task_for_validation,
                    root,
                    request,
                    variant,
                    resolver,
                    build_allowed_hosts,
                )
            checked = await asyncio.to_thread(
                TaskPostChecker().check,
                root,
                expected_name=name,
                bundle=bundle,
                creator_result=CreatorResult(
                    "created", None, None, "", [], [], "no-network", []
                ),
                check_grading_separation=run_trials,
            )
            if not checked.ok:
                raise ValueError("candidate failed deterministic quality checks")
            project = project_evidence["project"] if project_evidence else {}
            agent_user = await verify_project_world(
                root,
                project.get("commit"),
                work_dir / "audit" / str(variant),
                comparison_commit=project.get("comparison_commit"),
            )
            config = TaskConfig.model_validate_toml((root / "task.toml").read_text())
            config.agent.user = agent_user
            _write_config(root, config)
            world_probe: dict[str, str | None] = {"agent_user": agent_user}
            if project_evidence is not None:
                world_probe.update(
                    {
                        "commit": project["commit"],
                        "comparison_commit": project.get("comparison_commit"),
                    }
                )
            report = None
            if run_trials:
                assert auditor is not None
                report = await asyncio.to_thread(
                    auditor.audit,
                    root,
                    audit_dir=work_dir / "audit" / str(variant),
                )
                if (
                    not report.ok
                    or not reward_passes(report.oracle_reward)
                    or reward_mean(report.nop_reward) != 0
                ):
                    candidate.status = (
                        "infra_failed" if report.status == "infra_failed" else "failed"
                    )
                    candidate.reason_code = (
                        report.reason_code or "harbor_quality_failed"
                    )
                    candidates.append(candidate)
                    continue
            if request.revalidate_task_id:
                (root / "task.toml").write_bytes(original_config)
                if await asyncio.to_thread(task_digest, root) != before_digest:
                    raise ValueError("auditor mutated the pinned revalidation task")
                if (
                    await asyncio.to_thread(archive_digest, root)
                    != request.revalidate_archive_digest
                ):
                    raise ValueError("auditor mutated the pinned revalidation archive")
            await asyncio.to_thread(validate_regular_tree, root)
            if project_evidence is not None:
                await asyncio.to_thread(
                    verify_task_project, candidate_root / "project-input", root
                )
            digest = await asyncio.to_thread(task_digest, root)
            try:
                stored = await storage.put_dir_layered(root)
            except Exception:
                candidate.status = "infra_failed"
                candidate.reason_code = "storage_unavailable"
                candidates.append(candidate)
                continue
            if (
                request.revalidate_task_id
                and stored.digest != request.revalidate_archive_digest
            ):
                raise ValueError("revalidation archive differs from admitted bytes")
            # Oracle/NOP and schema evidence do not attest Harbor analyze.
            # Publication still requires the separate quality-check rung.
            evidence = {
                "job_id": str(request.job_id),
                "variant": variant,
                "task_digest": digest,
                "archive_digest": stored.digest,
                **(
                    PASSING_VALIDATION_SUMMARY
                    if report is not None
                    else CREATION_SUMMARY
                ),
            }
            world_key = "project_world" if project_evidence else "world_identity"
            evidence[world_key] = world_probe
            if project_evidence is not None:
                evidence["project_input"] = project_evidence
            if report is not None:
                evidence["harbor"] = report.to_dict()
            try:
                journal = (
                    work_dir / "audit" / str(variant) / "image-build-environment.jsonl"
                )
                if journal.exists():
                    with journal.open("rb") as file:
                        journal_digest = (
                            "sha256:" + hashlib.file_digest(file, "sha256").hexdigest()
                        )
                    evidence[world_key]["build_evidence_digest"] = (
                        await storage.put_file(journal, expected_digest=journal_digest)
                    ).digest
                receipt = await storage.put_bytes(
                    json.dumps(evidence, sort_keys=True).encode()
                )
            except Exception:
                candidate.status = "infra_failed"
                candidate.reason_code = "storage_unavailable"
                candidates.append(candidate)
                continue
            candidate.status = "retained"
            candidate.task_digest, candidate.archive_digest = digest, stored.digest
            candidate.evidence_digest = receipt.digest
        except RegistryResolutionError:
            candidate.status = "infra_failed"
            candidate.reason_code = "registry_unavailable"
        except (RuntimeError, ValueError, OSError):
            candidate.reason_code = "validation_failed"
        candidates.append(candidate)
    return GenerationResult(
        job_id=request.job_id,
        owner_id=request.owner_id,
        source_bundle_digest=request.source.bundle_digest,
        candidates=candidates,
    )
