"""Secured acceptance rejects partial grades and budgets creator memory safely."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harbor.job import Job
from test_phase_runtime_feedback import phase_probe as phase_probe

from ge_core.plugins.skill2env import engine, runtime
from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditError


@pytest.mark.parametrize("agent", ["oracle", "nop"])
@pytest.mark.parametrize("step", [False, True], ids=["root", "step"])
@pytest.mark.parametrize("malformed", [False, True], ids=["errored", "malformed"])
def test_secured_trial_refuses_persisted_reward_errors(
    tmp_path, monkeypatch, agent, step, malformed
):
    """Surviving numeric rewards cannot hide root, step or malformed errors."""
    jobs = tmp_path / "jobs"
    job_dir = jobs / agent
    trial_name = "task__trial"
    verifier = job_dir / trial_name
    if step:
        verifier /= "steps/01-check"
    verifier /= "verifier"
    verifier.mkdir(parents=True)
    payload = (
        "{"
        if malformed
        else json.dumps(
            {
                "quality": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "judge exhausted retries",
                    "attempts": 3,
                }
            }
        )
    )
    (verifier / "reward-errors.json").write_text(payload)
    trial = SimpleNamespace(
        trial_name=trial_name,
        exception_info=None,
        verifier_result=SimpleNamespace(rewards={"artifact": 1.0}),
    )
    job = SimpleNamespace(
        job_dir=job_dir,
        run=AsyncMock(return_value=SimpleNamespace(trial_results=[trial])),
    )
    monkeypatch.setattr(Job, "create", AsyncMock(return_value=job))
    dimension = "__verifier__" if malformed else "quality"
    if step:
        dimension = "01-check/" + dimension
    with pytest.raises(BuildAuditError, match=dimension):
        runtime.SecuredHarborTrialRunner().run(
            tmp_path / "task", agent=agent, jobs_dir=jobs
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("workers", [1, 4])
async def test_generation_reserves_host_and_network_memory(
    phase_probe, monkeypatch, workers
):
    """Maximum concurrent creator limits leave space for Docker and both helpers."""
    phase_probe.policy["max_parallel_workers"] = workers
    limits = []

    def create(request, auth, work, *args, container_args, **kwargs):
        """Capture the real creator cgroup limit without launching Docker."""
        limits.append(int(container_args[container_args.index("--memory") + 1][:-1]))
        root = work / "candidates"
        root.mkdir()
        (root / "inventory.json").write_text("{}")
        return root

    monkeypatch.setattr(engine, "generate_candidates", create)
    await phase_probe.run("generation")
    memory_mb = phase_probe.policy["memory_mb"]
    assert limits == [(memory_mb - 2048 - 2 * 256) // workers]
    assert limits[0] * workers + 2048 + 2 * 256 <= memory_mb
    assert any(name.endswith("done.json") for name in phase_probe.written)


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_mb", [2048, 2560, 2563])
async def test_impossible_creator_budget_stops_before_docker(phase_probe, memory_mb):
    """Host/helper reservations must leave at least one MiB per creator worker."""
    phase_probe.policy["memory_mb"] = memory_mb
    with pytest.raises(ValueError, match="insufficient creator memory"):
        await phase_probe.run("generation")
    assert not phase_probe.events
    assert not phase_probe.written
