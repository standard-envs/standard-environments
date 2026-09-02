"""Resilient dimension-level execution for the platform verifier.

Rewardkit 0.1.7 runs every reward in one task group.  A judge exception therefore
cancels programmatic dimensions, while its timeout path returns an errored 0.0
that is indistinguishable from a real grade.  This module keeps Rewardkit's
discovery and scoring contracts, but makes the failure boundary one dimension:

* an empty declared evidence set is a deterministic real zero (no judge call),
* a judge or criterion error is recorded and omitted from numeric rewards, and
* successful programmatic dimensions are still written.

The companion ``reward-errors.json`` is deliberately separate from
``reward.json``: Harbor requires every value in the latter to be numeric.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import stat
import tempfile
import time
import tomllib
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from rewardkit.models import AgentJudge, Criterion, LLMJudge, Score
from rewardkit.reward import Reward, aggregate_scores
from rewardkit.runner import discover

from ge_criteria._scrub import load_redaction_values, scrub_value

MAX_JUDGE_ATTEMPTS = 3
OVERALL_JUDGE_DEADLINE_SECONDS = 570.0
PER_ATTEMPT_TIMEOUT_SECONDS = 180.0
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 8.0
BACKOFF_JITTER_FRACTION = 0.25


def _load_reward_specs(tests_dir: str | Path) -> list[dict[str, Any]] | None:
    """Load GE's flat aggregate declarations without RewardKit internals."""
    path = Path(tests_dir) / "reward.toml"
    if not path.is_file():
        return None
    return tomllib.loads(path.read_text()).get("reward", [])


def _validate_reward_specs(
    specs: list[dict[str, Any]], dimension_names: set[str]
) -> None:
    """Reject aggregate names that would make ``reward.json`` ambiguous."""
    seen: set[str] = set()
    for spec in specs:
        name = spec.get("name")
        if not name:
            raise ValueError("Each [[reward]] table in reward.toml requires a 'name'.")
        if name in dimension_names:
            raise ValueError(
                f"[[reward]] name {name!r} collides with a dimension of the same "
                "name; pick a distinct name."
            )
        if name in seen:
            raise ValueError(f"Duplicate [[reward]] name in reward.toml: {name!r}.")
        seen.add(name)


def _group_scores(
    rewards: list[Reward],
) -> tuple[dict[str, list[Reward]], dict[str, float]]:
    """Collapse duplicate dimension inputs using their declared weights."""
    by_name: dict[str, list[Reward]] = {}
    for reward in rewards:
        by_name.setdefault(reward.name, []).append(reward)
    flat: dict[str, float] = {}
    for name, grouped in by_name.items():
        total_weight = sum(reward.reward_weight for reward in grouped)
        flat[name] = (
            0.0
            if total_weight == 0
            else round(
                sum(reward.score * reward.reward_weight for reward in grouped)
                / total_weight,
                4,
            )
        )
    return by_name, flat


def _apply_specs(
    flat: dict[str, float],
    by_name: dict[str, list[Reward]],
    specs: list[dict[str, Any]] | None,
) -> dict[str, float]:
    """Add root aggregate scores while retaining each dimension score."""
    if not specs:
        return dict(flat)
    dimension_scores = [
        Score(
            name=name,
            value=value,
            raw=value,
            weight=sum(reward.reward_weight for reward in by_name[name]),
        )
        for name, value in flat.items()
    ]
    aggregates = {
        spec["name"]: round(
            aggregate_scores(
                dimension_scores,
                spec.get("aggregation", "weighted_mean"),
                spec.get("threshold", 0.5),
            ),
            4,
        )
        for spec in specs
    }
    return {**flat, **aggregates}


_TRANSIENT_EXCEPTION_NAMES = frozenset(
    {
        "APIConnectionError",
        "APIError",
        "InternalServerError",
        "RateLimitError",
        "ServiceUnavailableError",
        "Timeout",
        "TimeoutError",
    }
)
_PERMANENT_EXCEPTION_NAMES = frozenset({"AuthenticationError"})
_TRANSIENT_MESSAGE_PARTS = (
    "429",
    "connection reset",
    "connection refused",
    "connection error",
    "overload",
    "rate limit",
    "temporarily unavailable",
    "timed out",
    "timeout",
)
_PERMANENT_MESSAGE_PARTS = (
    "missing credential",
    "no api key",
)
_BLIND_INFRA_PARTS = (
    "sandbox failed",
    "workspace filesystem",
    "filesystem unavailable",
    "sandbox could not initialize",
    "sandbox could not initialise",
)
_BLIND_ACCESS_PARTS = (
    "could not be read",
    "could not read",
    "unable to read",
    "no such file",
    "permission denied",
)


@dataclass(slots=True)
class RewardExecution:
    """The trustworthy outcome of one Rewardkit reward invocation."""

    reward: Reward
    attempts: int
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.error is None


class EvidenceState(StrEnum):
    """Pre-judge state of the files that are supposed to be agent evidence."""

    UNDECLARED = "undeclared"
    EMPTY = "empty"
    PRESENT = "present"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class EvidenceProbe:
    state: EvidenceState
    error: str | None = None


def _exception_chain(exc: BaseException) -> Iterable[BaseException]:
    yield exc
    if isinstance(exc, BaseExceptionGroup):
        for child in exc.exceptions:
            yield from _exception_chain(child)
    if exc.__cause__ is not None:
        yield from _exception_chain(exc.__cause__)
    elif exc.__context__ is not None:
        yield from _exception_chain(exc.__context__)


def _is_transient(exc: BaseException) -> bool:
    chain = tuple(_exception_chain(exc))
    if any(
        type(item).__name__ in _PERMANENT_EXCEPTION_NAMES
        or any(part in str(item).lower() for part in _PERMANENT_MESSAGE_PARTS)
        for item in chain
    ):
        return False
    for item in chain:
        message = str(item).lower()
        if type(item).__name__ in _TRANSIENT_EXCEPTION_NAMES:
            return True
        if any(part in message for part in _TRANSIENT_MESSAGE_PARTS):
            return True
    return False


def _error_text(exc: BaseException) -> str:
    """Keep the useful leaf error without serialising a traceback."""
    chain = list(_exception_chain(exc))
    leaf = chain[-1] if chain else exc
    message = str(leaf).strip() or str(exc).strip()
    return f"{type(leaf).__name__}: {message}"[:2000]


def _judge_kind(reward: Reward) -> str:
    if reward.judge is None:
        return "programmatic"
    return "agent" if isinstance(reward.judge, AgentJudge) else "llm"


def _attempt_timeout(
    reward: Reward, remaining: float, configured: float | None
) -> float:
    """Respect a rubric's timeout while staying inside Harbor's deadline."""
    declared = getattr(reward.judge, "timeout", None)
    requested = configured if configured is not None else declared
    if not isinstance(requested, (int, float)) or isinstance(requested, bool):
        requested = PER_ATTEMPT_TIMEOUT_SECONDS
    if requested <= 0:
        requested = PER_ATTEMPT_TIMEOUT_SECONDS
    return min(float(requested), remaining)


def _declared_evidence_paths(reward: Reward) -> tuple[Path, ...]:
    judge = reward.judge
    if judge is None:
        return ()
    paths: list[str] = []
    files = getattr(judge, "files", ())
    paths.extend(files)
    for criterion in reward.criteria:
        if isinstance(criterion, Criterion):
            paths.extend(criterion.files)
    # Preserve order while removing duplicates.  The reference is intentionally
    # absent: it is grading context, never evidence that the agent worked.
    workspace = Path(reward.workspace) if reward.workspace is not None else Path.cwd()
    return tuple(
        path if path.is_absolute() else workspace / path
        for path in (Path(item) for item in dict.fromkeys(paths))
    )


def _resolve_llm_evidence_paths(reward: Reward) -> None:
    """Make Rewardkit's CWD-relative LLM files match our workspace preflight."""
    if not isinstance(reward.judge, LLMJudge):
        return
    workspace = (
        Path(reward.workspace).resolve() if reward.workspace is not None else Path.cwd()
    )

    def resolved(files: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            str(path if path.is_absolute() else workspace / path)
            for path in map(Path, files)
        )

    reward.judge = reward.judge.model_copy(
        update={"files": resolved(reward.judge.files)}
    )
    reward.criteria = [
        criterion.model_copy(update={"files": resolved(criterion.files)})
        if isinstance(criterion, Criterion)
        else criterion
        for criterion in reward.criteria
    ]


def _unreadable_evidence(path: Path, reason: str) -> EvidenceProbe:
    return EvidenceProbe(
        EvidenceState.UNREADABLE,
        f"cannot read declared evidence {path}: {reason}",
    )


def _is_reference_path(path: Path) -> bool:
    """Whether a resolved path is inside the verifier's benchmark reference."""
    parts = path.parts
    return any(
        parts[index : index + 2] == ("tests", "reference")
        for index in range(len(parts) - 1)
    )


def _validate_evidence_path(path: Path, allowed_root: Path) -> EvidenceProbe | None:
    """Refuse links, root escapes, and verifier-owned benchmark context."""
    try:
        if path.is_symlink():
            return _unreadable_evidence(path, "symbolic links are not allowed")
        resolved = path.resolve(strict=False)
    except OSError as exc:
        return _unreadable_evidence(path, type(exc).__name__)
    if not resolved.is_relative_to(allowed_root):
        return _unreadable_evidence(path, "path escapes its allowed artifact root")
    if _is_reference_path(resolved):
        return _unreadable_evidence(path, "benchmark reference paths are not evidence")
    return None


def _probe_file(path: Path, allowed_root: Path) -> EvidenceProbe:
    invalid = _validate_evidence_path(path, allowed_root)
    if invalid is not None:
        return invalid
    try:
        # A FIFO opened read-only blocks until an attacker supplies a writer;
        # devices and sockets likewise are not inert evidence bytes.  Reject
        # every non-regular inode before open, then repeat the check on the
        # descriptor so a path swap cannot turn a reviewed file into a special
        # file unnoticed. O_NONBLOCK closes the remaining FIFO race window.
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            return _unreadable_evidence(path, "path is not a regular file")
        flags = (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return _unreadable_evidence(path, "path is not a regular file")
            return EvidenceProbe(
                EvidenceState.PRESENT if handle.read(1) else EvidenceState.EMPTY
            )
    except OSError as exc:
        return EvidenceProbe(
            EvidenceState.UNREADABLE,
            f"cannot read declared evidence {path}: {type(exc).__name__}",
        )


def _probe_path(path: Path, allowed_root: Path) -> EvidenceProbe:
    invalid = _validate_evidence_path(path, allowed_root)
    if invalid is not None:
        return invalid
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return EvidenceProbe(EvidenceState.EMPTY)
    except OSError as exc:
        return EvidenceProbe(
            EvidenceState.UNREADABLE,
            f"cannot inspect declared evidence {path}: {type(exc).__name__}",
        )
    if stat.S_ISREG(metadata.st_mode):
        return _probe_file(path, allowed_root)
    if not stat.S_ISDIR(metadata.st_mode):
        return EvidenceProbe(
            EvidenceState.UNREADABLE,
            f"declared evidence {path} is not a regular file or directory",
        )

    present = False
    walk_errors: list[OSError] = []
    for root, dirs, files in os.walk(path, onerror=walk_errors.append):
        for name in [*dirs, *files]:
            entry = Path(root) / name
            invalid = _validate_evidence_path(entry, allowed_root)
            if invalid is not None:
                return invalid
        for name in files:
            probe = _probe_file(Path(root) / name, allowed_root)
            if probe.state is EvidenceState.UNREADABLE:
                return probe
            present = present or probe.state is EvidenceState.PRESENT
    if walk_errors:
        walk_error = walk_errors[0]
        return EvidenceProbe(
            EvidenceState.UNREADABLE,
            f"cannot traverse declared evidence {path}: {type(walk_error).__name__}",
        )
    return EvidenceProbe(EvidenceState.PRESENT if present else EvidenceState.EMPTY)


def _probe_evidence(reward: Reward) -> EvidenceProbe:
    paths = _declared_evidence_paths(reward)
    if not paths:
        return EvidenceProbe(EvidenceState.UNDECLARED)
    present = False
    workspace = (
        Path(reward.workspace).absolute()
        if reward.workspace is not None
        else Path.cwd().absolute()
    )
    resolved_workspace = workspace.resolve(strict=False)
    for path in paths:
        lexical = path.absolute()
        allowed_root = (
            resolved_workspace
            if lexical.is_relative_to(workspace)
            else lexical.parent.resolve(strict=False)
        )
        probe = _probe_path(path, allowed_root)
        if probe.state is EvidenceState.UNREADABLE:
            return probe
        present = present or probe.state is EvidenceState.PRESENT
    return EvidenceProbe(EvidenceState.PRESENT if present else EvidenceState.EMPTY)


def _zero_without_judge(reward: Reward) -> None:
    scores: list[Score] = []
    for index, criterion in enumerate(reward.criteria):
        if not isinstance(criterion, Criterion):
            continue
        scores.append(
            Score(
                name=criterion.name or f"criterion_{index}",
                value=0.0,
                raw=False,
                weight=reward.weights[index] if reward.weights else 1.0,
                reasoning="No agent evidence was produced; judge was not called.",
                description=criterion.description,
                id=criterion.id,
                negate=criterion.negate,
                optional=criterion.optional,
            )
        )
    reward.scores = scores
    reward.judge_output = ""
    reward.warnings = ["empty declared evidence; deterministic 0.0 without judge"]


def _score_error(reward: Reward) -> str | None:
    errors = [score.error for score in reward.scores if score.error]
    if errors:
        return f"{len(errors)} criterion error(s); first: {errors[0]}"
    if reward.scores and all(score.value == 0.0 for score in reward.scores):
        reasoning = " ".join(score.reasoning.lower() for score in reward.scores)
        infrastructure = next(
            (part for part in _BLIND_INFRA_PARTS if part in reasoning), None
        )
        access = next((part for part in _BLIND_ACCESS_PARTS if part in reasoning), None)
        if infrastructure and access:
            return (
                "all criteria scored 0.0 but the judge could not read the evidence "
                f"({infrastructure!r}; {access!r})"
            )
    return None


async def run_reward_resilient(
    reward: Reward,
    sem: asyncio.Semaphore | None = None,
    *,
    max_attempts: int = MAX_JUDGE_ATTEMPTS,
    overall_timeout: float = OVERALL_JUDGE_DEADLINE_SECONDS,
    per_attempt_timeout: float | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
    clock: Callable[[], float] = time.monotonic,
    on_retry: Callable[[RewardExecution], None] | None = None,
) -> RewardExecution:
    """Run one reward without letting its failure cancel sibling dimensions."""
    if reward.judge is None:
        try:
            await asyncio.wait_for(reward.arun(sem=sem), timeout=overall_timeout)
        except TimeoutError:
            return RewardExecution(
                reward=reward,
                attempts=1,
                error=(
                    "programmatic dimension exceeded overall "
                    f"{overall_timeout:g}s deadline"
                ),
            )
        except Exception as exc:
            return RewardExecution(
                reward=reward,
                attempts=1,
                error=_error_text(exc),
            )
        return RewardExecution(reward=reward, attempts=1)

    _resolve_llm_evidence_paths(reward)
    evidence = _probe_evidence(reward)
    if evidence.state is EvidenceState.UNREADABLE:
        return RewardExecution(reward=reward, attempts=0, error=evidence.error)
    if evidence.state is EvidenceState.EMPTY:
        _zero_without_judge(reward)
        return RewardExecution(reward=reward, attempts=0)

    deadline = clock() + overall_timeout
    attempts = 0
    while attempts < max_attempts:
        remaining = deadline - clock()
        if remaining <= 0:
            return RewardExecution(
                reward=reward,
                attempts=attempts,
                error=f"judge exceeded overall {overall_timeout:g}s deadline",
            )
        acquired = False
        if sem is not None:
            try:
                await asyncio.wait_for(sem.acquire(), timeout=remaining)
                acquired = True
            except TimeoutError:
                return RewardExecution(
                    reward=reward,
                    attempts=attempts,
                    error=f"judge exceeded overall {overall_timeout:g}s deadline",
                )

        remaining = deadline - clock()
        if remaining <= 0:
            if acquired and sem is not None:
                sem.release()
            return RewardExecution(
                reward=reward,
                attempts=attempts,
                error=f"judge exceeded overall {overall_timeout:g}s deadline",
            )
        attempts += 1
        attempt_timeout = _attempt_timeout(reward, remaining, per_attempt_timeout)
        try:
            await asyncio.wait_for(reward.arun(sem=None), timeout=attempt_timeout)
        except Exception as exc:
            # Backoff must not occupy scarce provider capacity. Release before
            # publishing/sleeping; the finally block covers success/cancel.
            if acquired and sem is not None:
                sem.release()
                acquired = False
            error = (
                f"judge attempt exceeded {attempt_timeout:g}s cap"
                if isinstance(exc, TimeoutError)
                else _error_text(exc)
            )
            failed = RewardExecution(reward=reward, attempts=attempts, error=error)
            if attempts < max_attempts and (
                isinstance(exc, TimeoutError) or _is_transient(exc)
            ):
                delay = min(
                    BACKOFF_MAX_SECONDS,
                    BACKOFF_BASE_SECONDS * 2 ** (attempts - 1),
                )
                delay += jitter(0.0, delay * BACKOFF_JITTER_FRACTION)
                if delay >= deadline - clock():
                    return RewardExecution(
                        reward=reward,
                        attempts=attempts,
                        error=f"judge exceeded overall {overall_timeout:g}s deadline",
                    )
                if on_retry is not None:
                    on_retry(failed)
                await sleep(delay)
                continue
            return failed
        finally:
            if acquired and sem is not None:
                sem.release()

        score_error = _score_error(reward)
        if score_error is None:
            return RewardExecution(reward=reward, attempts=attempts)
        failed = RewardExecution(reward=reward, attempts=attempts, error=score_error)
        if attempts < max_attempts and any(score.error for score in reward.scores):
            delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempts - 1))
            delay += jitter(0.0, delay * BACKOFF_JITTER_FRACTION)
            if delay >= deadline - clock():
                return RewardExecution(
                    reward=reward,
                    attempts=attempts,
                    error=f"judge exceeded overall {overall_timeout:g}s deadline",
                )
            if on_retry is not None:
                on_retry(failed)
            await sleep(delay)
            continue
        return failed

    raise RuntimeError("unreachable")


async def _run_all_resilient(
    rewards: list[Reward],
    *,
    max_concurrent_programmatic: int,
    max_concurrent_llm: int,
    max_concurrent_agent: int,
    judge_attempt_timeout: float | None,
    on_progress: Callable[[list[RewardExecution], set[str]], None],
    programmatic_timeout: float = OVERALL_JUDGE_DEADLINE_SECONDS,
) -> list[RewardExecution]:
    # Harbor gives the complete verifier 600 seconds.  Judge retries share one
    # 570-second budget beginning here, so discovery/programmatic work cannot
    # accidentally be followed by another full 570 seconds per dimension.
    judge_deadline = time.monotonic() + OVERALL_JUDGE_DEADLINE_SECONDS
    sem_prog = (
        asyncio.Semaphore(max_concurrent_programmatic)
        if max_concurrent_programmatic > 0
        else None
    )
    sem_llm = asyncio.Semaphore(max_concurrent_llm) if max_concurrent_llm > 0 else None
    sem_agent = (
        asyncio.Semaphore(max_concurrent_agent) if max_concurrent_agent > 0 else None
    )

    programmatic = [reward for reward in rewards if reward.judge is None]
    judged = [reward for reward in rewards if reward.judge is not None]
    completed_programmatic: dict[int, RewardExecution] = {}

    async def execute_programmatic(index: int, reward: Reward) -> RewardExecution:
        result = await run_reward_resilient(
            reward,
            sem_prog,
            overall_timeout=programmatic_timeout,
        )
        completed_programmatic[index] = result
        pending = {
            item.name
            for other_index, item in enumerate(programmatic)
            if other_index not in completed_programmatic
        } | {item.name for item in judged}
        on_progress(list(completed_programmatic.values()), pending)
        return result

    executions = list(
        await asyncio.gather(
            *(
                execute_programmatic(index, reward)
                for index, reward in enumerate(programmatic)
            )
        )
    )
    completed: dict[int, RewardExecution] = {}
    if not programmatic:
        on_progress([], {reward.name for reward in judged})

    async def execute_judge(index: int, reward: Reward) -> RewardExecution:
        sem = sem_agent if isinstance(reward.judge, AgentJudge) else sem_llm

        def publish_retry(failed: RewardExecution) -> None:
            snapshot = [*executions, *completed.values(), failed]
            pending = {
                item.name
                for other_index, item in enumerate(judged)
                if other_index not in completed and other_index != index
            }
            on_progress(snapshot, pending)

        result = await run_reward_resilient(
            reward,
            sem,
            overall_timeout=max(0.0, judge_deadline - time.monotonic()),
            per_attempt_timeout=judge_attempt_timeout,
            on_retry=publish_retry,
        )
        completed[index] = result
        pending = {
            item.name
            for other_index, item in enumerate(judged)
            if other_index not in completed
        }
        on_progress([*executions, *completed.values()], pending)
        return result

    judged_results = await asyncio.gather(
        *(execute_judge(index, reward) for index, reward in enumerate(judged))
    )
    return [*executions, *judged_results]


def _detail(execution: RewardExecution) -> dict[str, Any]:
    reward = execution.reward
    if execution.succeeded:
        detail = reward.to_detail_dict(round(reward.score, 4))
        detail["status"] = "scored"
    else:
        detail = {
            "status": "errored",
            "kind": _judge_kind(reward),
            "error": execution.error,
            "criteria": [score.to_dict() for score in reward.scores],
        }
    detail["attempts"] = execution.attempts
    return detail


def _atomic_write_json(path: Path, value: Any) -> None:
    """Replace one JSON document only after its scrubbed bytes are durable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(value, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def _output_state(
    executions: list[RewardExecution],
    specs: list[dict[str, Any]] | None,
    pending: set[str],
) -> tuple[dict[str, float], dict[str, Any], dict[str, dict[str, Any]]]:
    failed_names = {
        execution.reward.name for execution in executions if not execution.succeeded
    }
    incomplete_names = failed_names | pending
    successful = [
        execution.reward
        for execution in executions
        if execution.succeeded and execution.reward.name not in incomplete_names
    ]
    by_name, flat = _group_scores(successful)
    main = dict(flat) if incomplete_names else _apply_specs(flat, by_name, specs)

    details: dict[str, Any] = {}
    for execution in executions:
        item = _detail(execution)
        existing = details.get(execution.reward.name)
        if existing is None:
            details[execution.reward.name] = item
        elif isinstance(existing, list):
            existing.append(item)
        else:
            details[execution.reward.name] = [existing, item]

    errors = {
        execution.reward.name: {
            "status": "errored",
            "kind": _judge_kind(execution.reward),
            "error": execution.error,
            "attempts": execution.attempts,
        }
        for execution in executions
        if not execution.succeeded
    }
    for name in pending:
        errors[name] = {
            "status": "errored",
            "kind": "pending",
            "error": "verifier did not complete this dimension",
            "attempts": 0,
        }
    if specs and incomplete_names:
        for spec in specs:
            errors[spec["name"]] = {
                "status": "errored",
                "kind": "aggregate",
                "error": "depends on incomplete dimension(s): "
                + ", ".join(sorted(incomplete_names)),
                "attempts": 0,
            }
    return main, details, errors


def _write_outputs(
    out_path: Path,
    main: dict[str, float],
    details: dict[str, Any],
    errors: dict[str, dict[str, Any]],
    *,
    secrets: tuple[str, ...],
) -> None:
    safe_main = scrub_value(main, secrets)
    safe_details = scrub_value(details, secrets)
    safe_errors = scrub_value(errors, secrets)
    details_path = out_path.with_name("reward-details.json")
    errors_path = out_path.with_name("reward-errors.json")
    if errors:
        # The error marker is the fail-closed half of a progress snapshot. It
        # reaches disk before numeric survivors and is removed only after the
        # completed numeric set is durable.
        _atomic_write_json(errors_path, safe_errors)
        _atomic_write_json(details_path, safe_details)
        _atomic_write_json(out_path, safe_main)
    else:
        _atomic_write_json(out_path, safe_main)
        _atomic_write_json(details_path, safe_details)
        _atomic_write_json(errors_path, {})


def run(
    tests_dir: str | Path,
    *,
    workspace: str | Path = "/app",
    output: str | Path = "/logs/verifier/reward.json",
    max_concurrent_programmatic: int = 8,
    max_concurrent_llm: int = 8,
    max_concurrent_agent: int = 2,
    judge_attempt_timeout: float | None = None,
    redaction_file: str | Path | None = None,
) -> dict[str, float]:
    """Run Rewardkit rewards without letting a judge void other dimensions."""
    out_path = Path(output)
    # This marker must precede every fallible preflight. If discovery, the
    # redaction source, or reward-spec validation fails, Harbor must see a
    # verifier failure rather than a plausible reward from an earlier run.
    _write_outputs(
        out_path,
        {},
        {},
        {
            "__verifier__": {
                "status": "errored",
                "kind": "verifier",
                "error": "verifier preflight did not complete",
                "attempts": 0,
            }
        },
        secrets=(),
    )
    secrets = load_redaction_values(redaction_file)
    rewards = discover(tests_dir, workspace=workspace)
    if not rewards:
        _write_outputs(out_path, {}, {}, {}, secrets=secrets)
        return {}

    specs = _load_reward_specs(tests_dir)
    if specs:
        _validate_reward_specs(specs, {reward.name for reward in rewards})

    def publish(executions: list[RewardExecution], pending: set[str]) -> None:
        main, details, errors = _output_state(executions, specs, pending)
        _write_outputs(out_path, main, details, errors, secrets=secrets)

    # Replace the generic preflight marker with dimension-specific pending
    # state before execution begins.
    publish([], {reward.name for reward in rewards})
    executions = asyncio.run(
        _run_all_resilient(
            rewards,
            max_concurrent_programmatic=max_concurrent_programmatic,
            max_concurrent_llm=max_concurrent_llm,
            max_concurrent_agent=max_concurrent_agent,
            judge_attempt_timeout=judge_attempt_timeout,
            on_progress=publish,
        )
    )
    main, details, errors = _output_state(executions, specs, set())
    _write_outputs(out_path, main, details, errors, secrets=secrets)
    return main
