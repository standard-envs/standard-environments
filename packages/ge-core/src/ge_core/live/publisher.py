"""Publish one bounded native tail as recoverable live-stream records."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_cli_core.codex_projection import LIVE_PAUSED
from ge_cli_core.harbor.reward_errors import JUDGE_KINDS
from ge_cli_core.harbor.task_instruction import resolve_instruction_path
from ge_cli_core.native_projection_registry import (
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
    TailLimitError,
    validate_live_file,
    verifier_stdout_matches_cursor,
)
from ge_core.live.task_log import read_task_live_log
from ge_core.live_trajectory import (
    MAX_LIVE_STREAM_BYTES,
    MAX_SAVED_SESSIONS,
    LiveStepBatch,
    LiveStreamFull,
    LiveStreamMeta,
    LiveStreamState,
    LiveTier,
    append_step_batch,
    live_publication_lock,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_latest_step_batch,
    read_meta,
    remove_tail_cursor,
    remove_usage_state,
    write_authoritative,
    write_meta,
    write_usage_state,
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
        for _ in range(_MAX_FINAL_DRAIN_POLLS):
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
        live_tier = LiveTier.RAW if live_log else _live_tier(agent_name)
        self._retry_trials.discard(trial)

        try:
            result = self._tail(
                trial,
                agent_name=agent_name,
                last_step_id=last_step_id,
                model_name=safe_configured_model,
                scrub=scrub,
                final=final,
                live_log=live_log,
            )
            if result.has_unread_input:
                # Consume known bytes; a fully read unfinished turn needs another event.
                self._retry_trials.add(trial)
            if (
                result.source_exhausted
                and result.cursor is not None
                and result.cursor.source.startswith("agent/")
                and (published is None or published.cursor != result.cursor)
            ):
                # An exhausted new agent cursor still needs its verifier handoff.
                self._retry_trials.add(trial)
            projected = result.projection.steps
            if task_dir is not None and last_step_id == 0 and result.cursor is not None:
                projected = _open_on_the_request(task_dir, projected)
            evidence_digests = (
                dict(published.evidence_digests) if published is not None else {}
            )
            evidence_steps: list[dict[str, Any]] = []
            if (
                result.cursor is not None
                and result.cursor.source == "verifier/test-stdout.txt"
                and result.source_exhausted
            ):
                candidate_steps, candidate_evidence = _read_verifier_judge_steps(
                    trial,
                    after_step_id=last_step_id + len(projected),
                    published_digests=evidence_digests,
                )
                if verifier_stdout_matches_cursor(trial, result.cursor):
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
                if result.usage_state is not None
                or result.projection.estimated_cost_usd is not None
                else published.estimated_cost_usd
                if published is not None
                else previous.estimated_cost_usd
                if previous is not None
                else None
            )
            total_tokens = (
                result.projection.total_tokens
                if result.usage_state is not None
                or result.projection.total_tokens is not None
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
                try:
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
                    if result.usage_state is not None:
                        write_usage_state(
                            trial,
                            published,
                            batch,
                            _safe_usage_state(result.usage_state, scrub),
                        )
                    append_step_batch(trial, batch)
                except LiveStreamFull as exc:
                    self._full_trials[trial] = stream_ref
                    raise TailLimitError(LIVE_PAUSED) from exc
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
        codex_pos = getattr(self._tailer, "read_position", lambda _: None)(trial)
        codex_pending = (
            codex_pos is not None
            and agent_result.cursor is not None
            and codex_pos[1] == (agent_result.cursor.device, agent_result.cursor.inode)
            and codex_pos[2] > agent_result.cursor.offset
        )
        pending = agent_result.holds_pending or codex_pending
        read_all = pending and not agent_result.has_unread_input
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
        if pending:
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
                return (
                    self._tailer.tail(trial, last_step_id=last_step_id, final=True)
                    if final
                    else self._tailer.tail(trial, last_step_id=last_step_id)
                )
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
            structured = (
                self._tailer.tail(trial, last_step_id=last_step_id, final=True)
                if final
                else self._tailer.tail(trial, last_step_id=last_step_id)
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
            remove_usage_state(trial)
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
            remove_usage_state(trial)
            return durable
        finally:
            self.release(trial)
            remove_tail_cursor(trial)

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
        or cursor.generation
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
        cursor.generation,
        batch.last_step_id,
        tuple(sorted(batch.evidence_digests.items())),
    )


def _safe_label(value: Any, scrub: Scrub) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = scrub(value)
    try:
        size = len(candidate.encode())
    except UnicodeEncodeError:  # a lone surrogate, which no record can hold
        return None
    return candidate if size <= _MAX_LABEL_BYTES else None


def _safe_usage_state(state: dict[str, Any], scrub: Scrub) -> dict[str, Any]:
    """Mask each model name a checkpoint saves; session IDs are already hashed."""
    safe = {
        k: _safe_label(v, scrub) if k.endswith("model_name") else v
        for k, v in state.items()
    }
    if "session_models" in state:
        newest = islice(reversed(state["session_models"].items()), MAX_SAVED_SESSIONS)
        # An unusable name stays as "", so no other model prices its session.
        safe["session_models"] = {
            session: _safe_label(model, scrub) or ""
            for session, model in reversed(list(newest))
        }
    return safe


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
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    payload = _read_verifier_details(trial)
    if payload is None:
        return [], dict(published_digests)
    _raw, value = payload
    steps: list[dict[str, Any]] = []
    evidence = {
        key: digest
        for key, digest in published_digests.items()
        if not key.startswith(_VERIFIER_EVIDENCE_PREFIX)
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
        identity = f"{_VERIFIER_EVIDENCE_PREFIX}{identity_digest}"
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


def _read_verifier_details(trial: Path) -> tuple[bytes, Any] | None:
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
        verifier_fd = os.open("verifier", directory_flags, dir_fd=trial_fd)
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
            text = scrub(json.dumps(step, ensure_ascii=False, separators=(",", ":")))
            # A lone surrogate, which no record can hold, becomes "?".
            candidate = json.loads(text.encode("utf-8", "replace"))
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
