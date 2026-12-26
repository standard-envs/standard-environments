"""Publish one bounded native tail as recoverable live-stream records."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_cli_core.codex_projection import LIVE_PAUSED, Projection, ProjectionState
from ge_cli_core.harbor.reward_errors import JUDGE_KINDS
from ge_cli_core.harbor.task_instruction import (
    declared_step_names,
    is_step_name,
    read_task_toml,
    resolve_instruction_path,
)
from ge_cli_core.native_projection_registry import (
    SAME_FILE_PROJECTED_AGENTS,
    LiveSource,
    agent_log_name,
    live_profile_for,
)
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_cli_core.scrubber import scrub_structure
from ge_core.live.cost import estimate_live_cost
from ge_core.live.native_tail import (
    MAX_RAW_BYTES_PER_POLL,
    MAX_SOURCE_BYTES,
    CodexNativeTailer,
    NativeTailResult,
    RawTextNativeTailer,
    SourceProbe,
    TailLimitError,
    TailResume,
    TrialStepsState,
    file_has_exact_prefix,
    inspect_trial_steps,
    probe_source,
    read_relative_json,
    source_checkpoint_at,
    validate_live_file,
    verifier_stdout_matches_cursor,
)
from ge_core.live.task_log import read_task_live_log
from ge_core.live_trajectory import (
    MAX_CONFIG_BYTES,
    MAX_LIVE_STREAM_BYTES,
    LiveStepBatch,
    LiveStepState,
    LiveStreamFull,
    LiveStreamMeta,
    LiveStreamState,
    LiveTailCursor,
    LiveTier,
    append_step_batch,
    live_publication_lock,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_latest_step_batch,
    read_meta,
    read_step_records,
    read_step_state,
    read_steps_checkpoint,
    remove_step_state,
    remove_tail_cursor,
    write_authoritative,
    write_meta,
    write_step_state,
)

Scrub = Callable[[str], str]
_MAX_LABEL_BYTES = 1024
#: The largest sealed `agent/trajectory.json` any reader parses.
MAX_AUTHORITATIVE_BYTES = 64 * 1024 * 1024
_MAX_VERIFIER_DETAILS_BYTES = 2 * 1024 * 1024
_MAX_FINAL_DRAIN_POLLS = 2 * math.ceil(MAX_SOURCE_BYTES / MAX_RAW_BYTES_PER_POLL) + 3
_VERIFIER_EVIDENCE_PREFIX = "verifier/reward-details.json#sha256:"
_TERMINAL_STATES = frozenset(
    {LiveStreamState.COMPLETE, LiveStreamState.FAILED, LiveStreamState.CANCELLED}
)


@dataclass(frozen=True, slots=True)
class _StepTailOutcome:
    """One multi-step tail result paired with its proven Harbor step attribution."""

    result: NativeTailResult
    step_label: str | None = None
    instruction_step: str | None = None
    verifier_step_name: str | None = None
    evidence_prefix: str = _VERIFIER_EVIDENCE_PREFIX
    is_verifier: bool = False
    has_more_work: bool = False


class LiveTrialPublisher:
    """Bridge a native projector to the durable worker/SSE file contract."""

    def __init__(
        self,
        *,
        tailer: CodexNativeTailer | None = None,
        raw_tailer: RawTextNativeTailer | None = None,
        verifier_tailer: RawTextNativeTailer | None = None,
    ) -> None:
        """Use the given tailers, or default ones for native, raw and verifier logs."""
        self._tailer = tailer or CodexNativeTailer(estimate_cost=estimate_live_cost)
        self._raw_tailer = raw_tailer or RawTextNativeTailer(
            estimate_cost=estimate_live_cost
        )
        self._verifier_tailer = verifier_tailer or RawTextNativeTailer()
        self._retry_trials: set[Path] = set()
        # Trials whose stream file cannot take the waiting message: held paused.
        self._full_trials: dict[Path, str] = {}  # each to the stream it filled

    @property
    def active_tail_count(self) -> int:
        return (
            self._tailer.active_tail_count
            + self._raw_tailer.active_tail_count
            + self._verifier_tailer.active_tail_count
        )

    def evict(self, trial: Path) -> None:
        """Release speculative native state without changing durable output."""
        self._tailer.evict(trial)
        self._raw_tailer.evict(trial)
        self._verifier_tailer.evict(trial)
        self._retry_trials.discard(trial)

    def release(self, trial: Path) -> None:
        """Forget a trial that ended: its tails and its full-stream latch."""
        self.evict(trial)
        self._full_trials.pop(trial, None)

    def publish_degraded(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        detail: str,
        scrub: Scrub = shape_scrub,
        publish_if_empty: bool = True,
    ) -> LiveStreamMeta | None:
        """Publish a categorical failure without rebinding durable job state."""
        self.evict(trial)
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        if not publish_if_empty and previous is None and published is None:
            return None
        meta = LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name=_safe_label(agent_name, scrub) or "unknown",
            model_name=(
                published.model_name
                if published is not None
                else previous.model_name
                if previous is not None
                else None
            ),
            state=LiveStreamState.DEGRADED,
            last_step_id=last_step_id,
            estimated_cost_usd=(
                published.estimated_cost_usd
                if published is not None
                else previous.estimated_cost_usd
                if previous is not None
                else None
            ),
            total_tokens=(
                published.total_tokens
                if published is not None
                else previous.total_tokens
                if previous is not None
                else None
            ),
            detail=_safe_label(detail, scrub) or "live preview unavailable",
            live_tier=_live_tier(agent_name),
        )
        return write_meta(trial, meta)

    def publish(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        model_name: str | None = None,
        scrub: Scrub = shape_scrub,
        task_dir: Path | None = None,
        final: bool = False,
    ) -> LiveStreamMeta:
        """Publish one batch under the trial's lock; *final* says the agent phase ended,
        so what the agent tail holds is folded."""
        with live_publication_lock(trial):
            return self._publish_locked(
                trial,
                job_id=job_id,
                agent_name=agent_name,
                model_name=model_name,
                scrub=scrub,
                task_dir=task_dir,
                final=final,
            )

    def drain(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        model_name: str | None = None,
        scrub: Scrub = shape_scrub,
        task_dir: Path | None = None,
        final: bool = False,
    ) -> LiveStreamMeta:
        """Publish until the bounded agent-to-verifier stream stops advancing; *final*
        as in `publish`."""
        previous = _batch_progress(read_latest_step_batch(trial))
        latest: LiveStreamMeta | None = None
        max_polls = _MAX_FINAL_DRAIN_POLLS + 2 * len(_declared_steps(task_dir))
        for _ in range(max_polls):
            latest = self.publish(
                trial,
                job_id=job_id,
                agent_name=agent_name,
                model_name=model_name,
                scrub=scrub,
                task_dir=task_dir,
                final=final,
            )
            current = _batch_progress(read_latest_step_batch(trial))
            if current == previous and trial not in self._retry_trials:
                return latest
            previous = current
        assert latest is not None
        return latest

    def _publish_locked(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        model_name: str | None,
        scrub: Scrub,
        task_dir: Path | None = None,
        final: bool = False,
    ) -> LiveStreamMeta:
        """Append one crash-recoverable batch, then advance visible metadata."""
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        if previous is not None and previous.state in _TERMINAL_STATES:
            self.release(trial)
            return previous
        if self._full_trials.get(trial) == stream_ref and previous is not None:
            return previous  # the stream file only grows, so a retry cannot fit
        safe_agent_name = _safe_label(agent_name, scrub) or "unknown"
        safe_configured_model = _safe_label(model_name, scrub)
        # Read each time: the folder is a bundle named by its digest and never changes.
        live_log = read_task_live_log(task_dir)
        declared_steps = _declared_steps(task_dir)
        live_tier = LiveTier.RAW if live_log else _live_tier(agent_name)
        self._retry_trials.discard(trial)

        try:
            step_state = (
                _load_step_state(trial, stream_ref=stream_ref)
                if declared_steps
                else None
            )
            outcome = (
                self._tail_multistep(
                    trial,
                    declared_steps=declared_steps,
                    step_state=step_state,
                    published=published,
                    agent_name=agent_name,
                    last_step_id=last_step_id,
                    model_name=safe_configured_model,
                    scrub=scrub,
                    final=final,
                    live_log=live_log,
                )
                if step_state is not None
                else None
            )
            result = (
                outcome.result
                if outcome is not None
                else self._tail(
                    trial,
                    agent_name=agent_name,
                    last_step_id=last_step_id,
                    model_name=safe_configured_model,
                    scrub=scrub,
                    final=final,
                    live_log=live_log,
                )
            )
            if result.has_unread_input or (
                outcome is not None and outcome.has_more_work
            ):
                # Consume known bytes; a fully read unfinished turn needs another event.
                self._retry_trials.add(trial)
            if (
                outcome is None
                and result.source_exhausted
                and result.cursor is not None
                and result.cursor.source.startswith("agent/")
                and (published is None or published.cursor != result.cursor)
            ):
                # An exhausted new agent cursor still needs its verifier handoff.
                self._retry_trials.add(trial)
            projected = result.projection.steps
            if outcome is not None and step_state is not None:
                projected = _apply_step_metadata(
                    task_dir,
                    outcome,
                    step_state,
                    result.cursor,
                    projected,
                    last_step_id,
                )
            elif (
                task_dir is not None and last_step_id == 0 and result.cursor is not None
            ):
                projected = _open_on_the_request(task_dir, projected)
            evidence_digests = (
                dict(published.evidence_digests) if published is not None else {}
            )
            evidence_steps: list[dict[str, Any]] = []
            if (
                result.cursor is not None
                and result.source_exhausted
                and (
                    outcome.is_verifier
                    if outcome is not None
                    else result.cursor.source == "verifier/test-stdout.txt"
                )
            ):
                verifier_step = outcome.verifier_step_name if outcome else None
                evidence_prefix = (
                    outcome.evidence_prefix if outcome else _VERIFIER_EVIDENCE_PREFIX
                )
                candidate_steps, candidate_evidence = _read_verifier_judge_steps(
                    trial,
                    after_step_id=last_step_id + len(projected),
                    published_digests=evidence_digests,
                    step_name=verifier_step,
                    evidence_prefix=evidence_prefix,
                )
                if verifier_stdout_matches_cursor(
                    trial, result.cursor, step_name=verifier_step
                ):
                    if outcome is not None and outcome.step_label is not None:
                        candidate_steps = _label_steps(
                            candidate_steps, outcome.step_label
                        )
                    evidence_steps = candidate_steps
                    evidence_digests = candidate_evidence
                else:
                    self._retry_trials.add(trial)
            steps = _scrub_steps([*projected, *evidence_steps], scrub, last_step_id)
            next_last_step_id = steps[-1]["step_id"] if steps else last_step_id
            projected_model = result.projection.agent.get("model_name")
            safe_model_name = (
                _safe_label(projected_model, scrub)
                or (published.model_name if published is not None else None)
                or (previous.model_name if previous is not None else None)
                or safe_configured_model
            )
            safe_agent_version = _safe_label(
                result.projection.agent.get("version"), scrub
            ) or (published.agent_version if published is not None else None)
            safe_agent_extra = _safe_extra(
                result.projection.agent.get("extra"), scrub
            ) or (published.agent_extra if published is not None else {})
            estimated_cost = (
                result.projection.estimated_cost_usd
                if result.projection.estimated_cost_usd is not None
                else published.estimated_cost_usd
                if published is not None
                else previous.estimated_cost_usd
                if previous is not None
                else None
            )
            total_tokens = (
                result.projection.total_tokens
                if result.projection.total_tokens is not None
                else published.total_tokens
                if published is not None
                else previous.total_tokens
                if previous is not None
                else None
            )
            if result.cursor is not None and (
                published is None
                or steps
                or published.cursor != result.cursor
                or published.evidence_digests != evidence_digests
            ):
                batch = LiveStepBatch(
                    stream_ref=stream_ref,
                    cursor=result.cursor,
                    steps=steps,
                    last_step_id=next_last_step_id,
                    model_name=safe_model_name,
                    agent_version=safe_agent_version,
                    agent_extra=safe_agent_extra,
                    estimated_cost_usd=estimated_cost,
                    total_tokens=total_tokens,
                    evidence_digests=evidence_digests,
                )
                try:
                    append_step_batch(trial, batch)
                except LiveStreamFull as exc:
                    self._full_trials[trial] = stream_ref
                    raise TailLimitError(LIVE_PAUSED) from exc
                if step_state is not None:
                    _fold_batch_into_state(step_state, batch)
                    _save_step_state(trial, step_state, MAX_LIVE_STREAM_BYTES)
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=safe_agent_name,
                model_name=safe_model_name,
                state=LiveStreamState.RUNNING,
                last_step_id=next_last_step_id,
                estimated_cost_usd=estimated_cost,
                total_tokens=total_tokens,
                live_tier=live_tier,
            )
            return write_meta(trial, meta)
        except TailLimitError as exc:
            self.evict(trial)
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=safe_agent_name,
                model_name=(
                    published.model_name
                    if published is not None
                    else previous.model_name
                    if previous is not None
                    else safe_configured_model
                ),
                state=LiveStreamState.DEGRADED,
                last_step_id=last_step_id,
                estimated_cost_usd=(
                    published.estimated_cost_usd
                    if published is not None
                    else previous.estimated_cost_usd
                    if previous is not None
                    else None
                ),
                total_tokens=(
                    published.total_tokens
                    if published is not None
                    else previous.total_tokens
                    if previous is not None
                    else None
                ),
                detail=str(exc),
                live_tier=live_tier,
            )
            return write_meta(trial, meta)
        except Exception:
            # The projector may have consumed bytes that were not published.
            # Every storage/scrubbing failure must rebuild from durable state.
            self.evict(trial)
            raise

    def _tail_multistep(
        self,
        trial: Path,
        *,
        declared_steps: tuple[str, ...],
        step_state: LiveStepState,
        published: LiveStepBatch | None,
        agent_name: str,
        last_step_id: int,
        model_name: str | None,
        scrub: Scrub,
        final: bool,
        live_log: str | None,
    ) -> _StepTailOutcome:
        """Select and tail the next unread Harbor step archive or active root source."""
        disk = inspect_trial_steps(trial, declared_steps)
        active_index = _proven_active_prefix(declared_steps, disk)
        profile = None if live_log else live_profile_for(agent_name)
        uses_sessions = (
            profile is not None and profile.source is LiveSource.SESSIONS_DIR
        )
        active_name = declared_steps[active_index] if active_index is not None else None
        active_a = active_name if active_name not in disk.archived_agent else None
        active_v = active_name if active_name not in disk.archived_verifier else None

        def probe_agent(step: str | None) -> tuple[str, SourceProbe] | None:
            """Probe active or archived agent source, preferring sessions first."""
            if uses_sessions and (
                sess := probe_source(trial, kind="sessions", step_name=step)
            ):
                return "sessions", sess
            raw = probe_source(
                trial,
                kind="agent",
                agent_name=agent_name,
                live_log=live_log,
                step_name=step,
            )
            return ("agent", raw) if raw else None

        def tail_agent(
            kind: str, step: str | None, prior: LiveTailCursor | None, is_final: bool
        ) -> NativeTailResult:
            """Tail one probed agent source with explicit multi-step resume context."""
            self._verifier_tailer.evict(trial)
            res = TailResume(step, prior, published)
            if kind == "sessions":
                self._raw_tailer.evict(trial)
                return self._tailer.tail(
                    trial, last_step_id=last_step_id, final=is_final, resume=res
                )
            self._tailer.evict(trial)
            return self._raw_tailer.tail(
                trial,
                last_step_id=last_step_id,
                agent_name=agent_name,
                model_name=model_name,
                scrub=scrub,
                final=is_final,
                live_log=live_log,
                resume=res,
            )

        def try_verifier(
            step: str | None,
            label: str | None,
            is_final: bool,
            *,
            only_announced: bool = False,
        ) -> _StepTailOutcome | None:
            """Tail one verifier source while stdout or judge steps remain."""
            v_probe = probe_source(trial, kind="verifier", step_name=step)
            if v_probe is None:
                return None
            announced = _inode_key(v_probe.identity) in step_state.announced_verifiers
            if only_announced and not announced:
                return None
            prior = _match_cursor(
                step_state, v_probe, "verifier/test-stdout.txt" if step else None
            )
            prefix = (
                f"steps/{label}/verifier/reward-details.json#sha256:"
                if label
                else _VERIFIER_EVIDENCE_PREFIX
            )
            if announced and prior is not None and v_probe.size <= prior.offset:
                judges, _ = _read_verifier_judge_steps(
                    trial,
                    after_step_id=last_step_id,
                    published_digests=dict(published.evidence_digests)
                    if published
                    else {},
                    step_name=step,
                    evidence_prefix=prefix,
                )
                if not judges:
                    return None
            self._tailer.evict(trial)
            self._raw_tailer.evict(trial)
            result = self._verifier_tailer.tail_verifier(
                trial,
                last_step_id=last_step_id,
                agent_name=agent_name,
                scrub=scrub,
                final=is_final,
                resume=TailResume(step, prior, published, announced),
            )
            return _StepTailOutcome(
                result, label, None, step, prefix, True, step is not None
            )

        # Topology 2: root-retained combined `live_log` (never moved by Harbor).
        if live_log is not None and not live_log.startswith("agent/"):
            for name in declared_steps:
                if name in disk.archived_verifier and (
                    hit := try_verifier(name, name, True, only_announced=True)
                ):
                    return hit
            if root := probe_source(
                trial, kind="agent", agent_name=agent_name, live_log=live_log
            ):
                prior = _match_cursor(step_state, root)
                if root.size > (prior.offset if prior else 0):
                    res = tail_agent("agent", None, prior, final)
                    if _made_progress(res, prior) or not res.source_exhausted:
                        opening = (
                            declared_steps[0]
                            if last_step_id == 0
                            and active_index == 0
                            and not (disk.archived_agent or disk.archived_verifier)
                            else None
                        )
                        more = res.source_exhausted and (
                            bool(disk.archived_verifier)
                            or probe_source(trial, kind="verifier") is not None
                        )
                        return _StepTailOutcome(res, None, opening, has_more_work=more)
            for name in declared_steps:
                if name in disk.archived_verifier and (
                    hit := try_verifier(name, name, True)
                ):
                    return hit
            return try_verifier(None, active_v, final) or _StepTailOutcome(
                _idle_result(agent_name, published)
            )

        # Topology 1: per-step `agent/` logs archived into `steps/<name>/agent/`.
        cfg = read_relative_json(trial, "config.json", max_bytes=MAX_CONFIG_BYTES)
        agent_cfg = cfg.get("agent") if isinstance(cfg, dict) else None
        resume_traj = (
            isinstance(agent_cfg, dict) and agent_cfg.get("resume_trajectory") is True
        )
        structured_raw = live_log is None and agent_name in SAME_FILE_PROJECTED_AGENTS
        mid_move = active_a if active_a and active_a in disk.archived_verifier else None
        root_probe = probe_agent(None)
        last_archived: str | None = None

        for idx, name in enumerate(declared_steps):
            if name == mid_move and root_probe is not None:
                kind, probe = root_probe
                prior = _match_cursor(step_state, probe)
                if prior is None or prior.offset < probe.size:
                    res = tail_agent(kind, None, prior, True)
                    if _made_progress(res, prior) or not res.source_exhausted:
                        return _StepTailOutcome(res, name, name, has_more_work=True)
            elif name in disk.archived_agent and (arch := probe_agent(name)):
                kind, arch_probe = arch
                prior, partial = _resolve_archived_cursor(
                    trial,
                    step_state,
                    active_index,
                    idx,
                    name,
                    arch_probe,
                    root_probe,
                    last_archived,
                    resume_traj,
                )
                if partial:
                    return _StepTailOutcome(_idle_result(agent_name, published))
                if arch_probe.size > (prior.offset if prior else 0):
                    # Hold split secrets on raw copies only when root extends them.
                    cum_raw = (
                        resume_traj
                        and kind == "agent"
                        and not structured_raw
                        and root_probe is not None
                        and root_probe[1].identity != arch_probe.identity
                        and root_probe[1].size >= arch_probe.size
                        and file_has_exact_prefix(
                            trial,
                            prefix_source=arch_probe.source,
                            target_source=root_probe[1].source,
                        )
                        is not None
                    )
                    res = tail_agent(kind, name, prior, not cum_raw)
                    if _made_progress(res, prior) or not (
                        res.source_exhausted or (cum_raw and res.holds_pending)
                    ):
                        return _StepTailOutcome(res, name, name, has_more_work=True)
                last_archived = arch_probe.source
            if name in disk.archived_verifier and (
                hit := try_verifier(name, name, True)
            ):
                return hit

        agent_result = _idle_result(agent_name, published)
        has_root_v = probe_source(trial, kind="verifier") is not None
        if root_probe is not None:
            kind, probe = root_probe
            prior = _resolve_active_root_cursor(
                trial, step_state, probe, active_a, last_archived, resume_traj
            )
            agent_result = tail_agent(kind, None, prior, final)
            read_all = agent_result.holds_pending and not agent_result.has_unread_input
            if _made_progress(agent_result, prior) or not (
                agent_result.source_exhausted or read_all
            ):
                more = agent_result.source_exhausted and has_root_v
                return _StepTailOutcome(
                    agent_result, active_a, active_a, has_more_work=more
                )

        if has_root_v:
            if agent_result.holds_pending and root_probe is not None:
                kind, probe = root_probe
                folded = tail_agent(kind, None, _match_cursor(step_state, probe), True)
                if folded.projection.steps or folded.cursor != agent_result.cursor:
                    self._verifier_tailer.evict(trial)
                    return _StepTailOutcome(
                        folded, active_a, active_a, has_more_work=True
                    )
            if hit := try_verifier(None, active_v, final):
                return hit
        return _StepTailOutcome(agent_result)

    def _tail(
        self,
        trial: Path,
        *,
        agent_name: str,
        last_step_id: int,
        model_name: str | None = None,
        scrub: Scrub,
        final: bool = False,
        live_log: str | None = None,
    ) -> NativeTailResult:
        """Pin Codex to its first durable shape, with a raw-text floor."""
        published = read_latest_step_batch(trial)
        if (
            published is not None
            and published.cursor.source == "verifier/test-stdout.txt"
        ):
            return self._verifier_tailer.tail_verifier(
                trial,
                last_step_id=last_step_id,
                agent_name=agent_name,
                scrub=scrub,
                final=final,
            )
        agent_result = self._tail_agent(
            trial,
            agent_name=agent_name,
            last_step_id=last_step_id,
            published=published,
            model_name=model_name,
            scrub=scrub,
            final=final,
            live_log=live_log,
        )
        # Every byte read but a last record with no end yet counts as exhausted here:
        # once the phase has ended, the fold takes that record as it stands.
        read_all = agent_result.holds_pending and not agent_result.has_unread_input
        if (
            agent_result.projection.steps
            or (
                agent_result.cursor is not None
                and (published is None or agent_result.cursor != published.cursor)
            )
            or not (agent_result.source_exhausted or read_all)
        ):
            return agent_result
        verifier_result = self._verifier_tailer.tail_verifier(
            trial,
            last_step_id=last_step_id,
            agent_name=agent_name,
            scrub=scrub,
            final=final,
        )
        if verifier_result.cursor is None:
            return agent_result
        if agent_result.holds_pending:
            folded = self._tail_agent(
                trial,
                agent_name=agent_name,
                last_step_id=last_step_id,
                published=published,
                model_name=model_name,
                scrub=scrub,
                final=True,
                live_log=live_log,
            )
            if folded.projection.steps or folded.cursor != agent_result.cursor:
                # The verifier has started, so the agent phase is over: what the agent
                # tail still held is shown first, and the next poll hands off.
                self._verifier_tailer.evict(trial)
                return folded
        self._tailer.evict(trial)
        self._raw_tailer.evict(trial)
        return verifier_result

    def _tail_agent(
        self,
        trial: Path,
        *,
        agent_name: str,
        last_step_id: int,
        published: LiveStepBatch | None,
        model_name: str | None = None,
        scrub: Scrub,
        final: bool = False,
        live_log: str | None = None,
    ) -> NativeTailResult:
        """Tail the *live_log* its task names, else the agent's structured source, else
        its `agent/<name>.txt`; *final* folds what the agent-txt tail still holds."""
        profile = None if live_log else live_profile_for(agent_name)
        if profile is not None and profile.source is LiveSource.SESSIONS_DIR:
            # The rollout tree is the structured source; `agent/<name>.txt` is
            # the declared fallback and, once chosen, stays chosen.
            if published is not None and published.cursor.source.startswith(
                "agent/sessions/"
            ):
                self._raw_tailer.evict(trial)
                return self._tailer.tail(trial, last_step_id=last_step_id)
            if (
                published is not None
                and published.cursor.source == f"agent/{agent_log_name(agent_name)}"
            ):
                self._tailer.evict(trial)
                return self._raw_tailer.tail(
                    trial,
                    last_step_id=last_step_id,
                    agent_name=agent_name,
                    model_name=model_name,
                    scrub=scrub,
                    final=final,
                )
            structured = self._tailer.tail(trial, last_step_id=last_step_id)
            if structured.cursor is not None:
                self._raw_tailer.evict(trial)
                return structured
            raw = self._raw_tailer.tail(
                trial,
                last_step_id=last_step_id,
                agent_name=agent_name,
                model_name=model_name,
                scrub=scrub,
                final=final,
            )
            if not raw.projection.steps:
                return NativeTailResult(
                    raw.projection,
                    None,
                    source_exhausted=raw.source_exhausted,
                    has_unread_input=raw.has_unread_input,
                    holds_pending=raw.holds_pending,
                )
            return raw
        self._tailer.evict(trial)
        return self._raw_tailer.tail(
            trial,
            last_step_id=last_step_id,
            agent_name=agent_name,
            model_name=model_name,
            scrub=scrub,
            final=final,
            live_log=live_log,
        )

    def publish_terminal(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        state: LiveStreamState,
        trial_id: UUID | None,
        scrub: Scrub = shape_scrub,
    ) -> LiveStreamMeta:
        with live_publication_lock(trial):
            return self._publish_terminal_locked(
                trial,
                job_id=job_id,
                state=state,
                trial_id=trial_id,
                scrub=scrub,
            )

    def _publish_terminal_locked(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        state: LiveStreamState,
        trial_id: UUID | None,
        scrub: Scrub,
    ) -> LiveStreamMeta:
        """Seal a stream and replace its preview with trusted Harbor output."""
        if state not in _TERMINAL_STATES:
            raise ValueError("terminal publication requires a terminal state")
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        if previous is not None and previous.state in _TERMINAL_STATES:
            if previous.state is not state or previous.trial_id != trial_id:
                raise ValueError("terminal publication identity changed")
            return previous.model_copy(
                update={
                    "authoritative_trajectory": read_authoritative(
                        trial, stream_ref=stream_ref
                    )
                }
            )
        trajectory = read_trajectory_source(trial)
        authoritative: dict[str, Any] | None = None
        detail = None
        try:
            if trajectory is not None:
                try:
                    candidate = scrub_structure(trajectory, scrub)
                    if not isinstance(candidate, dict):
                        raise ValueError("authoritative trajectory has invalid shape")
                    authoritative = candidate
                    write_authoritative(trial, authoritative, stream_ref=stream_ref)
                except Exception:  # noqa: BLE001 -- categorical telemetry only
                    authoritative = None
                    detail = "authoritative trajectory is unavailable"
            else:
                detail = "authoritative trajectory is unavailable"
            metrics = (
                authoritative.get("final_metrics")
                if authoritative is not None
                else None
            )
            raw_cost = (
                metrics.get("total_cost_usd") if isinstance(metrics, dict) else None
            )
            cost: float | None = None
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                candidate_cost = float(raw_cost)
                if math.isfinite(candidate_cost) and candidate_cost >= 0:
                    cost = candidate_cost
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=previous.agent_name if previous is not None else "unknown",
                model_name=(
                    published.model_name
                    if published is not None
                    else previous.model_name
                    if previous is not None
                    else None
                ),
                state=state,
                last_step_id=last_step_id,
                estimated_cost_usd=(
                    cost
                    if cost is not None
                    else published.estimated_cost_usd
                    if published is not None
                    else previous.estimated_cost_usd
                    if previous is not None
                    else None
                ),
                total_tokens=(
                    published.total_tokens
                    if published is not None
                    else previous.total_tokens
                    if previous is not None
                    else None
                ),
                trial_id=trial_id,
                detail=detail,
                live_tier=previous.live_tier if previous is not None else None,
                authoritative_trajectory=authoritative,
            )
            durable = write_meta(trial, meta)
            return durable
        finally:
            self.release(trial)
            remove_tail_cursor(trial)
            remove_step_state(trial)

    def _durable_state(
        self, trial: Path, job_id: UUID | str
    ) -> tuple[str, LiveStreamMeta | None, LiveStepBatch | None, int]:
        stream_ref = make_stream_ref(job_id, trial.name)
        previous = read_meta(trial)
        published = read_latest_step_batch(trial)
        if previous is not None and not _same_stream(previous.stream_ref, stream_ref):
            self.evict(trial)
            raise ValueError("live stream job identity changed")
        if (
            published is not None
            and not _same_stream(published.stream_ref, stream_ref)
            and (published.stream_ref is not None or previous is None)
        ):
            self.evict(trial)
            raise ValueError("live batch job identity changed")
        last_step_id = max(
            0,
            previous.last_step_id if previous is not None else 0,
            published.last_step_id if published is not None else 0,
        )
        return stream_ref, previous, published, last_step_id


def _live_tier(agent_name: str) -> LiveTier:
    profile = live_profile_for(agent_name)
    return profile.tier if profile is not None else LiveTier.RAW


def _same_stream(value: str | None, expected: str) -> bool:
    if value is None:
        return False
    try:
        return parse_stream_ref(value) == parse_stream_ref(expected)
    except ValueError:
        return False


def _batch_progress(batch: LiveStepBatch | None) -> tuple[Any, ...] | None:
    """Compare committed input and output, excluding an empty source selection."""
    if batch is None:
        return None
    cursor = batch.cursor
    if not (
        cursor.offset
        or cursor.event_count
        or batch.last_step_id
        or batch.evidence_digests
    ):
        return None
    return (
        cursor.source,
        cursor.device,
        cursor.inode,
        cursor.offset,
        cursor.checkpoint_sha256,
        cursor.event_count,
        batch.last_step_id,
        tuple(sorted(batch.evidence_digests.items())),
    )


def _safe_label(value: Any, scrub: Scrub) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = scrub(value)
    return candidate if len(candidate.encode()) <= _MAX_LABEL_BYTES else None


def _safe_extra(value: Any, scrub: Scrub) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    safe: dict[str, str] = {}
    for key, item in value.items():
        safe_key = _safe_label(key, scrub)
        safe_value = _safe_label(item, scrub)
        if safe_key is not None and safe_value is not None:
            safe[safe_key] = safe_value
    return safe


def _read_verifier_judge_steps(
    trial: Path,
    *,
    after_step_id: int,
    published_digests: dict[str, str],
    step_name: str | None = None,
    evidence_prefix: str = _VERIFIER_EVIDENCE_PREFIX,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    payload = (
        _read_verifier_details(trial)
        if step_name is None
        else _read_verifier_details(trial, step_name=step_name)
    )
    if payload is None:
        return [], dict(published_digests)
    _raw, value = payload
    steps: list[dict[str, Any]] = []
    evidence = {
        key: digest
        for key, digest in published_digests.items()
        if not key.startswith(evidence_prefix)
    }
    grouped: dict[str, list[tuple[str, dict[str, Any], str]]] = {}
    for label, entry_identity, detail in _judge_details(value):
        status = detail.get("status")
        attempts = detail.get("attempts")
        if (
            not isinstance(label, str)
            or not isinstance(status, str)
            or type(attempts) is not int
            or attempts < 0
        ):
            continue
        identity_digest = hashlib.sha256(entry_identity.encode()).hexdigest()
        identity = f"{evidence_prefix}{identity_digest}"
        grouped.setdefault(identity, []).append(
            (label, detail, _judge_semantic_digest(detail))
        )

    for identity, entries in grouped.items():
        assignments = _reconcile_judge_occurrences(
            identity, entries, published_digests=published_digests
        )
        for index, (label, detail, semantic_digest) in enumerate(entries):
            evidence_key, previous_digest = assignments[index]
            evidence[evidence_key] = semantic_digest
            if previous_digest == semantic_digest:
                continue
            status = detail["status"]
            attempts = detail["attempts"]
            retries = max(0, attempts - 1)
            attempt_label = "attempt" if attempts == 1 else "attempts"
            retry_label = "retry" if retries == 1 else "retries"
            steps.append(
                {
                    "step_id": after_step_id + len(steps) + 1,
                    "timestamp": None,
                    "source": "system",
                    "message": (
                        f"Judge {label} {status} after {attempts} {attempt_label} "
                        f"({retries} {retry_label})."
                    ),
                    "extra": {
                        "phase": "verifier",
                        "status": status,
                        "kind": "judge_attempts",
                        "attempts": attempts,
                        "retries": retries,
                    },
                }
            )
    return steps, evidence


def _judge_semantic_digest(detail: dict[str, Any]) -> str:
    semantic = json.dumps(
        {
            "kind": detail.get("kind"),
            "status": detail.get("status"),
            "attempts": detail.get("attempts"),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return f"sha256:{hashlib.sha256(semantic).hexdigest()}"


def _reconcile_judge_occurrences(
    identity: str,
    entries: list[tuple[str, dict[str, Any], str]],
    *,
    published_digests: dict[str, str],
) -> dict[int, tuple[str, str | None]]:
    previous = _judge_occurrence_slots(identity, published_digests)
    remaining = set(range(len(entries)))
    assignments: dict[int, tuple[str, str | None]] = {}
    unmatched_slots: list[tuple[int, str]] = []
    for occurrence, previous_digest in previous:
        match = next(
            (
                index
                for index in sorted(remaining)
                if entries[index][2] == previous_digest
            ),
            None,
        )
        if match is None:
            unmatched_slots.append((occurrence, previous_digest))
            continue
        assignments[match] = (
            f"{identity}#occurrence:{occurrence}",
            previous_digest,
        )
        remaining.remove(match)

    for (occurrence, previous_digest), index in zip(
        unmatched_slots, sorted(remaining), strict=False
    ):
        assignments[index] = (
            f"{identity}#occurrence:{occurrence}",
            previous_digest,
        )
        remaining.remove(index)

    next_occurrence = (
        max((occurrence for occurrence, _digest in previous), default=0) + 1
    )
    for index in sorted(remaining):
        assignments[index] = (
            f"{identity}#occurrence:{next_occurrence}",
            None,
        )
        next_occurrence += 1
    return assignments


def _judge_occurrence_slots(
    identity: str, published_digests: dict[str, str]
) -> list[tuple[int, str]]:
    slots: list[tuple[int, str]] = []
    occurrence_prefix = f"{identity}#occurrence:"
    for key, digest in published_digests.items():
        if key == identity:
            slots.append((1, digest))
            continue
        if not key.startswith(occurrence_prefix):
            continue
        try:
            occurrence = int(key.removeprefix(occurrence_prefix))
        except ValueError:
            continue
        if occurrence > 0:
            slots.append((occurrence, digest))
    return sorted(slots)


def _judge_details(value: Any) -> list[tuple[str, str, dict[str, Any]]]:
    if not isinstance(value, dict):
        return []
    details: list[tuple[str, str, dict[str, Any]]] = []
    for label, candidate in value.items():
        entries = candidate if isinstance(candidate, list) else [candidate]
        for index, entry in enumerate(entries):
            # Review finding (PR 1174 follow-up, non-string judge kind) does not
            # apply: rewardkit writes `kind` as a string, and production holds only
            # agent, llm and programmatic.
            if not isinstance(entry, dict) or entry.get("kind") not in JUDGE_KINDS:
                continue
            suffix = f"[{index + 1}]" if len(entries) > 1 else ""
            rendered_label = f"{label}{suffix}"
            details.append(
                (rendered_label, _judge_component_identity(label, entry), entry)
            )
    return details


def _judge_component_identity(label: str, detail: dict[str, Any]) -> str:
    criteria: list[dict[str, Any]] = []
    raw_criteria = detail.get("criteria")
    if isinstance(raw_criteria, list):
        for criterion in raw_criteria:
            if not isinstance(criterion, dict):
                continue
            criteria.append(
                {
                    key: criterion[key]
                    for key in ("id", "name", "weight", "description", "negate")
                    if key in criterion
                }
            )
    stable = {
        "label": label,
        "kind": detail.get("kind"),
        "judge": detail.get("judge"),
        "criteria": criteria,
    }
    return json.dumps(stable, sort_keys=True, separators=(",", ":"), default=str)


def _read_verifier_details(
    trial: Path, *, step_name: str | None = None
) -> tuple[bytes, Any] | None:
    """The verifier's reward-details.json bytes and JSON, or None when it cannot be
    read as a stable, bounded regular file through unfollowed descriptors."""
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or os.open not in os.supports_dir_fd
    ):
        return None
    directory_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    )
    descriptors: list[int] = []
    try:
        trial_fd = os.open(trial, directory_flags)
        descriptors.append(trial_fd)
        base_fd = trial_fd
        if step_name is not None:
            if not is_step_name(step_name):
                return None
            steps_fd = os.open("steps", directory_flags, dir_fd=trial_fd)
            descriptors.append(steps_fd)
            step_fd = os.open(step_name, directory_flags, dir_fd=steps_fd)
            descriptors.append(step_fd)
            if not stat.S_ISDIR(os.fstat(steps_fd).st_mode) or not stat.S_ISDIR(
                os.fstat(step_fd).st_mode
            ):
                return None
            base_fd = step_fd
        verifier_fd = os.open("verifier", directory_flags, dir_fd=base_fd)
        descriptors.append(verifier_fd)
        source_fd = os.open("reward-details.json", file_flags, dir_fd=verifier_fd)
        descriptors.append(source_fd)
        trial_stat = os.fstat(trial_fd)
        verifier_stat = os.fstat(verifier_fd)
        before = os.fstat(source_fd)
        # A task's `[verifier] user` owns these until Harbor's end-of-run chown, so the
        # file passes the same rule as every native log (`validate_live_file`).
        try:
            validate_live_file(before)
        except TailLimitError:
            return None
        if (
            not stat.S_ISDIR(trial_stat.st_mode)
            or not stat.S_ISDIR(verifier_stat.st_mode)
            or before.st_size < 0
            or before.st_size > _MAX_VERIFIER_DETAILS_BYTES
        ):
            return None
        raw = bytearray()
        while len(raw) < before.st_size:
            chunk = os.read(source_fd, before.st_size - len(raw))
            if not chunk:
                return None
            raw.extend(chunk)
        if os.read(source_fd, 1):
            return None
        after = os.fstat(source_fd)
        if _source_snapshot(after) != _source_snapshot(before):
            return None
        payload = bytes(raw)
        return payload, json.loads(payload)
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


#: Bytes the stream's JSON writes as-is, and the escapes that take two bytes.
_PLAIN = bytes(b for b in range(256) if b >= 0x20 and b not in b'"\\')
_SHORT_ESCAPES = b'\b\f\n\r\t"\\'


def _json_string_bytes(chunk: bytes) -> int:
    """*chunk*'s size inside a JSON string: control bytes become `\\uXXXX` (six
    bytes) or a two-byte escape, as do `"` and `\\`; UTF-8 is written as-is."""
    escaped = chunk.translate(None, _PLAIN)
    return len(chunk) + len(escaped) + 4 * len(escaped.translate(None, _SHORT_ESCAPES))


def _read_unfollowed(path: Path) -> bytes | None:
    """A regular file read whole; the final component is never a link (its
    directory is the caller's to vouch for). Pauses the view past the stream file."""
    if not hasattr(os, "O_NOFOLLOW"):
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        # A step larger than the stream file can never be appended: pause before
        # reading it, as appending would, rather than hold it in memory first.
        if info.st_size > MAX_LIVE_STREAM_BYTES:
            raise TailLimitError(LIVE_PAUSED)
        payload = bytearray()
        encoded = 0
        while chunk := os.read(descriptor, 1024 * 1024):
            payload.extend(chunk)
            encoded += _json_string_bytes(chunk)
            if encoded > MAX_LIVE_STREAM_BYTES:
                raise TailLimitError(LIVE_PAUSED)
        return bytes(payload)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _declared_steps(task_dir: Path | None) -> tuple[str, ...]:
    """Declared Harbor `[[steps]]` names in declaration order, else `()`."""
    names = declared_step_names(read_task_toml(task_dir)) if task_dir else []
    return tuple(names) if names and all(is_step_name(n) for n in names) else ()


def _proven_active_prefix(
    declared_steps: tuple[str, ...], disk: TrialStepsState
) -> int | None:
    """Index of the latest contiguous started declared step, or None if unprovable."""
    if disk.has_undeclared or not disk.existing:
        return None
    last = -1
    for idx, name in enumerate(declared_steps):
        if name in disk.existing:
            if idx != last + 1:
                return None
            last = idx
    return last if last >= 0 else None


def _inode_key(identity: tuple[int, int]) -> str:
    """Stable string key for a `(st_dev, st_ino)` file identity."""
    return f"{identity[0]}:{identity[1]}"


def _cursor_at(
    trial: Path,
    probe: SourceProbe,
    offset: int,
    *,
    events: int = 0,
    expected_ckpt: str | None = None,
) -> LiveTailCursor | None:
    """Build a cursor for *probe* at *offset* if its checkpoint exists and matches."""
    ckpt = source_checkpoint_at(trial, relative_source=probe.source, offset=offset)
    if ckpt is None or (expected_ckpt is not None and ckpt[2] != expected_ckpt):
        return None
    return LiveTailCursor(
        source=probe.source,
        device=probe.identity[0],
        inode=probe.identity[1],
        offset=offset,
        checkpoint_sha256=ckpt[2],
        event_count=events,
    )


def _match_cursor(
    state: LiveStepState, probe: SourceProbe, root_source: str | None = None
) -> LiveTailCursor | None:
    """Return durable cursor matching *probe*'s inode (and *root_source* if moved)."""
    for candidate in (
        state.cursors_by_source.get(probe.source),
        state.cursors_by_inode.get(_inode_key(probe.identity)),
    ):
        if candidate is None or (candidate.device, candidate.inode) != probe.identity:
            continue
        if root_source is None or candidate.source in (probe.source, root_source):
            return candidate
    return None


def _resolve_archived_cursor(
    trial: Path,
    step_state: LiveStepState,
    active_index: int | None,
    idx: int,
    step_name: str,
    arch_probe: SourceProbe,
    root_probe: tuple[str, SourceProbe] | None,
    last_archived: str | None,
    resume_traj: bool,
) -> tuple[LiveTailCursor | None, bool]:
    """Resolve cursor for an archived agent file; second value flags partial copy."""
    root_rel = arch_probe.source.removeprefix(f"steps/{step_name}/")
    prior = _match_cursor(step_state, arch_probe, root_rel)
    if prior is not None or not resume_traj:
        return prior, False
    cur_root = None
    if root_probe is not None and root_probe[1].identity != arch_probe.identity:
        cur_root = step_state.cursors_by_inode.get(_inode_key(root_probe[1].identity))
        if active_index == idx and (
            (cur_root is not None and arch_probe.size < cur_root.offset)
            or arch_probe.size < root_probe[1].size
        ):
            return None, True
    seen: list[LiveTailCursor] = []
    for c in (
        cur_root,
        step_state.cursors_by_source.get(root_rel),
        *(c for c in step_state.cursors_by_inode.values() if c.source == root_rel),
    ):
        if c is not None and c not in seen:
            seen.append(c)
    for prev in seen:
        done = (
            root_probe is not None
            and (prev.device, prev.inode) == root_probe[1].identity
            and active_index is not None
            and active_index > idx
            and prev.offset >= arch_probe.size
        )
        if not (done or arch_probe.size >= prev.offset):
            continue
        off = arch_probe.size if done else prev.offset
        matched = _cursor_at(
            trial,
            arch_probe,
            off,
            events=prev.event_count,
            expected_ckpt=None if done else prev.checkpoint_sha256,
        )
        if matched is not None:
            if off == arch_probe.size:
                step_state.cursors_by_source[arch_probe.source] = matched
                step_state.cursors_by_inode[_inode_key(arch_probe.identity)] = matched
                write_step_state(trial, step_state)
            return matched, False
    if last_archived and (
        prefix := file_has_exact_prefix(
            trial, prefix_source=last_archived, target_source=arch_probe.source
        )
    ):
        return _cursor_at(trial, arch_probe, prefix[0], expected_ckpt=prefix[1]), False
    return None, False


def _resolve_active_root_cursor(
    trial: Path,
    step_state: LiveStepState,
    probe: SourceProbe,
    active_step: str | None,
    last_archived: str | None,
    resume_traj: bool,
) -> LiveTailCursor | None:
    """Resolve active root cursor; check prefix once per step transition only."""
    prior = _match_cursor(step_state, probe)
    arch = step_state.cursors_by_source.get(last_archived) if last_archived else None
    prior_off = prior.offset if prior else 0
    if not (
        resume_traj
        and arch
        and arch.offset > prior_off
        and (active_step is None or active_step not in step_state.step_has_output)
    ):
        return prior
    assert last_archived is not None
    prefix = file_has_exact_prefix(
        trial, prefix_source=last_archived, target_source=probe.source
    )
    if prefix is None or (off := min(prefix[0], arch.offset)) <= prior_off:
        return prior
    return (
        _cursor_at(trial, probe, off, events=prior.event_count if prior else 0) or prior
    )


def _apply_step_metadata(
    task_dir: Path | None,
    outcome: _StepTailOutcome,
    step_state: LiveStepState,
    cursor: LiveTailCursor | None,
    projected: list[dict[str, Any]],
    last_step_id: int,
) -> list[dict[str, Any]]:
    """Attach proven step label and prepend per-step instruction once when due."""
    if outcome.step_label is not None:
        projected = _label_steps(projected, outcome.step_label)
    step = outcome.instruction_step
    if (
        not projected
        or task_dir is None
        or step is None
        or cursor is None
        or step in step_state.step_has_output
        or _inode_key((cursor.device, cursor.inode)) in step_state.inodes_with_output
    ):
        return projected
    for item in projected:
        if item.get("source") == "user":
            return projected
        if item.get("source") == "agent":
            break
    step_dir = task_dir / "steps" / step
    if not is_step_name(step) or step_dir.parent.is_symlink() or step_dir.is_symlink():
        return projected
    raw = _read_unfollowed(step_dir / "instruction.md")
    try:
        text = raw.decode("utf-8") if raw else None
    except UnicodeDecodeError:
        return projected
    if text is None:
        return projected
    req = {
        "step_id": last_step_id + 1,
        "timestamp": datetime.now(UTC).isoformat(),
        "source": "user",
        "message": text,
        "extra": {"trajectory_name": f"steps/{step}"},
    }
    return [req, *({**s, "step_id": s["step_id"] + 1} for s in projected)]


def _made_progress(result: NativeTailResult, prior: LiveTailCursor | None) -> bool:
    """True when *result* emitted steps or advanced its durable cursor past *prior*."""
    c = result.cursor
    return bool(result.projection.steps) or (
        c is not None and (c.offset > 0 or c.event_count > 0) and c != prior
    )


def _idle_result(agent_name: str, published: LiveStepBatch | None) -> NativeTailResult:
    """Zero-step result keeping the last durable cursor when caught up."""
    agent: dict[str, Any] = {
        "name": agent_name,
        "version": None,
        "model_name": None,
        "extra": {},
    }
    return NativeTailResult(
        Projection(state=ProjectionState.SUPPORTED, agent=agent, steps=[]),
        published.cursor if published is not None else None,
        source_exhausted=True,
    )


def _fold_batch_into_state(state: LiveStepState, batch: LiveStepBatch) -> None:
    """Fold one durable `LiveStepBatch` into the local incremental `LiveStepState`."""
    c = batch.cursor
    ino_key = _inode_key((c.device, c.inode))
    state.cursors_by_source[c.source] = state.cursors_by_inode[ino_key] = c
    if (
        c.source == "verifier/test-stdout.txt"
        or c.source.endswith("/verifier/test-stdout.txt")
    ) and ino_key not in state.announced_verifiers:
        state.announced_verifiers.append(ino_key)
    if not batch.steps:
        return
    labeled = False
    for step in batch.steps:
        extra = step.get("extra")
        traj = extra.get("trajectory_name") if isinstance(extra, dict) else None
        if isinstance(traj, str) and traj.startswith("steps/"):
            labeled = True
            if (name := traj.removeprefix("steps/")) not in state.step_has_output:
                state.step_has_output.append(name)
    if not labeled and ino_key not in state.inodes_with_output:
        state.inodes_with_output.append(ino_key)


def _save_step_state(trial: Path, state: LiveStepState, offset: int) -> None:
    """Stamp *state* with `steps.jsonl`'s checkpoint at *offset* and persist it."""
    if ckpt := read_steps_checkpoint(trial, offset=offset):
        state.steps_device, state.steps_inode, _, state.steps_checkpoint_sha256 = ckpt
        state.steps_offset = min(offset, ckpt[2])
        write_step_state(trial, state)


def _load_step_state(trial: Path, *, stream_ref: str) -> LiveStepState:
    """Load `.ge-live/step-state.json` and fold only delta records past EOF."""
    cached = read_step_state(trial, stream_ref=stream_ref)
    ckpt = read_steps_checkpoint(trial, offset=cached.steps_offset if cached else 0)
    if ckpt is None:
        return LiveStepState(stream_ref=stream_ref)
    dev, ino, size, suffix_sha = ckpt
    valid = (
        cached is not None
        and (cached.steps_device, cached.steps_inode) == (dev, ino)
        and cached.steps_offset <= size
        and cached.steps_checkpoint_sha256 == suffix_sha
    )
    if valid and cached is not None and cached.steps_offset == size:
        return cached
    state = cached if valid and cached else LiveStepState(stream_ref=stream_ref)
    records, new_offset = read_step_records(
        trial, after_offset=state.steps_offset if valid else 0
    )
    for raw_record in records:
        try:
            record = json.loads(raw_record)
            if isinstance(record, dict) and "cursor" in record:
                _fold_batch_into_state(state, LiveStepBatch.model_validate(record))
        except (ValueError, RecursionError):
            continue
    _save_step_state(trial, state, new_offset)
    return state


def _label_steps(steps: list[dict[str, Any]], step_name: str) -> list[dict[str, Any]]:
    """Attach `extra.trajectory_name` without mutating input steps."""
    label = f"steps/{step_name}"
    return [
        {
            **s,
            "extra": {
                **(s["extra"] if isinstance(s.get("extra"), dict) else {}),
                "trajectory_name": label,
            },
        }
        for s in steps
    ]


def _task_instruction(task_dir: Path) -> str | None:
    """446: the request Harbor gives the agent, the text the final document opens
    on; *task_dir* comes from the watcher's validated trial `config.json`."""
    # Multi-step trials keep agent logs under trial/steps/<name>/agent, which the
    # tailer does not read yet, so this opens only single-step-shaped streams.
    path = resolve_instruction_path(task_dir)
    if path is None:
        return None
    text = _read_unfollowed(path)
    if not text:
        return None
    if path.parent != task_dir:
        text += b"\n\n[multi-step task: the first step's instruction]"
    try:
        return text.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _open_on_the_request(
    task_dir: Path, steps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """446: a stream's first steps open on the task instruction unless the harness
    echoes its own `user` step before its first `agent` step (codex does)."""
    if not steps:
        return steps
    for step in steps:
        if step.get("source") == "user":
            return steps
        if step.get("source") == "agent":
            break
    instruction = _task_instruction(task_dir)
    if instruction is None:
        return steps
    request = {
        "step_id": 1,
        "timestamp": datetime.now(UTC).isoformat(),
        "source": "user",
        "message": instruction,
    }
    return [request, *({**step, "step_id": step["step_id"] + 1} for step in steps)]


def read_trajectory_source(trial: Path) -> dict[str, Any] | None:
    """The sealed `agent/trajectory.json` of a trial directory, read safely."""
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or os.open not in os.supports_dir_fd
    ):
        return None
    directory_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    )
    descriptors: list[int] = []
    try:
        trial_fd = os.open(trial, directory_flags)
        descriptors.append(trial_fd)
        agent_fd = os.open("agent", directory_flags, dir_fd=trial_fd)
        descriptors.append(agent_fd)
        source_fd = os.open("trajectory.json", file_flags, dir_fd=agent_fd)
        descriptors.append(source_fd)
        trial_stat = os.fstat(trial_fd)
        agent_stat = os.fstat(agent_fd)
        before = os.fstat(source_fd)
        if (
            not stat.S_ISDIR(trial_stat.st_mode)
            or not stat.S_ISDIR(agent_stat.st_mode)
            or not stat.S_ISREG(before.st_mode)
            or trial_stat.st_uid != os.geteuid()
            or agent_stat.st_uid != os.geteuid()
            or before.st_uid != os.geteuid()
            or stat.S_IMODE(before.st_mode) & 0o022
            or before.st_nlink != 1
            or before.st_size < 0
            or before.st_size > MAX_AUTHORITATIVE_BYTES
        ):
            return None
        payload = bytearray()
        while len(payload) < before.st_size:
            chunk = os.read(source_fd, before.st_size - len(payload))
            if not chunk:
                return None
            payload.extend(chunk)
        if os.read(source_fd, 1):
            return None
        after = os.fstat(source_fd)
        if _source_snapshot(after) != _source_snapshot(before):
            return None
        value = json.loads(payload)
        return value if isinstance(value, dict) else None
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _source_snapshot(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_uid,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _scrub_steps(
    steps: list[dict[str, Any]], scrub: Scrub, last_step_id: int
) -> list[dict[str, Any]]:
    scrubbed: list[dict[str, Any]] = []
    expected_step_id = last_step_id + 1
    for step in steps:
        try:
            candidate = json.loads(
                scrub(json.dumps(step, ensure_ascii=False, separators=(",", ":")))
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("scrubber returned an invalid preview step") from exc
        if (
            not isinstance(candidate, dict)
            or type(candidate.get("step_id")) is not int
            or candidate.get("step_id") != expected_step_id
            or not isinstance(candidate.get("source"), str)
            or not isinstance(candidate.get("message"), str)
            or not (
                candidate.get("timestamp") is None
                or isinstance(candidate.get("timestamp"), str)
            )
        ):
            raise ValueError("scrubber returned an invalid preview step")
        scrubbed.append(candidate)
        expected_step_id += 1
    return scrubbed
