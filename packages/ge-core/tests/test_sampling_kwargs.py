"""A run's sampling handed to the ported agents that send their own."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_local_runner import _unrouted_spec

from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.harbor import custom_agent_loader, launch_options
from ge_core.harbor.custom_agents import CustomAgentBinding
from ge_core.harbor.launch_options import LaunchOptionRefused
from ge_core.harbor.sampling_kwargs import run_sampling_kwargs, split_sampling_kwargs

RUN = {"temperature": 0.6, "top_p": 0.95, "top_k": 20}


@pytest.mark.parametrize("harness", ["enterprisebench-react", "apex-swe-integration"])
def test_an_agent_that_sends_its_own_sampling_takes_the_runs(harness: str) -> None:
    """The two declaring agents get the fields their completion call accepts."""
    assert run_sampling_kwargs(harness, RUN) == {
        "sampling_temperature": 0.6,
        "sampling_top_p": 0.95,
    }
    assert run_sampling_kwargs(harness, {"top_k": 20}) == {}
    assert run_sampling_kwargs(harness, None) == {}


@pytest.mark.parametrize("harness", ["archipelago-loop", "goose", "claude-code"])
def test_an_agent_that_sends_none_is_left_to_the_deployment(harness: str) -> None:
    """An agent with no declared fields gets no sampling kwargs."""
    assert run_sampling_kwargs(harness, RUN) == {}


def test_split_takes_only_the_declared_agents_sampling_kwargs() -> None:
    """Only a declaring agent's sampling kwargs are split off from the rest."""
    kwargs = {"sampling_temperature": 0.6, "reasoning_effort": "high"}
    assert split_sampling_kwargs("enterprisebench-react", kwargs) == (
        {"reasoning_effort": "high"},
        {"sampling_temperature": 0.6},
    )
    # Another harness owns no such kwarg, so admission sees and refuses it.
    assert split_sampling_kwargs("goose", kwargs) == (kwargs, {})


@pytest.mark.parametrize("value", [2.5, -1, "0.6", True])
def test_split_refuses_a_value_outside_the_registry(value: object) -> None:
    """A sampling kwarg outside its range or type is refused by field name."""
    with pytest.raises(LaunchOptionRefused, match="temperature"):
        split_sampling_kwargs("enterprisebench-react", {"sampling_temperature": value})


def test_the_runner_passes_a_declared_agents_sampling_to_harbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered config keeps a declaring agent's sampling kwargs."""
    entry = {
        "name": "enterprisebench-react",
        "model_name": "openai/sh-1a2b3c4d-qwen",
        "kwargs": {"sampling_temperature": 0.6, "sampling_top_p": 0.95},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    def load_agent(binding: CustomAgentBinding) -> type[object]:
        """Stand in for the runner's separate validation of the custom import."""
        assert binding.name == "enterprisebench-react"
        return object

    monkeypatch.setattr(custom_agent_loader, "load_custom_agent_class", load_agent)
    monkeypatch.setattr(
        launch_options, "user_facing_launch_options", lambda _harness, _policy: ()
    )
    config = runner._render_config(_unrouted_spec(entry))

    assert config["agents"][0]["kwargs"] == {
        "sampling_temperature": 0.6,
        "sampling_top_p": 0.95,
    }


def test_the_runner_refuses_sampling_kwargs_on_an_agent_that_declares_none(
    tmp_path: Path,
) -> None:
    """A sampling kwarg on any other agent is an unsafe route."""
    entry = {
        "name": "codex",
        "model_name": "openai/gpt-5.4-mini",
        "kwargs": {"sampling_temperature": 0.6},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute):
        runner._render_config(_unrouted_spec(entry))


def test_the_runner_refuses_an_out_of_range_sampling_kwarg(tmp_path: Path) -> None:
    """An out-of-range value in a stored config refuses the launch."""
    entry = {
        "name": "enterprisebench-react",
        "model_name": "openai/sh-1a2b3c4d-qwen",
        "kwargs": {"sampling_temperature": 9},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    with pytest.raises(UnsafeModelRoute, match="temperature"):
        runner._render_config(_unrouted_spec(entry))
