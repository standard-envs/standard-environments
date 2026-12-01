from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from rewardkit.models import AgentJudge, Binary, Criterion, LLMJudge, Score
from rewardkit.reward import Reward

from ge_criteria import verifier


def _criterion(name: str = "correct") -> Criterion:
    return Criterion(
        name=name, description="The answer is correct", output_format=Binary()
    )


def _judge_reward(
    evidence: Path, *, reference: Path | None = None, timeout: int = 180
) -> Reward:
    return Reward(
        criteria=[_criterion()],
        judge=LLMJudge(
            model="openai/test-model",
            files=(str(evidence),),
            reference=str(reference) if reference else None,
            timeout=timeout,
        ),
        name="judged",
    )


def _layout_of(*rewards: Reward):
    """A RewardKit 0.2 layout with one dimension per reward."""
    from rewardkit.runner import _RewardLayout

    return _RewardLayout(
        dimensions={reward.name: reward for reward in rewards}, specs=[]
    )


@pytest.mark.asyncio
async def test_transient_judge_error_is_retried_then_succeeds(tmp_path: Path) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    calls = 0

    class RateLimitError(Exception):
        pass

    async def run(sem=None):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RateLimitError("429 overloaded")
        reward.scores = [Score(name="correct", value=1.0, raw="yes")]
        return reward.scores

    reward.arun = run
    sleep = AsyncMock()

    result = await verifier.run_reward_resilient(
        reward, sleep=sleep, jitter=lambda _low, _high: 0.0
    )

    assert result.succeeded
    assert result.attempts == 3
    assert reward.score == 1.0
    assert sleep.await_count == 2


def test_terminal_judge_error_does_not_void_programmatic_dimensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    judged = _judge_reward(evidence)
    judged.arun = AsyncMock(side_effect=ValueError("missing judge credential"))

    def passed() -> bool:
        return True

    passed._criterion_name = "programmatic-pass"
    programmatic = Reward(criteria=[passed], name="programmatic")
    monkeypatch.setattr(
        verifier,
        "_discover_layout",
        lambda *_args, **_kwargs: _layout_of(programmatic, judged),
    )
    output = tmp_path / "reward.json"

    rewards = verifier.run(tmp_path, workspace=tmp_path, output=output)

    assert rewards == {"programmatic": 1.0}
    assert json.loads(output.read_text()) == {"programmatic": 1.0}
    errors = json.loads((tmp_path / "reward-errors.json").read_text())
    assert errors["judged"]["status"] == "errored"
    assert errors["judged"]["attempts"] == 1


def test_programmatic_criterion_error_does_not_void_sibling_dimension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def passed() -> bool:
        return True

    def crashed() -> bool:
        raise RuntimeError("criterion dependency unavailable")

    passed._criterion_name = "programmatic-pass"
    crashed._criterion_name = "programmatic-crash"
    good = Reward(criteria=[passed], name="good-programmatic")
    bad = Reward(criteria=[crashed], name="bad-programmatic")
    monkeypatch.setattr(
        verifier,
        "_discover_layout",
        lambda *_args, **_kwargs: _layout_of(bad, good),
    )
    output = tmp_path / "reward.json"

    rewards = verifier.run(tmp_path, workspace=tmp_path, output=output)

    assert rewards == {"good-programmatic": 1.0}
    assert json.loads(output.read_text()) == {"good-programmatic": 1.0}
    errors = json.loads((tmp_path / "reward-errors.json").read_text())
    assert errors["bad-programmatic"]["status"] == "errored"
    assert errors["bad-programmatic"]["kind"] == "programmatic"
    assert errors["bad-programmatic"]["attempts"] == 1
    assert "criterion dependency unavailable" in errors["bad-programmatic"]["error"]
    details = json.loads((tmp_path / "reward-details.json").read_text())
    assert details["good-programmatic"]["status"] == "scored"
    assert details["bad-programmatic"]["status"] == "errored"


@pytest.mark.asyncio
async def test_missing_judge_credential_is_terminal_without_pointless_retry(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    reward.arun = AsyncMock(
        side_effect=RuntimeError("OpenAIError: Missing credentials; set OPENAI_API_KEY")
    )
    sleep = AsyncMock()

    result = await verifier.run_reward_resilient(reward, sleep=sleep)

    assert not result.succeeded
    assert result.attempts == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_authentication_error_type_is_terminal_without_retry(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    calls = 0

    class AuthenticationError(Exception):
        pass

    async def run(sem=None):
        nonlocal calls
        calls += 1
        raise AuthenticationError("provider rejected credential")

    reward.arun = run
    sleep = AsyncMock()

    result = await verifier.run_reward_resilient(reward, sleep=sleep)

    assert not result.succeeded
    assert result.attempts == 1
    assert calls == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_blind_judge_all_zero_with_read_failure_reasoning_is_errored_not_zero(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)

    async def run(sem=None):
        reward.scores = [
            Score(
                name="correct",
                value=0.0,
                raw="no",
                reasoning=(
                    "The sandbox failed, so the workspace filesystem could not be read."
                ),
            )
        ]
        return reward.scores

    reward.arun = run
    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 1
    assert "could not read" in (result.error or "")


@pytest.mark.asyncio
async def test_legitimate_zero_that_mentions_one_access_phrase_is_not_blind_failure(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)

    async def run(sem=None):
        reward.scores = [
            Score(
                name="correct",
                value=0.0,
                raw="no",
                reasoning=(
                    "The answer correctly reports that the requested operation "
                    "returns permission denied, so it does not satisfy the rubric."
                ),
            )
        ]

    reward.arun = run
    result = await verifier.run_reward_resilient(reward)

    assert result.succeeded
    assert reward.score == 0.0


@pytest.mark.asyncio
async def test_judge_criterion_error_invalidates_dimension(tmp_path: Path) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)

    async def run(sem=None):
        reward.scores = [
            Score(
                name="correct",
                value=0.0,
                raw=None,
                error="judge timed out after 30s",
            )
        ]
        return reward.scores

    reward.arun = run
    result = await verifier.run_reward_resilient(
        reward, sleep=AsyncMock(), jitter=lambda _low, _high: 0.0
    )

    assert not result.succeeded
    assert result.attempts == 3
    assert "criterion error" in (result.error or "")


@pytest.mark.asyncio
async def test_empty_judge_evidence_is_real_zero_without_calling_judge(
    tmp_path: Path,
) -> None:
    reward = _judge_reward(tmp_path / "missing-answer.txt")
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert result.succeeded
    assert result.attempts == 0
    assert reward.score == 0.0
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_suspicious_good_judge_score_cannot_come_from_reference_only(
    tmp_path: Path,
) -> None:
    reference = tmp_path / "reference.txt"
    reference.write_text("perfect reference answer")
    reward = _judge_reward(tmp_path / "missing-answer.txt", reference=reference)

    async def contaminated_judge(sem=None):
        reward.scores = [Score(name="correct", value=1.0, raw="yes")]
        return reward.scores

    reward.arun = AsyncMock(side_effect=contaminated_judge)

    result = await verifier.run_reward_resilient(reward)

    assert result.succeeded
    assert reward.score == 0.0
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_judge_attempts_are_capped_below_outer_verifier_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    now = 0.0
    caps: list[float] = []

    async def fake_wait_for(awaitable, *, timeout):
        nonlocal now
        caps.append(timeout)
        awaitable.close()
        now += timeout
        raise TimeoutError

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay

    monkeypatch.setattr(verifier.asyncio, "wait_for", fake_wait_for)
    result = await verifier.run_reward_resilient(
        reward,
        sleep=fake_sleep,
        jitter=lambda _low, _high: 0.0,
        clock=lambda: now,
    )

    assert not result.succeeded
    assert result.attempts == 3
    assert caps == [180.0, 180.0, 180.0]
    assert now == 543.0
    assert now < verifier.OVERALL_JUDGE_DEADLINE_SECONDS


@pytest.mark.asyncio
async def test_declared_judge_timeout_is_respected_but_capped_by_overall_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence, timeout=600)
    now = 0.0
    caps: list[float] = []

    async def fake_wait_for(awaitable, *, timeout):
        nonlocal now
        caps.append(timeout)
        awaitable.close()
        now += timeout
        raise TimeoutError

    monkeypatch.setattr(verifier.asyncio, "wait_for", fake_wait_for)
    result = await verifier.run_reward_resilient(
        reward,
        jitter=lambda _low, _high: 0.0,
        clock=lambda: now,
    )

    assert not result.succeeded
    assert result.attempts == 1
    assert caps == [verifier.OVERALL_JUDGE_DEADLINE_SECONDS]
    assert now == verifier.OVERALL_JUDGE_DEADLINE_SECONDS


@pytest.mark.asyncio
async def test_negated_criterion_stays_real_zero_when_agent_produced_nothing(
    tmp_path: Path,
) -> None:
    criterion = Criterion(
        name="must_not_fail",
        description="The answer avoids a forbidden behavior",
        output_format=Binary(),
        negate=True,
    )
    reward = Reward(
        criteria=[criterion],
        judge=LLMJudge(
            model="openai/test-model",
            files=(str(tmp_path / "missing.txt"),),
        ),
        name="negated",
    )
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert result.succeeded
    assert reward.score == 0.0
    assert reward.scores[0].value == 0.0
    assert reward.scores[0].negate is True
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_judge_relative_criterion_files_resolve_from_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "answer.txt").write_text("agent evidence")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    criterion = Criterion(
        name="correct",
        description="The answer is correct",
        output_format=Binary(),
        files=("answer.txt",),
    )
    reward = Reward(
        criteria=[criterion],
        judge=AgentJudge(agent="claude-code", timeout=30),
        workspace=workspace,
        name="agent-judged",
    )

    async def run(sem=None):
        reward.scores = [Score(name="correct", value=1.0, raw="yes")]

    reward.arun = AsyncMock(side_effect=run)
    result = await verifier.run_reward_resilient(reward)

    assert result.succeeded
    assert reward.score == 1.0
    reward.arun.assert_awaited_once()


@pytest.mark.asyncio
async def test_llm_judge_relative_files_resolve_from_workspace_not_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    evidence = workspace / "answer.txt"
    evidence.write_text("llm evidence")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    reward = Reward(
        criteria=[_criterion()],
        judge=LLMJudge(model="openai/test-model", files=("answer.txt",)),
        workspace=workspace,
        name="llm-judged",
    )

    async def run(sem=None):
        assert isinstance(reward.judge, LLMJudge)
        assert reward.judge.files == (str(evidence),)
        reward.scores = [Score(name="correct", value=1.0, raw="yes")]

    reward.arun = AsyncMock(side_effect=run)
    result = await verifier.run_reward_resilient(reward)

    assert result.succeeded
    assert reward.score == 1.0
    reward.arun.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_snapshot_is_published_before_backoff(tmp_path: Path) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    calls = 0
    events: list[str] = []

    class RateLimitError(Exception):
        pass

    async def run(sem=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitError("429 overloaded")
        reward.scores = [Score(name="correct", value=1.0, raw="yes")]
        return reward.scores

    async def sleep(_delay: float) -> None:
        assert events == ["publish"]
        events.append("sleep")

    reward.arun = run
    result = await verifier.run_reward_resilient(
        reward,
        sleep=sleep,
        jitter=lambda _low, _high: 0.0,
        on_retry=lambda _failed: events.append("publish"),
    )

    assert result.succeeded
    assert events == ["publish", "sleep"]


@pytest.mark.asyncio
async def test_semaphore_queue_time_is_not_a_provider_attempt(tmp_path: Path) -> None:
    first = _judge_reward(tmp_path / "first.txt")
    second = _judge_reward(tmp_path / "second.txt")
    (tmp_path / "first.txt").write_text("first evidence")
    (tmp_path / "second.txt").write_text("second evidence")
    capacity = asyncio.Semaphore(1)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    provider_calls = {"first": 0, "second": 0}

    async def run_first(sem=None):
        async def provider():
            provider_calls["first"] += 1
            first_started.set()
            await release_first.wait()
            first.scores = [Score(name="correct", value=1.0, raw="yes")]

        if sem is None:
            return await provider()
        async with sem:
            return await provider()

    async def run_second(sem=None):
        async def provider():
            provider_calls["second"] += 1
            second.scores = [Score(name="correct", value=1.0, raw="yes")]

        if sem is None:
            return await provider()
        async with sem:
            return await provider()

    first.arun = run_first
    second.arun = run_second
    first_task = asyncio.create_task(
        verifier.run_reward_resilient(
            first, capacity, per_attempt_timeout=1.0, overall_timeout=1.0
        )
    )
    await first_started.wait()
    second_task = asyncio.create_task(
        verifier.run_reward_resilient(
            second,
            capacity,
            per_attempt_timeout=0.02,
            overall_timeout=1.0,
            sleep=AsyncMock(),
            jitter=lambda _low, _high: 0.0,
        )
    )

    await asyncio.sleep(0.05)
    assert provider_calls == {"first": 1, "second": 0}
    release_first.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)

    assert first_result.attempts == 1
    assert second_result.attempts == 1
    assert provider_calls == {"first": 1, "second": 1}


@pytest.mark.asyncio
async def test_hung_programmatic_dimension_does_not_block_sibling_progress(
    tmp_path: Path,
) -> None:
    def passed() -> bool:
        return True

    def hung() -> bool:
        return True

    passed._criterion_name = "programmatic-pass"
    hung._criterion_name = "programmatic-hung"
    good = Reward(criteria=[passed], name="good-programmatic")
    blocked = Reward(criteria=[hung], name="hung-programmatic")
    never = asyncio.Event()

    async def run_good(sem=None):
        good.scores = [Score(name="programmatic-pass", value=1.0, raw=True)]

    async def run_blocked(sem=None):
        await never.wait()

    good.arun = run_good
    blocked.arun = run_blocked
    output = tmp_path / "reward.json"
    snapshots: list[tuple[dict[str, float], dict[str, object]]] = []

    def publish(done: list[verifier.RewardExecution], pending: set[str]) -> None:
        main, details, errors = verifier._layout_output_state(
            _layout_of(blocked, good), done, pending
        )
        verifier._write_outputs(output, main, details, errors, secrets=())
        snapshots.append(
            (
                json.loads(output.read_text()),
                json.loads((tmp_path / "reward-errors.json").read_text()),
            )
        )

    executions = await verifier._run_all_resilient(
        [blocked, good],
        max_concurrent_programmatic=2,
        max_concurrent_llm=1,
        max_concurrent_agent=1,
        judge_attempt_timeout=None,
        programmatic_timeout=0.02,
        on_progress=publish,
    )

    by_name = {item.reward.name: item for item in executions}
    assert by_name["good-programmatic"].succeeded
    assert not by_name["hung-programmatic"].succeeded
    assert "exceeded overall" in (by_name["hung-programmatic"].error or "")
    assert any(
        rewards == {"good-programmatic": 1.0}
        and errors["hung-programmatic"]["kind"] == "pending"
        for rewards, errors in snapshots
    )


@pytest.mark.asyncio
async def test_unreadable_judge_evidence_is_errored_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    reward.arun = AsyncMock()
    original_open = verifier.os.open

    def denied(path: Path | str, *args, **kwargs):
        if Path(path) == evidence or (
            kwargs.get("dir_fd") is not None and path == evidence.name
        ):
            raise PermissionError("private material")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(verifier.os, "open", denied)
    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "cannot read declared evidence" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_symlinked_evidence_cannot_resolve_to_verifier_reference(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reference = tmp_path / "tests" / "reference" / "answer.txt"
    reference.parent.mkdir(parents=True)
    reference.write_text("gold answer")
    evidence = workspace / "answer.txt"
    evidence.symlink_to(reference)
    reward = _judge_reward(evidence)
    reward.workspace = workspace
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "symbolic links are not allowed" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_broken_host_symlink_is_unreadable_not_empty(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    evidence = workspace / "answer.txt"
    evidence.symlink_to("/host/path/not-mounted-in-verifier")
    reward = _judge_reward(evidence)
    reward.workspace = workspace
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "symbolic links are not allowed" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_declared_evidence_directory_rejects_contained_symlink(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    evidence_dir = workspace / "evidence"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "agent.txt").write_text("real agent evidence")
    reference = tmp_path / "tests" / "reference" / "answer.txt"
    reference.parent.mkdir(parents=True)
    reference.write_text("gold answer")
    (evidence_dir / "borrowed.txt").symlink_to(reference)
    reward = _judge_reward(evidence_dir)
    reward.workspace = workspace
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "symbolic links are not allowed" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
async def test_declared_evidence_directory_rejects_fifo_without_opening_or_judging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    (evidence_dir / "agent.txt").write_text("real agent evidence")
    fifo = evidence_dir / "attacker-controlled.fifo"
    os.mkfifo(fifo)
    reward = _judge_reward(evidence_dir)
    reward.workspace = tmp_path
    reward.arun = AsyncMock()
    original_open = verifier.os.open

    def refuse_blocking_open(path: Path | str, *args, **kwargs):
        if Path(path) == fifo or (
            kwargs.get("dir_fd") is not None and path == fifo.name
        ):
            raise AssertionError("special file reached the blocking open path")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(verifier.os, "open", refuse_blocking_open)

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "not a regular file" in (result.error or "")
    reward.arun.assert_not_awaited()


def test_judge_output_is_scrubbed_before_any_sidecar_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    secret = '{"refresh_token":"refresh-value-abcdef","account_id":"acct-123456"}'
    redactions = tmp_path / "redactions.json"
    redactions.write_text(json.dumps([secret]))
    redactions.chmod(0o600)
    judged = _judge_reward(evidence)
    judged.scores = [
        Score(
            name="correct",
            value=0.0,
            raw=None,
            error=f"criterion echoed {secret}",
        )
    ]
    judged.arun = AsyncMock(side_effect=ValueError(f"provider echoed {secret}"))
    monkeypatch.setattr(
        verifier,
        "_discover_layout",
        lambda *_args, **_kwargs: _layout_of(judged),
    )
    output = tmp_path / "reward.json"

    verifier.run(tmp_path, workspace=tmp_path, output=output, redaction_file=redactions)

    written = b"".join(
        path.read_bytes()
        for path in (
            output,
            tmp_path / "reward-details.json",
            tmp_path / "reward-errors.json",
        )
    )
    assert secret.encode() not in written
    assert b"refresh-value-abcdef" not in written
    assert b"[redacted:credential]" in written
    assert not list(tmp_path.glob(".reward*.json.*"))


def test_atomic_judge_output_keeps_prior_document_on_serialization_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "reward.json"
    output.write_text('{"prior": 1}')

    def fail_after_partial_write(_value, handle, **_kwargs):
        handle.write("{")
        raise OSError("disk full")

    monkeypatch.setattr(verifier.json, "dump", fail_after_partial_write)
    with pytest.raises(OSError, match="disk full"):
        verifier._atomic_write_json(output, {"new": 2})

    assert output.read_text() == '{"prior": 1}'
    assert not list(tmp_path.glob(".reward.json.*"))


def test_programmatic_dimension_is_durable_before_judge_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    judged = _judge_reward(evidence)

    def passed() -> bool:
        return True

    passed._criterion_name = "programmatic-pass"
    programmatic = Reward(criteria=[passed], name="programmatic")
    output = tmp_path / "reward.json"
    original = verifier.run_reward_resilient

    async def controlled(reward, sem=None, **kwargs):
        if reward.judge is None:
            return await original(reward, sem, **kwargs)
        # The orchestration runs and publishes all programmatic dimensions
        # before starting a judge that may consume most of Harbor's deadline.
        assert json.loads(output.read_text()) == {"programmatic": 1.0}
        failed = verifier.RewardExecution(
            reward=reward, attempts=1, error="RateLimitError: overloaded"
        )
        kwargs["on_retry"](failed)
        assert json.loads(output.read_text()) == {"programmatic": 1.0}
        errors = json.loads((tmp_path / "reward-errors.json").read_text())
        assert errors["judged"]["attempts"] == 1
        reward.scores = [Score(name="correct", value=1.0, raw="yes")]
        return verifier.RewardExecution(reward=reward, attempts=2)

    monkeypatch.setattr(
        verifier,
        "_discover_layout",
        lambda *_args, **_kwargs: _layout_of(programmatic, judged),
    )
    monkeypatch.setattr(verifier, "run_reward_resilient", controlled)

    rewards = verifier.run(tmp_path, workspace=tmp_path, output=output)

    assert rewards == {"programmatic": 1.0, "judged": 1.0}
    assert json.loads((tmp_path / "reward-errors.json").read_text()) == {}


@pytest.mark.parametrize("preflight", ["discover", "spec"])
def test_preflight_failure_replaces_stale_numeric_output_before_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preflight: str
) -> None:
    output = tmp_path / "reward.json"
    output.write_text(json.dumps({"stale-perfect-score": 1.0}))
    (tmp_path / "reward-details.json").write_text(
        json.dumps({"stale-perfect-score": {"status": "scored"}})
    )
    (tmp_path / "reward-errors.json").write_text("{}")

    if preflight == "discover":
        failure: Exception = RuntimeError("bad tests tree")
        expected: type[Exception] = RuntimeError
    else:
        # RewardKit 0.2 validates reward.toml specs while building the layout.
        failure = ValueError("invalid aggregate spec")
        expected = ValueError
    monkeypatch.setattr(verifier, "_discover_layout", Mock(side_effect=failure))

    with pytest.raises(expected):
        verifier.run(tmp_path, workspace=tmp_path, output=output)

    assert json.loads(output.read_text()) == {}
    assert json.loads((tmp_path / "reward-details.json").read_text()) == {}
    errors = json.loads((tmp_path / "reward-errors.json").read_text())
    assert errors == {
        "__verifier__": {
            "status": "errored",
            "kind": "verifier",
            "error": "verifier preflight did not complete",
            "attempts": 0,
        }
    }


def _write_tests(root: Path, files: dict[str, str]) -> Path:
    """Write a tests/ tree from relative paths to source text."""
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


_EXISTS = (
    'import rewardkit as rk\nrk.file_exists("a.txt")\nrk.file_exists("missing.txt")\n'
)
_CONTAINS = 'import rewardkit as rk\nrk.file_contains("a.txt", "hello")\n'
_BOOM = (
    "import rewardkit as rk\n\n"
    "@rk.criterion\n"
    "def boom(workspace) -> bool:\n"
    '    raise RuntimeError("criterion broke")\n\n'
    "rk.boom()\n"
)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello\n")
    return workspace


def test_the_scaffold_shape_scores_under_reward_like_rewardkit(tmp_path: Path) -> None:
    """RewardKit 0.2 names a root-level criteria file's score `reward`; so do we."""
    import rewardkit

    tests = _write_tests(tmp_path / "tests", {"criteria.py": _EXISTS})
    workspace = _workspace(tmp_path)

    ours = verifier.run(tests, workspace=workspace, output=tmp_path / "ge/reward.json")
    theirs = rewardkit.run(
        tests, workspace=workspace, output=tmp_path / "rk/reward.json"
    )

    assert ours == theirs == {"reward": 0.5}


def test_grouped_dimensions_and_root_aggregates_match_rewardkit(tmp_path: Path) -> None:
    """Files grouped in a dimension and a root [[reward]] score as RewardKit's do."""
    import rewardkit

    tests = _write_tests(
        tmp_path / "tests",
        {
            "quality/files.py": _EXISTS,
            "quality/content.py": _CONTAINS,
            "format/only.py": _CONTAINS,
            "reward.toml": '[[reward]]\nname = "overall"\naggregation = "all-pass"\n',
        },
    )
    workspace = _workspace(tmp_path)

    ours = verifier.run(tests, workspace=workspace, output=tmp_path / "ge/reward.json")
    theirs = rewardkit.run(
        tests, workspace=workspace, output=tmp_path / "rk/reward.json"
    )

    assert ours == theirs
    details = json.loads((tmp_path / "ge/reward-details.json").read_text())
    assert details["quality"]["kind"] == "group"
    leaves = [c["detail"] for c in details["quality"]["components"]]
    assert {leaf["status"] for leaf in leaves} == {"scored"}


def test_a_broken_file_errors_only_its_own_dimension(tmp_path: Path) -> None:
    """A raising criterion voids its dimension and the root aggregate only."""
    tests = _write_tests(
        tmp_path / "tests",
        {
            "quality/files.py": _EXISTS,
            "quality/broken.py": _BOOM,
            "format/only.py": _CONTAINS,
        },
    )
    workspace = _workspace(tmp_path)

    main = verifier.run(tests, workspace=workspace, output=tmp_path / "reward.json")

    assert main == {"format": 1.0}
    errors = json.loads((tmp_path / "reward-errors.json").read_text())
    assert set(errors) == {"quality"}
    assert "criterion broke" in errors["quality"]["error"]


def test_a_dimension_whose_only_input_is_a_folder_matches_rewardkit(
    tmp_path: Path,
) -> None:
    """A one-input group folds into its child, even when that child is a group."""
    import rewardkit

    tests = _write_tests(
        tmp_path / "tests",
        {
            "quality/sub/files.py": _EXISTS,
            "quality/sub/content.py": _CONTAINS,
            "format/only.py": _CONTAINS,
        },
    )
    workspace = _workspace(tmp_path)

    ours = verifier.run(tests, workspace=workspace, output=tmp_path / "ge/reward.json")
    theirs = rewardkit.run(
        tests, workspace=workspace, output=tmp_path / "rk/reward.json"
    )

    assert ours == theirs
    details = json.loads((tmp_path / "ge/reward-details.json").read_text())
    leaves = [c["detail"] for c in details["quality"]["components"]]
    assert [leaf["status"] for leaf in leaves] == ["scored", "scored"]
