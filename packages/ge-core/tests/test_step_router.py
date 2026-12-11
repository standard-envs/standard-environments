"""The router hands each step of one trial to its own child agent, as a step's
marker file says."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from harbor.agents import base as harbor_agent_base
from harbor.agents.base import BaseAgent
from harbor.agents.factory import AgentFactory
from harbor.models.task.config import TaskOS
from harbor.models.trial.config import AgentConfig
from harbor.trial.trial import Trial

from ge_core.harbor.step_router import MARKER, StepRouterAgent

PROMPT = "# Executor\n\nCarry out the plan.\n"
PROMPT_PATH = "/workspace/handoff/executor-prompt.md"
KIT = {"GE_KIT_DIR": "/opt/ge/kit"}


class StubChild(BaseAgent):
    """A child that calls no model and records what the router asks of it."""

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *,
        label: str = "",
        refused: bool = False,
        **kwargs: Any,
    ):
        """`label` names the step it serves; `refused` is the verdict its logs give."""
        super().__init__(logs_dir, model_name, **kwargs)
        self.label, self.refused = label, refused
        self.calls: list[tuple[str, Any]] = []

    @staticmethod
    def name() -> str:
        """The name Harbor records for this agent."""
        return "stub-child"

    def version(self) -> str | None:
        """A stub has no version."""
        return None

    async def setup(self, environment: Any) -> None:
        """Record the one install."""
        self.calls.append(("setup", None))

    async def run(self, instruction: str, environment: Any, context: Any) -> None:
        """Record the call and run one command, so the env it ran under is logged."""
        self.calls.append(("run", instruction))
        await environment.exec(command=f"run-{self.label}")

    def populate_context_post_run(self, context: Any) -> None:
        """Record that the router asked this child to fill the context."""
        self.calls.append(("populate", None))

    async def set_web_tools_disabled(self, disabled: bool, environment: Any) -> None:
        """Record the rollout's network policy."""
        self.calls.append(("web_tools", disabled))

    def refused_in_logs(self) -> bool:
        """Say what the test told this stub its logs hold."""
        return self.refused


class FakeEnv:
    """The container as the router sees it: `cat` and `rm -f` over a dict of files,
    and the env overlays in force."""

    def __init__(self, files: dict[str, str]):
        """Hold the container's files, and what each exec ran under."""
        self.files = files
        self.overlays: list[dict[str, str]] = []
        self.execs: list[tuple[str, dict[str, str]]] = []

    @contextlib.contextmanager
    def scoped_exec_env(self, env: dict[str, str]):
        """Overlay `env` onto every exec made inside the block, as Harbor does."""
        self.overlays.append(env)
        try:
            yield
        finally:
            self.overlays.pop()

    def env_now(self) -> dict[str, str]:
        """Every overlay in force right now, merged."""
        return {k: v for overlay in self.overlays for k, v in overlay.items()}

    async def exec(self, command: str, **options: object) -> SimpleNamespace:
        """Answer `cat` and `rm -f` over the files as the container would; any other
        command succeeds."""
        self.execs.append((command, self.env_now()))
        verb, _, rest = command.partition(" ")
        path = rest.removeprefix("-f ").strip("'")
        if verb == "rm":
            self.files.pop(path, None)
        elif verb == "cat":
            if path not in self.files:
                return SimpleNamespace(return_code=1, stdout="", stderr="No such file")
            return SimpleNamespace(return_code=0, stdout=self.files[path], stderr="")
        return SimpleNamespace(return_code=0, stdout="", stderr="")


def children(**per_step: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Two stub children, triage under the kit env and the executor reading its
    prompt, each with its `per_step` kwargs."""
    return {
        "triage": {
            "import_path": f"{__name__}:StubChild",
            "kwargs": {"label": "triage", **per_step.get("triage", {})},
            "env": KIT,
        },
        "executor": {
            "import_path": f"{__name__}:StubChild",
            "kwargs": {"label": "executor", **per_step.get("executor", {})},
            "instruction_file": PROMPT_PATH,
        },
    }


def make_router(tmp_path: Path, **per_step: dict[str, Any]) -> StepRouterAgent:
    """A router over the two stub children."""
    return StepRouterAgent(logs_dir=tmp_path, children=children(**per_step))


def env_in(step: str, *, prompt: bool = True) -> FakeEnv:
    """A container whose step setup wrote `step` as the marker."""
    files = {MARKER: f"{step}\n"}
    if prompt:
        files[PROMPT_PATH] = PROMPT
    return FakeEnv(files)


def calls(router: StepRouterAgent, step: str) -> list:
    """What the child of `step` was asked."""
    return router.children[step].calls


def test_marker_routes_first_run_to_triage_second_to_executor(tmp_path: Path) -> None:
    """The marker, not call order, picks the child; the executor gets the prompt
    file, not the step text."""
    router = make_router(tmp_path)
    asyncio.run(router.run("triage text", env_in("triage"), SimpleNamespace()))
    asyncio.run(router.run("executor step text", env_in("executor"), SimpleNamespace()))
    assert calls(router, "triage") == [("run", "triage text")]
    assert calls(router, "executor") == [("run", PROMPT)]


def test_marker_wins_over_call_order(tmp_path: Path) -> None:
    """A trial that starts at the executor step still runs the executor child first."""
    router = make_router(tmp_path)
    asyncio.run(router.run("step text", env_in("executor"), SimpleNamespace()))
    assert calls(router, "triage") == []
    assert [kind for kind, _ in calls(router, "executor")] == ["run"]


def test_skipped_step_runs_no_child_and_is_logged(tmp_path: Path) -> None:
    """After a triage run, a skipped step leaves a `skipped` line in `router.jsonl`
    and starts no child."""
    router = make_router(tmp_path)
    asyncio.run(router.run("triage text", env_in("triage"), SimpleNamespace()))
    router.step_skipped()
    lines = (tmp_path / "router.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in lines] == ["run", "skipped"]
    assert calls(router, "executor") == []


def test_marker_is_consumed_so_a_step_that_writes_none_fails(tmp_path: Path) -> None:
    """A second step whose `setup.sh` wrote no marker must not run the previous
    step's child again."""
    router = make_router(tmp_path)
    env = env_in("triage")
    asyncio.run(router.run("triage text", env, SimpleNamespace()))
    with pytest.raises(ValueError, match=MARKER):
        asyncio.run(router.run("next step", env, SimpleNamespace()))
    assert [kind for kind, _ in calls(router, "triage")] == ["run"]


@pytest.mark.parametrize("files", [{}, {MARKER: "reviewer\n"}])
def test_missing_or_unknown_marker_raises(
    tmp_path: Path, files: dict[str, str]
) -> None:
    """No marker, or one that names no child, is an error naming the marker."""
    router = make_router(tmp_path)
    with pytest.raises(ValueError, match=MARKER):
        asyncio.run(router.run("text", FakeEnv(files), SimpleNamespace()))


def test_executor_step_without_prompt_raises(tmp_path: Path) -> None:
    """The executor child never starts on the step's own text when triage left no
    prompt."""
    router = make_router(tmp_path)
    with pytest.raises(ValueError, match=PROMPT_PATH):
        asyncio.run(
            router.run("step", env_in("executor", prompt=False), SimpleNamespace())
        )
    assert calls(router, "executor") == []


def test_executor_step_with_a_blank_prompt_raises(tmp_path: Path) -> None:
    """A prompt file with nothing in it is no prompt, as the step's `[ -s ]` check
    already holds."""
    router = make_router(tmp_path)
    env = FakeEnv({MARKER: "executor\n", PROMPT_PATH: " \n"})
    with pytest.raises(ValueError, match=PROMPT_PATH):
        asyncio.run(router.run("step", env, SimpleNamespace()))
    assert calls(router, "executor") == []


def test_a_step_that_fails_to_route_leaves_no_child_to_read_logs_from(
    tmp_path: Path,
) -> None:
    """Harbor still asks for the refusal and the context after a failed `run`, and
    the child of the step before must not answer."""
    router = make_router(tmp_path, triage={"refused": True})
    asyncio.run(router.run("triage", env_in("triage"), SimpleNamespace()))
    assert router.refused_in_logs() is True
    with pytest.raises(ValueError, match=MARKER):
        asyncio.run(router.run("next step", FakeEnv({}), SimpleNamespace()))
    router.populate_context_post_run(SimpleNamespace())
    assert router.refused_in_logs() is False
    assert [kind for kind, _ in calls(router, "triage")] == ["run"]


def test_a_child_takes_the_routers_model_unless_it_names_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor's `--model` reaches the router only, so a child that names no model
    gets that one and a child that names one keeps it."""
    monkeypatch.setattr(
        harbor_agent_base, "parse_model_name", lambda name, **options: (None, name)
    )
    specs = children()
    specs["executor"]["model_name"] = "other/model"
    router = StepRouterAgent(
        logs_dir=tmp_path, model_name="anthropic/m", children=specs
    )
    assert router.children["triage"].model_name == "anthropic/m"
    assert router.children["executor"].model_name == "other/model"


def test_each_child_gets_the_routers_skills_and_mcp_servers(tmp_path: Path) -> None:
    """Harbor hands the task's skills and MCP servers to the router only, so each
    child must be built holding them."""
    servers = [SimpleNamespace(name="github", headers=None)]
    router = StepRouterAgent(
        logs_dir=tmp_path,
        children=children(),
        mcp_servers=servers,
        skills_dir="/skills",
    )
    for child in router.children.values():
        assert child.mcp_servers == servers
        assert child.skills_dir == "/skills"


def test_setup_installs_every_child_once(tmp_path: Path) -> None:
    """Both CLIs are installed at the trial's one `setup`, which Harbor calls once,
    never per step."""
    router = make_router(tmp_path)
    asyncio.run(router.setup(FakeEnv({})))
    assert calls(router, "triage") == [("setup", None)]
    assert calls(router, "executor") == [("setup", None)]


def test_context_is_filled_by_the_child_that_ran(tmp_path: Path) -> None:
    """`populate_context_post_run` goes to the last child that ran, not to both."""
    router = make_router(tmp_path)
    asyncio.run(router.run("text", env_in("triage"), SimpleNamespace()))
    router.populate_context_post_run(SimpleNamespace())
    assert [kind for kind, _ in calls(router, "triage")] == ["run", "populate"]
    assert calls(router, "executor") == []


def test_a_child_runs_under_its_own_env_and_the_other_under_none(
    tmp_path: Path,
) -> None:
    """Harbor scopes only the router's env onto execs, so triage's `GE_KIT_DIR` is
    scoped over its run and the executor's run sees none."""
    router = make_router(tmp_path)
    triage_env, executor_env = env_in("triage"), env_in("executor")
    asyncio.run(router.run("text", triage_env, SimpleNamespace()))
    asyncio.run(router.run("text", executor_env, SimpleNamespace()))
    assert dict(triage_env.execs)["run-triage"] == KIT
    assert dict(executor_env.execs)["run-executor"] == {}


def test_each_child_installs_under_its_own_env(tmp_path: Path) -> None:
    """The same holds at `setup`, where the CLIs are installed."""
    router = make_router(tmp_path)
    seen: dict[str, dict[str, str]] = {}
    for step, child in router.children.items():

        async def recording(environment: FakeEnv, step: str = step) -> None:
            """Note the env this child's install would run under."""
            seen[step] = environment.env_now()

        child.setup = recording
    asyncio.run(router.setup(FakeEnv({})))
    assert seen == {"triage": KIT, "executor": {}}


def test_web_tools_policy_reaches_every_child(tmp_path: Path) -> None:
    """Harbor sets the policy on the router before any step, so each child gets it."""
    router = make_router(tmp_path)
    asyncio.run(router.set_web_tools_disabled(True, FakeEnv({})))
    assert calls(router, "triage") == calls(router, "executor") == [("web_tools", True)]


def test_refusal_is_read_from_the_child_that_ran(tmp_path: Path) -> None:
    """Only the last child's logs say whether the model refused; before a run, none
    did."""
    router = make_router(tmp_path, executor={"refused": True})
    assert router.refused_in_logs() is False
    asyncio.run(router.run("triage", env_in("triage", prompt=False), SimpleNamespace()))
    assert router.refused_in_logs() is False
    asyncio.run(router.run("step text", env_in("executor"), SimpleNamespace()))
    assert router.refused_in_logs() is True


@pytest.mark.parametrize("configured", ["skills", "mcp_servers"])
def test_harbor_accepts_a_task_that_configures_skills_or_mcp_servers(
    tmp_path: Path, configured: str
) -> None:
    """Harbor's pre-start gate refuses an agent that declares neither skills nor MCP
    support; the router declares both."""
    router = make_router(tmp_path)
    servers = [SimpleNamespace(name="github", headers=None)]
    router.mcp_servers = servers if configured == "mcp_servers" else []
    trial = SimpleNamespace(
        agent=router,
        user_agent=None,
        agent_environment=SimpleNamespace(os=TaskOS.LINUX),
        config=SimpleNamespace(
            agent=SimpleNamespace(
                name="step-router", skills=[], mcp_servers=router.mcp_servers
            )
        ),
        _effective_skills_dir="/skills" if configured == "skills" else None,
    )
    Trial._validate_agent_capabilities(trial)


def test_harbor_builds_the_router_from_its_own_import_path(tmp_path: Path) -> None:
    """The path the class reports and the `children` kwarg build a router holding
    each child, the way Harbor builds any agent from an `AgentConfig`."""
    config = AgentConfig(
        import_path=StepRouterAgent.import_path(), kwargs={"children": children()}
    )
    built = AgentFactory.create_agent_from_config(config, logs_dir=tmp_path)
    assert isinstance(built, StepRouterAgent)
    assert sorted(built.children) == ["executor", "triage"]
