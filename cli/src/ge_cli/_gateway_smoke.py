"""Operator bootstrap for one retained platform-gateway harness proof."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from ge_cli._harbor import resolve_trial_dirs
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor.harness_registry import (
    GatewaySmokeProof,
    HarnessRegistryView,
    discover_harness_registry,
    gateway_smoke_proof_from_trial_result,
    record_gateway_smoke_proof,
    refresh_harness_registry,
)
from ge_core.models.model_shapes import is_self_hosted_judge_route
from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime
from ge_core.ports.runner import JobSpec, RunStatus

logger = logging.getLogger(__name__)
_TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}


async def _terminate_active_smoke(runner, handle) -> None:
    """Request cancellation and require bounded terminal acknowledgement."""
    async with asyncio.timeout(15):
        current = handle
        while current.status not in _TERMINAL:
            current = await runner.cancel(current)
            if current.status in _TERMINAL:
                return
            await asyncio.sleep(0.25)
            current = await runner.status(current)


async def _submit_despite_cancellation(runner, spec):
    """Finish the submit handshake before propagating task cancellation."""
    submission = asyncio.create_task(runner.submit(spec))
    cancelled = False
    while True:
        try:
            handle = await asyncio.shield(submission)
            break
        except asyncio.CancelledError:
            cancelled = True
            if submission.done() and submission.cancelled():
                raise
    return handle, cancelled


#: Never copied into a record: the runner's credential channels.
_CHANNEL_NAMES = ("secrets", "agent-channel.json", "verifier-channel.json")
_REDACTED = "[redacted-gateway-key]"


def _scrub_secrets(root: Path, secrets: Sequence[str]) -> list[str]:
    """Redact each secret in text files; drop a binary file that holds one."""
    needles = [secret.encode("utf-8") for secret in secrets if secret]
    dropped: list[str] = []
    if not needles:
        return dropped
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        data = path.read_bytes()
        if not any(needle in data for needle in needles):
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            path.unlink()
            dropped.append(str(path.relative_to(root)))
            continue
        for secret in secrets:
            text = text.replace(secret, _REDACTED)
        path.write_text(text, encoding="utf-8")
    for path in root.rglob("*"):
        if path.is_file() and any(n in path.read_bytes() for n in needles):
            shutil.rmtree(root)
            raise ValueError("gateway smoke record still held key material")
    return dropped


def record_job(
    job_dir: Path,
    *,
    record_dir: Path,
    tag: str,
    proof_note: str,
    secrets: Sequence[str] = (),
) -> Path:
    """Copy one finished Harbor job to ``<record_dir>/<day>__<tag>/<start>``
    without the credential channels and with every *secret* redacted."""
    trials = resolve_trial_dirs(job_dir)
    starts = []
    for trial in trials:
        payload = json.loads((trial / "result.json").read_text(encoding="utf-8"))
        stamp = payload.get("started_at") or payload.get("finished_at")
        if stamp:
            starts.append(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
    started = min(starts) if starts else datetime.now(UTC)
    dest = record_dir / f"{started:%Y-%m-%d}__{tag}" / f"{started:%Y-%m-%d__%H-%M-%S}"
    if dest.exists():
        raise ValueError(f"gateway smoke record already exists: {dest}")
    shutil.copytree(job_dir, dest, ignore=shutil.ignore_patterns(*_CHANNEL_NAMES))
    dropped = _scrub_secrets(dest, secrets)
    lines = [
        "# Provenance",
        "",
        f"- Recorded: {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- Source: `ge registry smoke-gateway`, Harbor job `{job_dir.name}`",
        f"- {proof_note}",
        "",
    ]
    for trial in sorted(trials):
        payload = json.loads((trial / "result.json").read_text(encoding="utf-8"))
        agent = payload.get("agent_info") or {}
        model = (agent.get("model_info") or {}).get("name")
        rewards = (payload.get("verifier_result") or {}).get("rewards")
        lines.append(
            f"- Trial `{payload.get('id')}` ({trial.name}): "
            f"{agent.get('name')} {agent.get('version')}, model `{model}`, "
            f"started {payload.get('started_at')}, "
            f"finished {payload.get('finished_at')}, "
            f"rewards {rewards}, exception {payload.get('exception_info')}"
        )
    lines.extend(f"- Dropped (held gateway key material): `{name}`" for name in dropped)
    (dest / "PROVENANCE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


async def run_gateway_smoke(
    *,
    settings: Settings,
    task: Path,
    harness: str,
    gateway_model: str,
    proof_path: Path,
    registry_path: Path,
    timeout_seconds: float,
    judge: str | None = None,
    record_dir: Path | None = None,
    record_tag: str | None = None,
) -> GatewaySmokeProof:
    """Run one sanitized Harbor trial and retain proof only after success."""
    task = task.resolve()
    extra_env: dict[str, str] = {}
    if judge is not None:
        # A judged smoke task grades through the same gateway alias shape.
        # The selector shape the job_env CHECK admits (no `sk-` in a judge).
        if not is_self_hosted_judge_route(f"openai/{judge}"):
            raise ValueError("gateway smoke judge must be a self-hosted gateway alias")
        extra_env["REWARDKIT_JUDGE"] = f"openai/{judge}"
    if not (task / "task.toml").is_file():
        raise ValueError(f"gateway smoke task has no task.toml: {task}")
    control_plane = settings.meter.litellm_base_url
    key = settings.meter.litellm_master_key
    if not control_plane or not key:
        raise ValueError(
            "gateway smoke requires GE_METER__LITELLM_BASE_URL and "
            "GE_METER__LITELLM_MASTER_KEY"
        )
    # The proxy client owns both URL contracts: a prefixed control-plane URL
    # and the optional bare container-facing override.
    base_url = (
        LiteLlmProxyClient(
            base_url=control_plane,
            master_key=key,
            runtime_base_url=settings.meter.litellm_runtime_base_url,
        )
        .runtime(key)
        .base_url
    )
    snapshot = discover_harness_registry()
    plan = HarnessRegistryView.from_snapshot(snapshot).gateway_smoke_plan(
        harness, gateway_model
    )
    runner = LocalHarborRunner(
        settings.runner_work_dir / "gateway-smokes",
        harbor_bin=settings.runner.harbor_bin,
        environment=settings.runner.environment.value,
        n_concurrent_trials=1,
    )
    job_id = uuid4()
    spec = JobSpec(
        job_id=job_id,
        harbor_job_config={
            "n_attempts": 1,
            "agents": [{"name": harness, "model_name": plan.harbor_model}],
            "tasks": [{"path": str(task)}],
        },
        environment=settings.runner.environment.value,
        extra_env=extra_env,
        gateway_runtime=GatewayRuntime(
            key=key,
            base_url=base_url,
            protocol=plan.protocol,
        ),
    )
    handle, cancelled_during_submit = await _submit_despite_cancellation(runner, spec)
    failure: BaseException | None = None
    try:
        if cancelled_during_submit:
            raise asyncio.CancelledError
        try:
            async with asyncio.timeout(timeout_seconds):
                while handle.status in (RunStatus.PENDING, RunStatus.RUNNING):
                    await asyncio.sleep(1)
                    handle = await runner.status(handle)
        except TimeoutError:
            raise ValueError(
                f"gateway smoke timed out after {timeout_seconds:g}s"
            ) from None
        if handle.status is not RunStatus.SUCCEEDED or handle.output_dir is None:
            raise ValueError(
                f"gateway smoke failed: {handle.error or handle.status.value}"
            )
        await runner.collect(handle)
        trials = resolve_trial_dirs(handle.output_dir)
        if len(trials) != 1:
            raise ValueError(f"gateway smoke produced {len(trials)} trial results")
        proof = gateway_smoke_proof_from_trial_result(
            (trials[0] / "result.json").read_bytes(),
            harness=harness,
            gateway_model=gateway_model,
            protocol=GatewayProtocol(plan.protocol),
        )
        if record_dir is not None:
            # The runner's evidence GC removes the run dir; the benchmark's
            # dated jobs folder is the durable record.
            recorded = record_job(
                trials[0].parent,
                record_dir=record_dir,
                tag=record_tag or f"real-{harness}-self-hosted",
                proof_note=f"Proof: {proof.provider} {proof.gateway_model}, "
                f"trial `{proof.trial_id}`, {proof.trial_result_sha256}",
                secrets=[key],
            )
            logger.info("gateway smoke recorded at %s", recorded)
    except BaseException as exc:
        failure = exc
        try:
            await _terminate_active_smoke(runner, handle)
        except BaseException:
            logger.exception("gateway smoke termination also failed")
        raise
    finally:
        try:
            cleanup = await asyncio.to_thread(runner.discard_secrets, job_id)
            if not cleanup.complete:
                raise ValueError("gateway smoke credential cleanup did not complete")
        except BaseException:
            if failure is None:
                raise
            logger.exception("gateway smoke credential cleanup also failed")
    record_gateway_smoke_proof(proof_path, proof)
    refresh_harness_registry(
        registry_path,
        smoke_proof_path=proof_path,
        seed_proof_path=settings.registry.smoke_proof_seed,
        force=True,
    )
    return proof
