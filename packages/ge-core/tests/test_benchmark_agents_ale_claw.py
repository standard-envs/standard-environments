import asyncio
import sys
from types import SimpleNamespace

import pytest

from ge_core.benchmark_agents.ale_claw import run_task


def executor(tmp_path):
    return SimpleNamespace(
        type="local",
        sandbox=SimpleNamespace(endpoint="http://desktop:8000"),
        cua_bridge_url=lambda: "http://desktop:8000",
        config=object(),
        work_dir=str(tmp_path),
    )


@pytest.mark.parametrize("status", ["completed", "failed", "timeout"])
def test_native_deployer_result_and_parser_are_retained(monkeypatch, tmp_path, status):
    supplied = executor(tmp_path)
    builder = object()
    events = []
    result = SimpleNamespace(status=status)

    class Deployer:
        def __init__(self, value):
            assert value is supplied

        async def install(self):
            events.append("install")

        async def launch(self, prompt):
            events.append(prompt)
            return result

        def parse_artifacts(self, **kwargs):
            assert kwargs == dict(
                work_dir=tmp_path,
                config=supplied.config,
                run_result=result,
                builder=builder,
            )
            events.append("parse")

    monkeypatch.setitem(
        sys.modules,
        "ale_run.agents.ale_claw.deployer",
        SimpleNamespace(AleClawDeployer=Deployer),
    )
    assert asyncio.run(run_task(supplied, "native instruction", builder)) is result
    assert events == ["install", "native instruction", "parse"]


def test_missing_desktop_is_rejected_before_native_import(tmp_path):
    supplied = executor(tmp_path)
    supplied.sandbox.endpoint = ""
    with pytest.raises(ValueError, match="live desktop"):
        asyncio.run(run_task(supplied, "instruction", object()))


def test_cancellation_is_not_converted_to_success(monkeypatch, tmp_path):
    class Deployer:
        def __init__(self, value):
            pass

        async def install(self):
            pass

        async def launch(self, prompt):
            raise asyncio.CancelledError

    monkeypatch.setitem(
        sys.modules,
        "ale_run.agents.ale_claw.deployer",
        SimpleNamespace(AleClawDeployer=Deployer),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_task(executor(tmp_path), "instruction", object()))
