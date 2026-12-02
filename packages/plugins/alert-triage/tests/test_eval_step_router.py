"""STA-192 spike: the router hands each step of one trial to its own child agent, as a step's marker file says."""

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from at_support import PLUGIN
from harbor.models.task.config import TaskOS
from harbor.trial.trial import Trial

SPIKE = PLUGIN / "evals" / "spike"
if str(SPIKE) not in sys.path:
    sys.path.insert(0, str(SPIKE))

import step_router  # noqa: E402

STUB = "stub_children:StubChild"
PROMPT = "# Executor\n\nCarry out the plan.\n"
PROMPT_PATH = "/workspace/handoff/executor-prompt.md"


class FakeEnv:
    """The container as the router sees it: `cat <path>` over a dict of files, and the env overlays in force."""

    def __init__(self, files: dict[str, str]):
        """Hold the container's files, and what each exec ran under."""
        self.files = files
        self.overlays: list[dict[str, str]] = []
        self.execs: list[tuple[str, dict[str, str]]] = []

    @contextlib.contextmanager
    def scoped_exec_env(self, env: dict[str, str]):
        """Overlay `env` onto every exec made inside the block, as Harbor's environment does."""
        self.overlays.append(env)
        try:
            yield
        finally:
            self.overlays.pop()

    async def exec(self, command: str, **options: object) -> SimpleNamespace:
        """Answer `cat` and `rm -f` over the files as the container would; any other command succeeds."""
        self.execs.append((command, {key: value for overlay in self.overlays for key, value in overlay.items()}))
        verb, _, rest = command.partition(" ")
        path = rest.removeprefix("-f ").strip("'")
        if verb == "rm":
            self.files.pop(path, None)
        elif verb == "cat":
            if path not in self.files:
                return SimpleNamespace(return_code=1, stdout="", stderr="No such file")
            return SimpleNamespace(return_code=0, stdout=self.files[path], stderr="")
        return SimpleNamespace(return_code=0, stdout="", stderr="")


def make_router(tmp_path: Path) -> "step_router.StepRouterAgent":
    """A router over two recording children, one per step."""
    children = {
        step: {"import_path": STUB, "kwargs": {"label": step}, "env": {"WHO": step}} for step in ("triage", "executor")
    }
    children["executor"]["instruction_file"] = PROMPT_PATH
    return step_router.StepRouterAgent(logs_dir=tmp_path, children=children)


def env_in(step: str, *, prompt: bool = True) -> FakeEnv:
    """A container whose step setup wrote `step` as the marker."""
    files = {step_router.MARKER: f"{step}\n"}
    if prompt:
        files[PROMPT_PATH] = PROMPT
    return FakeEnv(files)


def calls(router: "step_router.StepRouterAgent", step: str) -> list:
    """What the child of `step` was asked."""
    return router.children[step].calls


def test_marker_routes_first_run_to_triage_second_to_executor(tmp_path: Path) -> None:
    """The marker, not the order of calls, picks the child; the executor gets the prompt file, not the step text."""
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
    """After a triage run, a skipped step leaves a `skipped` line in `router.jsonl` and starts no child."""
    router = make_router(tmp_path)
    asyncio.run(router.run("triage text", env_in("triage"), SimpleNamespace()))
    router.step_skipped()
    events = [json.loads(line)["event"] for line in (tmp_path / "router.jsonl").read_text().splitlines()]
    assert events == ["run", "skipped"]
    assert calls(router, "executor") == []


def test_marker_is_consumed_so_a_step_that_writes_none_fails(tmp_path: Path) -> None:
    """A second step whose `setup.sh` wrote no marker must not run the previous step's child again."""
    router = make_router(tmp_path)
    env = env_in("triage")
    asyncio.run(router.run("triage text", env, SimpleNamespace()))
    with pytest.raises(ValueError, match=step_router.MARKER):
        asyncio.run(router.run("next step", env, SimpleNamespace()))
    assert [kind for kind, _ in calls(router, "triage")] == ["run"]


@pytest.mark.parametrize("files", [{}, {step_router.MARKER: "reviewer\n"}])
def test_missing_or_unknown_marker_raises(tmp_path: Path, files: dict[str, str]) -> None:
    """No marker, or one that names no child, is an error naming the marker, never a guess."""
    router = make_router(tmp_path)
    with pytest.raises(ValueError, match=step_router.MARKER):
        asyncio.run(router.run("text", FakeEnv(files), SimpleNamespace()))


def test_executor_step_without_prompt_raises(tmp_path: Path) -> None:
    """The executor child is never started on the step's own text when triage left no prompt."""
    router = make_router(tmp_path)
    with pytest.raises(ValueError, match=PROMPT_PATH):
        asyncio.run(router.run("step text", env_in("executor", prompt=False), SimpleNamespace()))
    assert calls(router, "executor") == []


def test_setup_installs_every_child_once(tmp_path: Path) -> None:
    """Both CLIs go in at the trial's one `setup`, because Harbor calls it once and never per step."""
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


def test_each_child_runs_under_its_own_env(tmp_path: Path) -> None:
    """Harbor scopes only the router's env onto execs, so the router scopes the child's own over its run."""
    router = make_router(tmp_path)
    env = env_in("executor")
    asyncio.run(router.run("step text", env, SimpleNamespace()))
    ran = [seen for command, seen in env.execs if "executor.instruction" in command]
    assert ran == [{"WHO": "executor"}]


def test_each_child_installs_under_its_own_env(tmp_path: Path) -> None:
    """The same holds at `setup`, where the CLIs go in."""
    router = make_router(tmp_path)
    seen: dict[str, dict[str, str]] = {}
    env = FakeEnv({})
    for step, child in router.children.items():
        original = child.setup

        async def recording(environment, step=step, original=original):
            """Note the env the child's install would run under."""
            seen[step] = {key: value for overlay in environment.overlays for key, value in overlay.items()}
            await original(environment)

        child.setup = recording
    asyncio.run(router.setup(env))
    assert seen == {"triage": {"WHO": "triage"}, "executor": {"WHO": "executor"}}


def test_web_tools_policy_reaches_every_child(tmp_path: Path) -> None:
    """Harbor sets the policy on the router before any step, so each child gets it, under its own env."""
    router = make_router(tmp_path)
    env = FakeEnv({})
    asyncio.run(router.set_web_tools_disabled(True, env))
    assert calls(router, "triage") == calls(router, "executor") == [("web_tools", True)]


def test_refusal_is_read_from_the_child_that_ran(tmp_path: Path) -> None:
    """Only the last child's logs say whether the model refused, and before any run nothing did."""
    children = {
        step: {"import_path": STUB, "kwargs": {"label": step, "refused": step == "executor"}}
        for step in ("triage", "executor")
    }
    router = step_router.StepRouterAgent(logs_dir=tmp_path, children=children)
    assert router.refused_in_logs() is False
    asyncio.run(router.run("triage text", env_in("triage", prompt=False), SimpleNamespace()))
    assert router.refused_in_logs() is False
    asyncio.run(router.run("step text", env_in("executor"), SimpleNamespace()))
    assert router.refused_in_logs() is True


@pytest.mark.parametrize("configured", ["skills", "mcp_servers"])
def test_harbor_accepts_a_task_that_configures_skills_or_mcp_servers(tmp_path: Path, configured: str) -> None:
    """Harbor's pre-start gate refuses an agent that declares no skills or MCP support; the router forwards both."""
    router = make_router(tmp_path)
    router.mcp_servers = [SimpleNamespace(name="github", headers=None)] if configured == "mcp_servers" else []
    trial = SimpleNamespace(
        agent=router,
        user_agent=None,
        agent_environment=SimpleNamespace(os=TaskOS.LINUX),
        config=SimpleNamespace(agent=SimpleNamespace(name="step-router", skills=[], mcp_servers=router.mcp_servers)),
        _effective_skills_dir="/skills" if configured == "skills" else None,
    )
    Trial._validate_agent_capabilities(trial)
