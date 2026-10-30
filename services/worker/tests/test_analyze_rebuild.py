"""The Analyze board rebuild workflow: one run per owner however many ask, one more
pass when a mark arrives during a pass, and a history that stays short."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_worker.workflows.analyze_rebuild import (
    PASSES_PER_EXECUTION,
    AnalyzeBoardRebuildWorkflow,
    AnalyzeRebuildInput,
)

QUEUE = "analyze-rebuild-test"


class Passes:
    """A stand-in `analyze_rebuild_pass` that answers from a script."""

    def __init__(self, answers: list[bool]) -> None:
        """Answer each pass from *answers*, then False."""
        self.answers = list(answers)
        self.calls: list[AnalyzeRebuildInput] = []
        self.gate = asyncio.Event()
        self.gate.set()

    @activity.defn(name="analyze_rebuild_pass")
    async def run(self, request: AnalyzeRebuildInput) -> bool:
        """Record the pass, wait for the gate, and answer the next scripted value."""
        self.calls.append(request)
        await self.gate.wait()
        return self.answers.pop(0) if self.answers else False


@asynccontextmanager
async def _running(passes: Passes) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the scripted pass."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[AnalyzeBoardRebuildWorkflow],
            activities=[passes.run],
        )
        async with worker:
            yield env.client


async def _start(client: Client, owner: str):
    """Start (or join) the owner's rebuild exactly as the API's starter does."""
    return await client.start_workflow(
        "AnalyzeBoardRebuildWorkflow",
        {"kind": "benchmark", "owner_id": owner},
        id=f"analyze-rebuild-benchmark-{owner}",
        task_queue=QUEUE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


async def test_concurrent_starts_for_one_owner_share_one_run() -> None:
    """Twenty asks while a pass is open join one workflow and run one pass."""
    passes = Passes([False])
    passes.gate.clear()
    async with _running(passes) as client:
        owner = str(uuid4())
        handles = [await _start(client, owner) for _ in range(20)]
        assert len({h.result_run_id for h in handles}) == 1
        passes.gate.set()
        await handles[0].result()
    assert len(passes.calls) == 1


async def test_a_mark_arriving_during_a_pass_runs_one_more_pass() -> None:
    """A pass that reports a late mark is followed by exactly one more."""
    passes = Passes([True, False])
    async with _running(passes) as client:
        await (await _start(client, str(uuid4()))).result()
    assert len(passes.calls) == 2


async def test_different_owners_run_apart() -> None:
    """Two owners' asks are two workflows."""
    passes = Passes([])
    async with _running(passes) as client:
        first = await _start(client, str(uuid4()))
        second = await _start(client, str(uuid4()))
        await first.result()
        await second.result()
    assert len(passes.calls) == 2


async def test_a_run_that_keeps_finding_marks_continues_as_new() -> None:
    """After the pass budget the run continues as new instead of growing its history."""
    passes = Passes([True] * (PASSES_PER_EXECUTION + 1))
    async with _running(passes) as client:
        handle = await _start(client, str(uuid4()))
        await handle.result(follow_runs=True)
    assert len(passes.calls) == PASSES_PER_EXECUTION + 2
