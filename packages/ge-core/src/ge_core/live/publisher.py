"""Publish one bounded native tail as recoverable live-stream records."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_cli_core.codex_projection import LIVE_PAUSED, Projection, ProjectionState
from ge_cli_core.file_scrub import before_registered_secret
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
    CodexNativeTailer,
    NativeTailResult,
    RawTextNativeTailer,
    SourceProbe,
    TailLimitError,
    TailResume,
    TrialStepsState,
    decode_to_boundary,
    file_has_exact_prefix,
    inspect_trial_steps,
    probe_source,
    read_relative_json,
    read_source_slice,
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
_VERIFIER_EVIDENCE_PREFIX = "verifier/reward-details.json#sha256:"
_TERMINAL_STATES = frozenset(
    {LiveStreamState.COMPLETE, LiveStreamState.FAILED, LiveStreamState.CANCELLED}
)


@dataclass(frozen=True, slots=True)
class _StepCtx:
    """Shared per-publish multi-step inputs passed to step progression helpers."""

    trial: Path
    state: LiveStepState
    published: LiveStepBatch | None
    agent: str
    step_id: int
    model: str | None
    scrub: Scrub
    final: bool
    live_log: str | None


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
    consumed_verifiers: tuple[LiveTailCursor, ...] = ()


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

    def _drain_progress(self, trial: Path) -> tuple[Any, ...]:
        """Durable batch progress plus in-memory tailer read positions for *trial*."""
        return (
            _batch_progress(read_latest_step_batch(trial)),
            *(
                getattr(tailer, "read_position", lambda _: None)(trial)
                for tailer in (self._tailer, self._raw_tailer, self._verifier_tailer)
            ),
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
        """Publish until bounded reads and source transitions stop advancing."""
        previous, stalled = self._drain_progress(trial), 0
        while True:
            latest = self.publish(
                trial,
                job_id=job_id,
                agent_name=agent_name,
                model_name=model_name,
                scrub=scrub,
                task_dir=task_dir,
                final=final,
            )
            current = self._drain_progress(trial)
            if current[0] == previous[0] and trial not in self._retry_trials:
                return latest
            if current == previous:
                stalled += 1
                if stalled >= 2:
                    return latest
            else:
                stalled, previous = 0, current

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
            ctx = (
                _StepCtx(
                    trial,
                    step_state,
                    published,
                    agent_name,
                    last_step_id,
                    safe_configured_model,
                    scrub,
                    final,
                    live_log,
                )
                if step_state is not None
                else None
            )
            outcome = (
                self._tail_multistep(ctx, declared_steps) if ctx is not None else None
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
                    for consumed in (
                        outcome.consumed_verifiers if outcome is not None else ()
                    ):
                        done = batch.model_copy(
                            update={"cursor": consumed, "steps": []}
                        )
                        with suppress(LiveStreamFull):
                            append_step_batch(trial, done)
                        _fold_batch_into_state(step_state, done)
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
        self, ctx: _StepCtx, declared_steps: tuple[str, ...]
    ) -> _StepTailOutcome:
        """Select and tail the next unread frontier step archive or active source."""
        trial, state = ctx.trial, ctx.state
        start_idx = min(state.completed_prefix, len(declared_steps))
        disk = inspect_trial_steps(trial, declared_steps, from_index=start_idx)
        active_idx = _proven_active_prefix(declared_steps, disk)
        profile = None if ctx.live_log else live_profile_for(ctx.agent)
        uses_sessions = bool(profile and profile.source is LiveSource.SESSIONS_DIR)
        active_name = declared_steps[active_idx] if active_idx is not None else None
        active_a = active_name if active_name not in disk.archived_agent else None
        active_v = active_name if active_name not in disk.archived_verifier else None
        dirty = False

        def done(out: _StepTailOutcome) -> _StepTailOutcome:
            """Persist frontier or held-verifier updates before returning."""
            if dirty:
                write_step_state(trial, state)
            return out

        def mark_completed(idx: int, last_arch: str | None = None) -> None:
            """Advance the completed-step frontier once Harbor has moved past *idx*."""
            nonlocal dirty
            if active_idx is not None and idx < active_idx and not state.held_verifiers:
                state.completed_prefix = idx + 1
                if last_arch is not None:
                    state.last_archived_source = last_arch
                dirty = True

        def probe_agent(
            step: str | None, label: str | None
        ) -> tuple[str, SourceProbe, bool] | None:
            """Probe agent source, preserving any durable per-step Codex choice."""
            raw = probe_source(
                trial,
                kind="agent",
                agent_name=ctx.agent,
                live_log=ctx.live_log,
                step_name=step,
            )
            if not uses_sessions:
                return ("agent", raw, True) if raw else None
            pinned = state.step_agent_kind.get(label) if label else None
            if pinned is None and raw is not None:
                root_rel = raw.source.removeprefix(f"steps/{step}/") if step else None
                prior = _match_cursor(state, raw, root_rel)
                if prior and (prior.offset > 0 or prior.event_count > 0):
                    pinned = "agent"
            if pinned == "agent":
                return ("agent", raw, True) if raw else None
            if sess := probe_source(trial, kind="sessions", step_name=step):
                return "sessions", sess, True
            return (
                None
                if pinned == "sessions"
                else (("agent", raw, False) if raw else None)
            )

        def tail_agent(
            kind: str,
            step: str | None,
            prior: LiveTailCursor | None,
            is_final: bool,
            *,
            pinned: bool = True,
        ) -> NativeTailResult:
            """Tail one probed agent source with explicit multi-step resume context."""
            self._verifier_tailer.evict(trial)
            res = TailResume(step, prior, ctx.published)
            if kind == "sessions":
                self._raw_tailer.evict(trial)
                return self._tailer.tail(
                    trial, last_step_id=ctx.step_id, final=is_final, resume=res
                )
            self._tailer.evict(trial)
            out = self._raw_tailer.tail(
                trial,
                last_step_id=ctx.step_id,
                agent_name=ctx.agent,
                model_name=ctx.model,
                scrub=ctx.scrub,
                final=is_final,
                live_log=ctx.live_log,
                resume=res,
            )
            if uses_sessions and not pinned and not out.projection.steps:
                return NativeTailResult(
                    out.projection,
                    None,
                    out.source_exhausted,
                    out.has_unread_input,
                    out.holds_pending,
                )
            return out

        def try_verifier(
            step: str | None, label: str | None, *, only_announced: bool = False
        ) -> _StepTailOutcome | None:
            """Tail one verifier source with cross-step scrub carry when needed."""
            nonlocal dirty
            if (vp := probe_source(trial, kind="verifier", step_name=step)) is None:
                return None
            ann = _inode_key(vp.identity) in state.announced_verifiers
            if only_announced and not ann:
                return None
            prior = _match_cursor(
                state, vp, "verifier/test-stdout.txt" if step else None
            )
            pfx = _evidence_prefix(label)
            held_sz = state.held_verifiers.get(vp.source)
            unchanged_held = held_sz is not None and vp.size <= held_sz
            if ann and ((prior and vp.size <= prior.offset) or unchanged_held):
                digests = dict(ctx.published.evidence_digests) if ctx.published else {}
                judges, _ = _read_verifier_judge_steps(
                    trial,
                    after_step_id=ctx.step_id,
                    published_digests=digests,
                    step_name=step,
                    evidence_prefix=pfx,
                )
                if not judges:
                    return None
                if unchanged_held:
                    return _v_outcome(
                        _idle_result(ctx.agent, ctx.published),
                        label,
                        step,
                        step is not None,
                    )
            self._tailer.evict(trial)
            self._raw_tailer.evict(trial)
            if other := [s for s in state.held_verifiers if s != vp.source]:
                self._verifier_tailer.evict(trial)
                dirty = True
                return _carry_verifier(
                    ctx,
                    other,
                    probe=vp,
                    prior=prior,
                    step=step,
                    label=label,
                    announced=ann,
                )
            res = self._verifier_tailer.tail_verifier(
                trial,
                last_step_id=ctx.step_id,
                agent_name=ctx.agent,
                scrub=ctx.scrub,
                final=False,
                resume=TailResume(step, prior, ctx.published, ann),
            )
            if _read_all_held(res):
                state.held_verifiers[vp.source], dirty = vp.size, True
                if not _made_progress(res, prior) and ann:
                    return None
            elif state.held_verifiers.pop(vp.source, None) is not None:
                dirty = True
            return _v_outcome(
                res,
                label,
                step,
                step is not None or (ctx.final and bool(state.held_verifiers)),
            )

        def flush_held() -> _StepTailOutcome | None:
            """Flush remaining held verifier prefixes at true end-of-trial."""
            nonlocal dirty
            if not (ctx.final and state.held_verifiers):
                return None
            dirty = True
            return _carry_verifier(ctx, list(state.held_verifiers))

        # Topology 2: root-retained combined `live_log` (never moved by Harbor).
        if ctx.live_log is not None and not ctx.live_log.startswith("agent/"):
            for name in declared_steps[start_idx:]:
                if name in disk.archived_verifier and (
                    hit := try_verifier(name, name, only_announced=True)
                ):
                    return done(hit)
            if root := probe_source(
                trial, kind="agent", agent_name=ctx.agent, live_log=ctx.live_log
            ):
                prior = _match_cursor(state, root)
                if root.size > (prior.offset if prior else 0):
                    res = tail_agent("agent", None, prior, ctx.final)
                    if _source_busy(res, prior):
                        opening = (
                            declared_steps[0]
                            if ctx.step_id == 0
                            and active_idx == 0
                            and not (disk.archived_agent or disk.archived_verifier)
                            else None
                        )
                        has_v = (
                            bool(disk.archived_verifier)
                            or probe_source(trial, kind="verifier") is not None
                            or (ctx.final and bool(state.held_verifiers))
                        )
                        return done(
                            _StepTailOutcome(
                                res,
                                None,
                                opening,
                                has_more_work=(
                                    res.source_exhausted or _read_all_held(res)
                                )
                                and has_v,
                            )
                        )
            for idx in range(start_idx, len(declared_steps)):
                name = declared_steps[idx]
                if name in disk.archived_verifier and (hit := try_verifier(name, name)):
                    return done(hit)
                mark_completed(idx)
            return done(
                try_verifier(None, active_v)
                or flush_held()
                or _StepTailOutcome(_idle_result(ctx.agent, ctx.published))
            )

        # Topology 1: per-step `agent/` logs archived into `steps/<name>/agent/`.
        cfg = read_relative_json(trial, "config.json", max_bytes=MAX_CONFIG_BYTES)
        agent_cfg = cfg.get("agent") if isinstance(cfg, dict) else None
        resume_traj = (
            isinstance(agent_cfg, dict) and agent_cfg.get("resume_trajectory") is True
        )
        structured_raw = (
            ctx.live_log is None and ctx.agent in SAME_FILE_PROJECTED_AGENTS
        )
        mid_move = active_a if active_a and active_a in disk.archived_verifier else None
        root_probe = probe_agent(None, active_a)
        root_pair = (root_probe[0], root_probe[1]) if root_probe else None
        last_arch = state.last_archived_source

        for idx in range(start_idx, len(declared_steps)):
            name = declared_steps[idx]
            if name == mid_move and root_probe is not None:
                kind, probe, pinned = root_probe
                prior = _match_cursor(state, probe)
                if prior is None or prior.offset < probe.size:
                    res = tail_agent(kind, None, prior, True, pinned=pinned)
                    if _source_busy(res, prior):
                        return done(
                            _StepTailOutcome(res, name, name, has_more_work=True)
                        )
            elif name in disk.archived_agent and (arch := probe_agent(name, name)):
                kind, ap, pinned = arch
                prior, partial = _resolve_archived_cursor(
                    ctx, active_idx, idx, name, ap, root_pair, last_arch, resume_traj
                )
                if partial:
                    return done(
                        _StepTailOutcome(_idle_result(ctx.agent, ctx.published))
                    )
                if ap.size > (prior.offset if prior else 0):
                    cum_raw = (
                        resume_traj
                        and kind == "agent"
                        and not structured_raw
                        and root_pair is not None
                        and root_pair[1].identity != ap.identity
                        and root_pair[1].size >= ap.size
                        and file_has_exact_prefix(
                            trial,
                            prefix_source=ap.source,
                            target_source=root_pair[1].source,
                        )
                        is not None
                    )
                    res = tail_agent(kind, name, prior, not cum_raw, pinned=pinned)
                    if _made_progress(res, prior) or not (
                        res.source_exhausted or (cum_raw and _read_all_held(res))
                    ):
                        return done(
                            _StepTailOutcome(res, name, name, has_more_work=True)
                        )
                last_arch = ap.source
            if name in disk.archived_verifier and (hit := try_verifier(name, name)):
                return done(hit)
            mark_completed(idx, last_arch)

        agent_result = _idle_result(ctx.agent, ctx.published)
        has_root_v = probe_source(trial, kind="verifier") is not None
        if root_probe is not None:
            kind, probe, pinned = root_probe
            prior = _resolve_active_root_cursor(
                ctx, probe, active_a, last_arch, resume_traj
            )
            agent_result = tail_agent(kind, None, prior, ctx.final, pinned=pinned)
            if _source_busy(agent_result, prior):
                more = (
                    agent_result.source_exhausted or _read_all_held(agent_result)
                ) and (has_root_v or (ctx.final and bool(state.held_verifiers)))
                return done(
                    _StepTailOutcome(
                        agent_result, active_a, active_a, has_more_work=more
                    )
                )

        if has_root_v:
            if agent_result.holds_pending and root_probe is not None:
                kind, probe, pinned = root_probe
                folded = tail_agent(
                    kind, None, _match_cursor(state, probe), True, pinned=pinned
                )
                if folded.projection.steps or folded.cursor != agent_result.cursor:
                    self._verifier_tailer.evict(trial)
                    return done(
                        _StepTailOutcome(folded, active_a, active_a, has_more_work=True)
                    )
            if hit := try_verifier(None, active_v):
                return done(hit)
        return done(flush_held() or _StepTailOutcome(agent_result))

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
        codex_pending = (
            agent_result.cursor is not None
            and agent_result.cursor.source.startswith("agent/sessions/")
            and not agent_result.source_exhausted
        )
        read_all = (
            agent_result.holds_pending or codex_pending
        ) and not agent_result.has_unread_input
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
        if read_all:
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
        its `agent/<name>.txt`; *final* folds what the agent tail still holds."""
        profile = None if live_log else live_profile_for(agent_name)
        if profile is not None and profile.source is LiveSource.SESSIONS_DIR:
            # The rollout tree is the structured source; `agent/<name>.txt` is
            # the declared fallback and, once chosen, stays chosen.
            if published is not None and published.cursor.source.startswith(
                "agent/sessions/"
            ):
                self._raw_tailer.evict(trial)
                return self._tailer.tail(trial, last_step_id=last_step_id, final=final)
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
            structured = self._tailer.tail(
                trial, last_step_id=last_step_id, final=final
            )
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


def _proven_active_prefix(steps: tuple[str, ...], disk: TrialStepsState) -> int | None:
    """Index of the latest contiguous started declared step, or None if unprovable."""
    if disk.has_undeclared or not disk.existing:
        return None
    last = -1
    for idx, name in enumerate(steps):
        if name in disk.existing:
            if idx != last + 1:
                return None
            last = idx
    return last if last >= 0 else None


def _inode_key(identity: tuple[int, int]) -> str:
    """Stable string key for a `(st_dev, st_ino)` file identity."""
    return f"{identity[0]}:{identity[1]}"


def _step_of(source: str) -> str | None:
    """Step name for an archived `steps/<name>/...` source path, else None."""
    return (
        p[1]
        if source.startswith("steps/") and len(p := source.split("/")) > 2
        else None
    )


def _evidence_prefix(label: str | None) -> str:
    """Judge evidence digest key prefix for one step or the trial root."""
    return (
        f"steps/{label}/verifier/reward-details.json#sha256:"
        if label
        else _VERIFIER_EVIDENCE_PREFIX
    )


def _v_outcome(
    res: NativeTailResult,
    label: str | None,
    step: str | None,
    more: bool = False,
    consumed: tuple[LiveTailCursor, ...] = (),
) -> _StepTailOutcome:
    """Build one verifier `_StepTailOutcome` with its step evidence prefix."""
    return _StepTailOutcome(
        res, label, None, step, _evidence_prefix(label), True, more, consumed
    )


def _cursor_at(
    trial: Path,
    probe: SourceProbe,
    offset: int,
    *,
    events: int = 0,
    expected_ckpt: str | None = None,
) -> LiveTailCursor | None:
    """Build a cursor for *probe* at *offset* if its checkpoint exists and matches."""
    ckpt = read_source_slice(trial, probe.source, offset, 0)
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
    state: LiveStepState, probe: SourceProbe, root_src: str | None = None
) -> LiveTailCursor | None:
    """Return durable cursor matching *probe*'s inode (and *root_src* if moved)."""
    for cand in (
        state.cursors_by_source.get(probe.source),
        state.cursors_by_inode.get(_inode_key(probe.identity)),
    ):
        if (
            cand
            and (cand.device, cand.inode) == probe.identity
            and (root_src is None or cand.source in (probe.source, root_src))
        ):
            return cand
    return None


def _resolve_archived_cursor(
    ctx: _StepCtx,
    active_idx: int | None,
    idx: int,
    step_name: str,
    ap: SourceProbe,
    root_p: tuple[str, SourceProbe] | None,
    last_arch: str | None,
    resume_traj: bool,
) -> tuple[LiveTailCursor | None, bool]:
    """Resolve cursor for an archived agent file; second value flags partial copy."""
    trial, state = ctx.trial, ctx.state
    root_rel = ap.source.removeprefix(f"steps/{step_name}/")
    if (prior := _match_cursor(state, ap, root_rel)) is not None or not resume_traj:
        return prior, False
    cur_root = None
    if root_p and root_p[1].identity != ap.identity:
        cur_root = state.cursors_by_inode.get(_inode_key(root_p[1].identity))
        if active_idx == idx and (
            (cur_root and ap.size < cur_root.offset) or ap.size < root_p[1].size
        ):
            return None, True
    seen: list[LiveTailCursor] = []
    for c in (
        cur_root,
        state.cursors_by_source.get(root_rel),
        *(x for x in state.cursors_by_inode.values() if x.source == root_rel),
    ):
        if c and c not in seen:
            seen.append(c)
    for prev in seen:
        done = bool(
            root_p
            and (prev.device, prev.inode) == root_p[1].identity
            and active_idx is not None
            and active_idx > idx
            and prev.offset >= ap.size
        )
        if not (done or ap.size >= prev.offset):
            continue
        off = ap.size if done else prev.offset
        if matched := _cursor_at(
            trial,
            ap,
            off,
            events=prev.event_count,
            expected_ckpt=None if done else prev.checkpoint_sha256,
        ):
            if off == ap.size:
                state.cursors_by_source[ap.source] = state.cursors_by_inode[
                    _inode_key(ap.identity)
                ] = matched
                write_step_state(trial, state)
            return matched, False
    if last_arch and (
        pfx := file_has_exact_prefix(
            trial, prefix_source=last_arch, target_source=ap.source
        )
    ):
        return _cursor_at(trial, ap, pfx[0], expected_ckpt=pfx[1]), False
    return None, False


def _resolve_active_root_cursor(
    ctx: _StepCtx,
    probe: SourceProbe,
    active_step: str | None,
    last_arch: str | None,
    resume_traj: bool,
) -> LiveTailCursor | None:
    """Resolve active root cursor; check prefix once per step transition only."""
    prior = _match_cursor(ctx.state, probe)
    arch = ctx.state.cursors_by_source.get(last_arch) if last_arch else None
    p_off = prior.offset if prior else 0
    if not (
        resume_traj
        and arch
        and arch.offset > p_off
        and (active_step is None or active_step not in ctx.state.step_has_output)
    ):
        return prior
    assert last_arch is not None
    pfx = file_has_exact_prefix(
        ctx.trial, prefix_source=last_arch, target_source=probe.source
    )
    if pfx is None or (off := min(pfx[0], arch.offset)) <= p_off:
        return prior
    return (
        _cursor_at(ctx.trial, probe, off, events=prior.event_count if prior else 0)
        or prior
    )


def _apply_step_metadata(
    task_dir: Path | None,
    outcome: _StepTailOutcome,
    state: LiveStepState,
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
        or step in state.step_has_output
        or _inode_key((cursor.device, cursor.inode)) in state.inodes_with_output
    ):
        return projected
    for item in projected:
        if item.get("source") == "user":
            return projected
        if item.get("source") == "agent":
            break
    sdir = task_dir / "steps" / step
    if not is_step_name(step) or sdir.parent.is_symlink() or sdir.is_symlink():
        return projected
    raw = _read_unfollowed(sdir / "instruction.md")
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


def _read_all_held(result: NativeTailResult) -> bool:
    """True when all current bytes were read and only a safety suffix is held."""
    return result.holds_pending and not result.has_unread_input


def _source_busy(result: NativeTailResult, prior: LiveTailCursor | None) -> bool:
    """True when *result* made progress or still has unread bytes to consume."""
    return _made_progress(result, prior) or not (
        result.source_exhausted or _read_all_held(result)
    )


def _made_progress(result: NativeTailResult, prior: LiveTailCursor | None) -> bool:
    """True when *result* emitted steps or advanced its durable cursor past *prior*."""
    c = result.cursor
    return bool(result.projection.steps) or (
        c is not None and (c.offset > 0 or c.event_count > 0) and c != prior
    )


def _carry_verifier(
    ctx: _StepCtx,
    held: list[str],
    *,
    probe: SourceProbe | None = None,
    prior: LiveTailCursor | None = None,
    step: str | None = None,
    label: str | None = None,
    announced: bool = True,
) -> _StepTailOutcome:
    """Scrub held verifier prefixes with *probe*, or flush all when *probe* is None."""
    trial, state, scrub = ctx.trial, ctx.state, ctx.scrub
    parts: list[tuple[str, SourceProbe, str]] = []
    for src in held:
        off = c.offset if (c := state.cursors_by_source.get(src)) else 0
        if got := read_source_slice(trial, src, off):
            parts.append((src, got[1], decode_to_boundary(got[0])[0]))
    carry = "".join(t for _, _, t in parts)
    agent: dict[str, Any] = {
        "name": ctx.agent,
        "version": None,
        "model_name": None,
        "extra": {},
    }
    if probe is None:
        state.held_verifiers.clear()
        if not parts:
            return _StepTailOutcome(_idle_result(ctx.agent, None))
        lsrc, lp, _ = parts[-1]
        fl = _step_of(lsrc)
        steps: list[dict[str, Any]] = []
        if scrub(carry) == "".join(scrub(t) for _, _, t in parts):
            for src, _, t in parts:
                if s := scrub(t):
                    steps.append(
                        _vstep(ctx.step_id + len(steps) + 1, s, step=_step_of(src))
                    )
        elif s := scrub(carry):
            steps.append(_vstep(ctx.step_id + 1, s))
        cur = _cursor_at(trial, lp, lp.size, events=len(steps))
        done = tuple(
            c for _, hp, _ in parts[:-1] if (c := _cursor_at(trial, hp, hp.size))
        )
        return _v_outcome(
            NativeTailResult(
                Projection(ProjectionState.SUPPORTED, agent, steps), cur, True
            ),
            fl,
            fl,
            False,
            done,
        )
    p_off = prior.offset if prior else 0
    got_own = read_source_slice(trial, probe.source, p_off)
    own_raw = got_own[0] if got_own else b""
    unread = p_off + len(own_raw) < probe.size
    own_text, _ = decode_to_boundary(own_raw)
    combined = carry + own_text
    cut = before_registered_secret(combined, len(combined), scrub) or 0
    if cut < len(carry):
        if not unread:
            state.held_verifiers[probe.source] = probe.size
        steps = (
            [] if announced else [_vstep(ctx.step_id + 1, "Verifier started.", True)]
        )
        cur = _cursor_at(trial, probe, p_off, events=prior.event_count if prior else 0)
        return _v_outcome(
            NativeTailResult(
                Projection(ProjectionState.SUPPORTED, agent, steps),
                cur,
                False,
                unread,
                True,
            ),
            label,
            step,
            True,
        )
    for src in held:
        state.held_verifiers.pop(src, None)
    own_emit = combined[len(carry) : cut]
    new_off = p_off + len(own_emit.encode("utf-8"))
    steps = []
    scrub_both = scrub(combined[:cut])
    if scrub_both == "".join(scrub(t) for _, _, t in parts) + scrub(own_emit):
        for src, _, t in parts:
            if s := scrub(t):
                steps.append(
                    _vstep(ctx.step_id + len(steps) + 1, s, step=_step_of(src))
                )
        if not announced:
            steps.append(
                _vstep(ctx.step_id + len(steps) + 1, "Verifier started.", True)
            )
        if s := scrub(own_emit):
            steps.append(_vstep(ctx.step_id + len(steps) + 1, s))
    else:
        if not announced:
            steps.append(
                _vstep(ctx.step_id + len(steps) + 1, "Verifier started.", True)
            )
        if scrub_both:
            steps.append(_vstep(ctx.step_id + len(steps) + 1, scrub_both))
    held_now = not unread and new_off < probe.size
    if held_now:
        state.held_verifiers[probe.source] = probe.size
    else:
        state.held_verifiers.pop(probe.source, None)
    cur = _cursor_at(
        trial,
        probe,
        new_off,
        events=(prior.event_count if prior else 0) + (1 if scrub_both else 0),
    )
    done = tuple(c for _, hp, _ in parts if (c := _cursor_at(trial, hp, hp.size)))
    return _v_outcome(
        NativeTailResult(
            Projection(ProjectionState.SUPPORTED, agent, steps),
            cur,
            new_off == probe.size,
            unread,
            held_now,
        ),
        label,
        step,
        True,
        done,
    )


def _vstep(
    step_id: int, message: str, announce: bool = False, *, step: str | None = None
) -> dict[str, Any]:
    """One verifier phase-announcement or stdout live step record."""
    extra = {
        "phase": "verifier",
        "status": "running",
        **({"kind": "phase"} if announce else {"channel": "stdout"}),
        **({"trajectory_name": f"steps/{step}"} if step else {}),
    }
    return {
        "step_id": step_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "source": "system",
        "message": message,
        "extra": extra,
    }


def _idle_result(agent_name: str, published: LiveStepBatch | None) -> NativeTailResult:
    """Zero-step result keeping the last durable cursor when caught up."""
    agent: dict[str, Any] = {
        "name": agent_name,
        "version": None,
        "model_name": None,
        "extra": {},
    }
    return NativeTailResult(
        Projection(ProjectionState.SUPPORTED, agent, []),
        published.cursor if published else None,
        True,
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
    names = [s] if (s := _step_of(c.source)) else []
    labeled = False
    for step in batch.steps:
        traj = (
            step["extra"].get("trajectory_name")
            if isinstance(step.get("extra"), dict)
            else None
        )
        if isinstance(traj, str) and traj.startswith("steps/"):
            labeled = True
            name = traj.removeprefix("steps/")
            if name not in state.step_has_output:
                state.step_has_output.append(name)
            if name not in names:
                names.append(name)
    kind = (
        "sessions"
        if "/agent/sessions/" in f"/{c.source}"
        else (
            "agent"
            if "/agent/" in f"/{c.source}"
            and (batch.steps or c.offset > 0 or c.event_count > 0)
            else None
        )
    )
    if kind:
        for name in names:
            state.step_agent_kind.setdefault(name, kind)
    if batch.steps and not labeled and ino_key not in state.inodes_with_output:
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
    if (
        ckpt := read_steps_checkpoint(
            trial, offset=cached.steps_offset if cached else 0
        )
    ) is None:
        return LiveStepState(stream_ref=stream_ref)
    dev, ino, size, sha = ckpt
    valid = (
        cached is not None
        and (cached.steps_device, cached.steps_inode) == (dev, ino)
        and cached.steps_offset <= size
        and cached.steps_checkpoint_sha256 == sha
    )
    if valid and cached and cached.steps_offset == size:
        return cached
    state = cached if valid and cached else LiveStepState(stream_ref=stream_ref)
    records, new_off = read_step_records(
        trial, after_offset=state.steps_offset if valid else 0
    )
    for raw in records:
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict) and "cursor" in rec:
                _fold_batch_into_state(state, LiveStepBatch.model_validate(rec))
        except (ValueError, RecursionError):
            continue
    _save_step_state(trial, state, new_off)
    return state


def _label_steps(steps: list[dict[str, Any]], step_name: str) -> list[dict[str, Any]]:
    """Attach `extra.trajectory_name` without overwriting an existing step label."""
    label = f"steps/{step_name}"
    return [
        {
            **s,
            "extra": {
                "trajectory_name": label,
                **(s["extra"] if isinstance(s.get("extra"), dict) else {}),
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
