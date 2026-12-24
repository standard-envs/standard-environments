"""Operator bootstrap for one retained platform-gateway harness proof."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from ge_cli import COMMAND
from ge_cli._harbor import resolve_trial_dirs
from ge_cli_core.harbor import supervisor
from ge_cli_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    open_confined_bytes,
    read_confined_bytes,
    read_confined_text,
    resolve_chosen_root,
)
from ge_cli_core.models.model_shapes import is_self_hosted_judge_route
from ge_cloud_run_identity import CloudRunIdentityTokenProvider
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor.harness_registry import (
    GatewaySmokeProof,
    HarnessRegistryView,
    discover_harness_registry,
    gateway_smoke_proof_from_trial_result,
    record_gateway_smoke_proof,
    refresh_harness_registry,
    trial_agent_tokens,
)
from ge_core.ports.gateway_route import GatewayProtocol, GatewayRuntime
from ge_core.ports.runner import JobSpec, RunStatus

logger = logging.getLogger(__name__)
_TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
_SUBMIT_SETTLEMENT_GRACE_SECONDS = 5.0
_ROLLBACK_SETTLEMENT_GRACE_SECONDS = 1.0


async def _terminate_active_smoke(runner, handle) -> None:
    """Request cancellation and require bounded terminal acknowledgement."""
    # The supervisor may use Harbor's whole kill grace before a cancel settles.
    async with asyncio.timeout(supervisor._PROCESS_GROUP_GRACE_SECONDS + 10):
        current = handle
        while current.status not in _TERMINAL:
            current = await runner.cancel(current)
            if current.status in _TERMINAL:
                return
            await asyncio.sleep(0.25)
            current = await runner.status(current)


async def _finish_despite_cancellation(awaitable):
    """Finish a lifecycle handshake before reporting task cancellation."""
    operation = asyncio.create_task(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(operation)
            break
        except asyncio.CancelledError:
            cancelled = True
            if operation.done() and operation.cancelled():
                raise
    return result, cancelled


async def _submit_despite_cancellation(runner, spec):
    """Give submit a bounded chance to return a handle after cancellation."""
    operation = asyncio.create_task(runner.submit_abandonable(spec))
    try:
        return await asyncio.shield(operation), False
    except asyncio.CancelledError:
        try:
            result, _ = await _finish_despite_cancellation(
                asyncio.wait_for(
                    asyncio.shield(operation),
                    timeout=_SUBMIT_SETTLEMENT_GRACE_SECONDS,
                )
            )
        except TimeoutError:
            # Cancelling an ``asyncio.to_thread`` task does not stop its worker.
            # Fence the runner's process-launch boundary, or recover the handle
            # if launch already won the race, so the caller can terminate it.
            rollback = asyncio.create_task(runner.rollback_submission(spec.job_id))
            try:
                handle, _ = await _finish_despite_cancellation(
                    asyncio.wait_for(
                        asyncio.shield(rollback),
                        timeout=_ROLLBACK_SETTLEMENT_GRACE_SECONDS,
                    )
                )
            except TimeoutError:
                handle = None
                rollback.add_done_callback(_consume_task_result)
            operation.add_done_callback(_consume_task_result)
            return handle, True
        return result, True


def _consume_task_result(task: asyncio.Task) -> None:
    """Retrieve a late daemon-backed lifecycle result after its caller left."""
    if not task.cancelled():
        task.exception()


async def _single_gateway_token_count(
    proxy: LiteLlmProxyClient, token_id: str
) -> int | None:
    """Read LiteLLM spend logs once before revocation; never retry or wait."""
    # Review note: LiteLLM flushes spend logs asynchronously (PROXY_BATCH_WRITE_AT=10s);
    # read once without retry or timed wait per CLAUDE.md Code rule 10.
    try:
        usage = await proxy.key_usage(token_id)
    except LiteLlmProxyError:
        logger.warning("gateway smoke could not read LiteLLM key_usage")
        return None
    if usage is None:
        return None
    if usage.requests <= usage.failed_requests:
        return 0
    return usage.prompt_tokens + usage.completion_tokens


#: Never copied into a record: the runner's credential channels.
_CHANNEL_NAMES = ("secrets", "agent-channel.json", "verifier-channel.json")
_REDACTED = "[redacted-gateway-key]"


def _redact_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replace every non-empty secret in *text*, longest match first."""
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, _REDACTED)
    return text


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
        path.write_text(_redact_secrets(text, secrets), encoding="utf-8")
    for path in root.rglob("*"):
        if path.is_file() and any(n in path.read_bytes() for n in needles):
            shutil.rmtree(root)
            raise ValueError("gateway smoke record still held key material")
    return dropped


def _copy_regular_tree(src_root: Path, dst_root: Path) -> list[str]:
    """Copy regular files under *src_root* to *dst_root*, skipping links/specials."""
    skipped: list[str] = []

    def _copy_dir(src_dir: Path, dst_dir: Path) -> None:
        """Recursively stream regular files from *src_dir* into *dst_dir*."""
        dst_dir.mkdir(parents=True, exist_ok=True)
        # Review finding shown invalid: no container can swap a directory here.
        # record_job runs after the job succeeded and was collected, when Harbor
        # has removed the trial's containers; another process of the same user is
        # outside what this guards against.
        for entry in sorted(src_dir.iterdir()):
            if entry.name in _CHANNEL_NAMES:
                continue
            rel = entry.relative_to(src_root).as_posix()
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                skipped.append(rel)
                continue
            target = dst_dir / entry.name
            if stat.S_ISDIR(st.st_mode):
                _copy_dir(entry, target)
            elif stat.S_ISREG(st.st_mode):
                try:
                    with open_confined_bytes(entry, root=src_root) as src_stream:
                        file_stat = os.fstat(src_stream.fileno())
                        with target.open("wb") as dst_stream:
                            shutil.copyfileobj(src_stream, dst_stream)
                    os.chmod(target, stat.S_IMODE(file_stat.st_mode) & 0o777)
                    os.utime(target, ns=(file_stat.st_atime_ns, file_stat.st_mtime_ns))
                except ConfinedReadRefusedError:
                    target.unlink(missing_ok=True)
                    skipped.append(rel)
                    continue
            else:
                skipped.append(rel)

    dst_root.parent.mkdir(parents=True, exist_ok=True)
    dst_root.mkdir(exist_ok=False)
    try:
        _copy_dir(src_root, dst_root)
    except BaseException:
        shutil.rmtree(dst_root, ignore_errors=True)
        raise
    return skipped


def _format_provenance_code_span(name: str, secrets: Sequence[str]) -> str:
    """Redact secrets, escape control chars, and wrap in a CommonMark code span."""
    redacted = _redact_secrets(name, secrets)
    escaped = redacted.encode("unicode_escape").decode("ascii")
    fence = "`" * (
        max((len(m.group(0)) for m in re.finditer(r"`+", escaped)), default=0) + 1
    )
    if escaped.startswith(("`", " ")) or escaped.endswith(("`", " ")):
        return f"{fence} {escaped} {fence}"
    return f"{fence}{escaped}{fence}"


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
    resolved_job_dir = resolve_chosen_root(job_dir)
    trials = resolve_trial_dirs(resolved_job_dir)
    starts = []
    for trial in trials:
        payload = json.loads(
            read_confined_text(
                trial / "result.json", root=resolved_job_dir, encoding="utf-8"
            )
        )
        stamp = payload.get("started_at") or payload.get("finished_at")
        if stamp:
            starts.append(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
    started = min(starts) if starts else datetime.now(UTC)
    dest = record_dir / f"{started:%Y-%m-%d}__{tag}" / f"{started:%Y-%m-%d__%H-%M-%S}"
    if dest.exists():
        raise ValueError(f"gateway smoke record already exists: {dest}")
    try:
        skipped = _copy_regular_tree(resolved_job_dir, dest)
    except FileExistsError as exc:
        raise ValueError(f"gateway smoke record already exists: {dest}") from exc
    dropped = _scrub_secrets(dest, secrets)
    lines = [
        "# Provenance",
        "",
        f"- Recorded: {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- Source: `{COMMAND} registry smoke-gateway`, Harbor job `{job_dir.name}`",
        f"- {proof_note}",
        "",
    ]
    for trial in sorted(trials):
        payload = json.loads(
            read_confined_text(
                trial / "result.json", root=resolved_job_dir, encoding="utf-8"
            )
        )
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
    for name in dropped:
        entry = _format_provenance_code_span(name, secrets)
        lines.append(f"- Dropped (held gateway key material): {entry}")
    for name in skipped:
        entry = _format_provenance_code_span(name, secrets)
        lines.append(f"- Skipped (symlink or non-regular entry): {entry}")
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
    agent_kwargs: dict[str, object] | None = None,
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
    if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 3600:
        raise ValueError("gateway smoke timeout must be between 0 and 3600 seconds")
    proxy = LiteLlmProxyClient(
        base_url=control_plane,
        master_key=key,
        runtime_base_url=settings.meter.litellm_runtime_base_url,
        identity_token_provider=(
            CloudRunIdentityTokenProvider(
                settings.meter.litellm_identity_token_audience,
                credentials_file=settings.meter.litellm_identity_credentials_file,
            )
            if settings.meter.litellm_identity_token_audience
            else None
        ),
    )
    snapshot = discover_harness_registry()
    plan = HarnessRegistryView.from_snapshot(snapshot).gateway_smoke_plan(
        harness, gateway_model
    )
    if plan.channel is None:
        raise ValueError("gateway smoke requires a proven delivery channel")
    runner = LocalHarborRunner(
        settings.runner_work_dir / "gateway-smokes",
        harbor_bin=settings.runner.harbor_bin,
        environment=settings.runner.environment.value,
        n_concurrent_trials=1,
    )
    job_id = uuid4()
    key_alias = f"ge-smoke-{job_id}"
    grant = None
    handle = None
    failure: BaseException | None = None
    try:
        grant, cancelled_during_mint = await _finish_despite_cancellation(
            proxy.mint_scoped_key(
                alias=key_alias,
                models=(gateway_model,) if judge is None else (gateway_model, judge),
                max_budget_usd=0.10,
                duration=f"{math.ceil(timeout_seconds) + 60}s",
                metadata={
                    "purpose": "operator-harness-smoke",
                    "job_id": str(job_id),
                },
            )
        )
        smoke_key = grant.secret.get_secret_value()
        if cancelled_during_mint:
            raise asyncio.CancelledError
        spec = JobSpec(
            job_id=job_id,
            harbor_job_config={
                "n_attempts": 1,
                "gateway_channel": plan.channel.as_mapping(),
                "agents": [
                    {
                        "name": harness,
                        "model_name": plan.harbor_model,
                        **({"kwargs": agent_kwargs} if agent_kwargs else {}),
                    }
                ],
                "tasks": [{"path": str(task)}],
            },
            environment=settings.runner.environment.value,
            extra_env=extra_env,
            gateway_runtime=GatewayRuntime(
                key=smoke_key,
                base_url=proxy.runtime(smoke_key).base_url,
                protocol=plan.protocol,
            ),
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                handle, cancelled_during_submit = await _submit_despite_cancellation(
                    runner, spec
                )
                if cancelled_during_submit:
                    raise asyncio.CancelledError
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
        output_dir = resolve_chosen_root(handle.output_dir)
        trials = resolve_trial_dirs(output_dir)
        if len(trials) != 1:
            raise ValueError(f"gateway smoke produced {len(trials)} trial results")
        result_bytes = read_confined_bytes(trials[0] / "result.json", root=output_dir)
        proof = gateway_smoke_proof_from_trial_result(
            result_bytes,
            harness=harness,
            gateway_model=gateway_model,
            protocol=GatewayProtocol(plan.protocol),
        )
        agent_tokens = trial_agent_tokens(result_bytes)
        if agent_tokens <= 0:
            # Non-judged smoke tasks use non-LLM verifiers; judged smokes share
            # the scoped key with the judge and must skip this fallback.
            if judge is not None:
                raise ValueError(
                    "gateway smoke trial recorded no token usage: "
                    f"tokens={agent_tokens} "
                    "(gateway fallback skipped: shared judge key)"
                )
            gateway_tokens = await _single_gateway_token_count(proxy, grant.token_id)
            if gateway_tokens is None or gateway_tokens <= 0:
                gateway_detail = (
                    "unavailable" if gateway_tokens is None else str(gateway_tokens)
                )
                raise ValueError(
                    "gateway smoke trial recorded no token usage: "
                    f"tokens={agent_tokens} (gateway tokens={gateway_detail}; "
                    "LiteLLM spend logs may lag up to ~10s)"
                )
        # Only proven trials are copied into --record-dir (durable proof folders);
        # failed run dirs remain in runner_work_dir until evidence GC.
        if record_dir is not None:
            # The runner's evidence GC removes the run dir; the benchmark's
            # dated jobs folder is the durable record.
            recorded = record_job(
                trials[0].parent,
                record_dir=record_dir,
                tag=record_tag or f"real-{harness}-{proof.provider}",
                proof_note=f"Proof: {proof.provider} {proof.gateway_model}, "
                f"trial `{proof.trial_id}`, {proof.trial_result_sha256}",
                secrets=[key, smoke_key],
            )
            logger.info("gateway smoke recorded at %s", recorded)
    except BaseException as exc:
        failure = exc
        try:
            if handle is not None:
                await _terminate_active_smoke(runner, handle)
        except BaseException:
            logger.exception("gateway smoke termination also failed")
        raise
    finally:
        try:
            try:
                cleanup = await asyncio.to_thread(runner.discard_secrets, job_id)
                if not cleanup.complete:
                    raise ValueError(
                        "gateway smoke credential cleanup did not complete"
                    )
            finally:
                if grant is not None:
                    _, cancelled_during_revoke = await _finish_despite_cancellation(
                        proxy.revoke_virtual_key(grant.token_id)
                    )
                    if cancelled_during_revoke:
                        raise asyncio.CancelledError
                else:
                    _, cancelled_during_revoke = await _finish_despite_cancellation(
                        proxy.revoke_virtual_key_alias(key_alias)
                    )
                    if cancelled_during_revoke:
                        raise asyncio.CancelledError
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
