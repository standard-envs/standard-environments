"""STA-1581: a run shows the one log its task names, live, in place of its agent's."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli_core.scrubber import Scrubber
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live.task_log import read_task_live_log, task_live_log
from ge_core.live.vm import VmLivePublication
from ge_core.live.watcher import TrialWatcher
from ge_core.live_relay import LiveRelayPush, LiveRelayReader
from ge_core.live_trajectory import (
    LiveStreamState,
    LiveTier,
    read_latest_step_batch,
    read_meta,
    read_steps,
)

pytestmark = pytest.mark.usefixtures("private_umask")

SECRET = "made-up-value-0123456789abcdef"
LINES = (
    "10:00:01  planner  says  Start with the parser.\n10:00:02  board  task  opened\n"
)


def _trial(tmp_path: Path, setting: str) -> tuple[Path, Path]:
    """A trial folder and the task it runs, whose task.toml holds *setting*."""
    trial, task = tmp_path / "task__trial", tmp_path / "bundle"
    (trial / "agent").mkdir(parents=True)
    task.mkdir()
    (task / "instruction.md").write_text("Fix the parser.\n")
    (task / "task.toml").write_text(f'version = "1.0"\n\n[metadata.ge]\n{setting}\n')
    return trial, task


def _text(trial: Path) -> str:
    """Everything the stream says after the request it opens on."""
    return "".join(str(step["message"]) for step in read_steps(trial)[1:])


@pytest.mark.parametrize("log", ["agent/team.log", "live/combined.log"])
@pytest.mark.parametrize(
    "agent", ["claude-code", "codex", "team-harness", "some_launcher:SomeAgent"]
)
def test_the_named_log_is_shown_and_the_agents_own_output_is_not(
    tmp_path: Path, agent: str, log: str
) -> None:
    """One harness of each kind: its own text file, session files, neither, and a class
    a launcher names. The log is the agent container's, or a launcher's beside it."""
    trial, task = _trial(tmp_path, f'live_log = "{log}"')
    (trial / "live").mkdir()
    (trial / log).write_text(LINES)
    (trial / "agent" / f"{agent}.txt").write_text('{"type": "the agent\'s own"}\n')
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "24"
    sessions.mkdir(parents=True)
    (sessions / "rollout.jsonl").write_text('{"type": "session_meta", "payload": {}}\n')

    meta = LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name=agent, task_dir=task
    )

    assert [step["source"] for step in read_steps(trial)] == ["user", "agent"]
    assert _text(trial) == LINES
    batch = read_latest_step_batch(trial)
    assert batch is not None and batch.cursor.source == log
    assert meta.live_tier is LiveTier.RAW


@pytest.mark.parametrize(
    "setting",
    [
        "",
        'live_log = "../outside.log"',
        'live_log = "agent/deeper/a.log"',
        "live_log = 7",
    ],
)
def test_without_a_file_it_may_name_the_agents_output_is_shown_as_before(
    tmp_path: Path, setting: str
) -> None:
    """No setting, or one that names no such file, opens nothing new."""
    trial, task = _trial(tmp_path, setting)
    (tmp_path / "outside.log").write_text("outside the trial's folder")
    (trial / "agent" / "deeper").mkdir()
    (trial / "agent" / "deeper" / "a.log").write_text("in a deeper folder")
    (trial / "agent" / "terminus-2.txt").write_text("the agent's own output")

    LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name="terminus-2", task_dir=task
    )

    assert _text(trial) == "the agent's own output"


@pytest.mark.parametrize("linked", ["live", "live/combined.log"])
def test_a_link_out_of_the_trial_is_never_followed(tmp_path: Path, linked: str) -> None:
    """Neither the folder nor the file may lead out of the trial's own folder."""
    trial, task = _trial(tmp_path, 'live_log = "live/combined.log"')
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "combined.log").write_text("another run's lines")
    (trial / linked).parent.mkdir(exist_ok=True)
    (trial / linked).symlink_to(
        tmp_path / "elsewhere" / Path(linked).relative_to("live")
    )

    meta = LiveTrialPublisher().publish(
        trial, job_id=uuid4(), agent_name="team-harness", task_dir=task
    )

    assert (meta.state, read_steps(trial)) == (LiveStreamState.DEGRADED, [])


@pytest.mark.parametrize("cut", [len(SECRET), 11], ids=["whole", "over two updates"])
def test_a_secret_the_tasks_log_writes_is_masked(tmp_path: Path, cut: int) -> None:
    """The run's own secret never streams, also when an update ends inside it."""
    trial, task = _trial(tmp_path, 'live_log = "agent/team.log"')
    log = trial / "agent" / "team.log"
    publisher, job_id = LiveTrialPublisher(), uuid4()
    for piece in (f"10:00:01  board  key  {SECRET[:cut]}", f"{SECRET[cut:]} end\n"):
        with log.open("a") as stream:
            stream.write(piece)
        publisher.publish(
            trial,
            job_id=job_id,
            agent_name="team-harness",
            scrub=Scrubber([SECRET]),
            task_dir=task,
        )

    assert SECRET[:11] not in _text(trial)
    assert _text(trial).startswith("10:00:01  board  key  [redacted")
    assert _text(trial).endswith(" end\n")


def test_the_end_of_the_log_is_shown_before_the_graders_output(tmp_path: Path) -> None:
    """Text held back as a possible secret is shown once the grader has started."""
    trial, task = _trial(tmp_path, 'live_log = "agent/team.log"')
    (trial / "agent" / "team.log").write_text(LINES + SECRET[:9])
    (trial / "verifier").mkdir()
    (trial / "verifier" / "test-stdout.txt").write_text("graded\n")

    LiveTrialPublisher().drain(
        trial,
        job_id=uuid4(),
        agent_name="team-harness",
        scrub=Scrubber([SECRET]),
        task_dir=task,
    )

    assert _text(trial) == LINES + SECRET[:9] + "Verifier started.graded\n"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('live_log = "agent/team.log"', "agent/team.log"),
        ('live_log = "live/combined.log"', "live/combined.log"),
        ('live_log = "live/run-1_all.v2.log"', "live/run-1_all.v2.log"),
        ('live_log = "team.log"', None),
        ('live_log = "/logs/agent/team.log"', None),
        ('live_log = "../other/team.log"', None),
        ('live_log = "agent/../team.log"', None),
        ('live_log = "agent/.hidden"', None),
        ('live_log = ".ge-live/steps.jsonl"', None),
        ('live_log = "steps/one/agent/team.log"', None),
        ('live_log = "verifier/reward-details.json"', None),
        ('live_log = ""', None),
        ('live_log = ["agent/team.log"]', None),
        ("other = 1", None),
    ],
)
def test_the_setting_is_one_file_in_a_folder_of_the_trial(
    line: str, expected: str | None
) -> None:
    """The page and the machine read the setting by this one rule."""
    assert task_live_log(tomllib.loads(f"[metadata.ge]\n{line}\n")) == expected


@pytest.mark.parametrize("raw", [{}, {"metadata": 1}, {"metadata": {"ge": "x"}}])
def test_a_task_with_no_such_table_names_no_log(raw: dict) -> None:
    """A stock Harbor task has no `[metadata.ge]`, and nothing breaks on it."""
    assert task_live_log(raw) is None


def test_an_unreadable_task_file_names_no_log(tmp_path: Path) -> None:
    """The live view goes on without the setting when task.toml cannot be read."""
    assert read_task_live_log(None) is None
    assert read_task_live_log(tmp_path) is None
    (tmp_path / "task.toml").write_text("[metadata.ge\n")
    assert read_task_live_log(tmp_path) is None
    (tmp_path / "task.toml").write_text("a = " + "[" * 2000 + "]" * 2000)
    assert read_task_live_log(tmp_path) is None


_IMPORT_PATH = "sta1679_never_import.module:Harness"


def _watched_trial(
    tmp_path: Path,
    agent: dict[str, object],
    *,
    setting: str = 'live_log = "live/combined.log"',
    task_path: str | None = None,
    with_task: bool = True,
    with_toml: bool = True,
    instruction: str | None = "Fix the parser.\n",
) -> tuple[Path, Path, Path]:
    """Create a job output tree, trial config and task bundle for watcher tests."""
    output = tmp_path / "jobs"
    trial = output / "task__trial"
    task = tmp_path / "bundle"
    (trial / "agent").mkdir(parents=True)
    (trial / "live").mkdir()
    task.mkdir()
    if instruction is not None:
        (task / "instruction.md").write_text(instruction)
    if with_toml:
        (task / "task.toml").write_text(
            f'version = "1.0"\n\n[metadata.ge]\n{setting}\n'
        )
    config: dict[str, object] = {"agent": agent}
    if with_task:
        config["task"] = {"path": str(task) if task_path is None else task_path}
    (trial / "config.json").write_text(json.dumps(config))
    return output, trial, task


@pytest.mark.parametrize(
    ("agent", "expected_name"),
    [
        ({"name": "custom", "import_path": _IMPORT_PATH}, "custom"),
        ({"name": None, "import_path": _IMPORT_PATH}, "unknown"),
        ({"import_path": _IMPORT_PATH}, "unknown"),
    ],
    ids=["named", "name-null", "name-omitted"],
)
def test_import_path_launcher_publishes_declared_live_log_without_importing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: dict[str, object],
    expected_name: str,
) -> None:
    """Import-path-only configs match named controls without leaking or importing."""
    output, trial, _task = _watched_trial(tmp_path, agent)
    (trial / "live" / "combined.log").write_text(LINES)
    (trial / "agent" / "unknown.txt").write_text("decoy unknown")
    (trial / "agent" / f"{_IMPORT_PATH}.txt").write_text("decoy import path")
    original_import = importlib.import_module

    def forbid_target(name: str, package: str | None = None):
        """Fail if the watcher attempts to import the declared launcher module."""
        if name.startswith("sta1679_never_import"):
            raise AssertionError(f"unexpected import: {name}")
        return original_import(name, package)

    monkeypatch.setattr(importlib, "import_module", forbid_target)

    [meta] = TrialWatcher().watch_job(output, job_id=uuid4())

    assert meta.state is LiveStreamState.RUNNING
    assert meta.agent_name == expected_name
    assert meta.live_tier is LiveTier.RAW
    assert meta.detail is None
    assert meta.last_step_id == 2
    assert [step["source"] for step in read_steps(trial)] == ["user", "agent"]
    assert _text(trial) == LINES
    assert _IMPORT_PATH not in meta.model_dump_json()
    assert _IMPORT_PATH not in json.dumps(read_steps(trial))
    assert "sta1679_never_import" not in sys.modules
    assert "sta1679_never_import.module" not in sys.modules


@pytest.mark.parametrize(
    "agent",
    [
        {},
        {"name": None},
        {"name": None, "import_path": None},
        {"name": None, "import_path": ""},
        {"name": None, "import_path": "   "},
        {"name": None, "import_path": "example.module"},
        {"name": None, "import_path": ":Harness"},
        {"name": None, "import_path": "example.module:"},
        {"name": None, "import_path": "example:Harness:Extra"},
        {"name": None, "import_path": "../evil:Harness"},
        {"name": None, "import_path": "example..module:Harness"},
        {"name": None, "import_path": ".example:Harness"},
        {"name": None, "import_path": "example.:Harness"},
        {"name": None, "import_path": "example module:Harness"},
        {"name": None, "import_path": "example.module:Harness "},
        {"name": None, "import_path": "example.module:123"},
        {"name": None, "import_path": "example.module:Outer.Inner"},
        {"name": None, "import_path": 123},
        {"name": None, "import_path": [_IMPORT_PATH]},
        {"name": 123, "import_path": _IMPORT_PATH},
        {"name": [], "import_path": _IMPORT_PATH},
        {"name": False, "import_path": _IMPORT_PATH},
        {"name": None, "import_path": _IMPORT_PATH, "model_name": 123},
        {"import_path": _IMPORT_PATH, "model_name": False},
    ],
)
def test_invalid_import_path_or_config_stays_degraded(
    tmp_path: Path, agent: dict[str, object]
) -> None:
    """Missing, malformed or non-structural agent configs never publish the log."""
    output, trial, _task = _watched_trial(tmp_path, agent)
    (trial / "live" / "combined.log").write_text(LINES)
    (trial / "agent" / "unknown.txt").write_text("decoy unknown")

    [meta] = TrialWatcher().watch_job(output, job_id=uuid4())

    assert meta.state is LiveStreamState.DEGRADED
    assert meta.agent_name == "unknown"
    assert meta.last_step_id == 0
    assert meta.detail == "trial configuration is unavailable"
    assert read_steps(trial) == []
    assert _IMPORT_PATH not in meta.model_dump_json()


@pytest.mark.parametrize(
    ("setting", "task_path", "with_task", "with_toml"),
    [
        ("", None, True, True),
        ('live_log = "verifier/test-stdout.txt"', None, True, True),
        ('live_log = "../outside.log"', None, True, True),
        ('live_log = "live/combined.log"', None, False, True),
        ('live_log = "live/combined.log"', "data/task", True, True),
        ('live_log = "live/combined.log"', None, True, False),
    ],
    ids=[
        "undeclared",
        "verifier-log",
        "traversal-log",
        "missing-task",
        "relative-task",
        "missing-toml",
    ],
)
def test_import_path_without_declared_live_log_stays_degraded(
    tmp_path: Path,
    setting: str,
    task_path: str | None,
    with_task: bool,
    with_toml: bool,
) -> None:
    """An import-path-only config stays degraded even when decoy native files exist."""
    output, trial, _task = _watched_trial(
        tmp_path,
        {"name": None, "import_path": _IMPORT_PATH},
        setting=setting,
        task_path=task_path,
        with_task=with_task,
        with_toml=with_toml,
    )
    (trial / "agent" / "unknown.txt").write_text("decoy unknown")
    (trial / "agent" / "example.txt").write_text("decoy example")
    (trial / "agent" / f"{_IMPORT_PATH}.txt").write_text("decoy import path")
    (trial / "live" / "combined.log").write_text(LINES)

    [meta] = TrialWatcher().watch_job(output, job_id=uuid4())

    assert meta.state is LiveStreamState.DEGRADED
    assert meta.agent_name == "unknown"
    assert meta.last_step_id == 0
    assert meta.detail == "trial configuration is unavailable"
    assert read_steps(trial) == []


@pytest.mark.parametrize("linked", ["live", "live/combined.log"])
def test_import_path_live_log_never_follows_symlinks(
    tmp_path: Path, linked: str
) -> None:
    """Symlinked folders or files remain refused for import-path-only launchers."""
    output, trial, _task = _watched_trial(tmp_path, {"import_path": _IMPORT_PATH})
    (trial / "live").rmdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "combined.log").write_text("outside lines\n")
    (trial / linked).parent.mkdir(exist_ok=True)
    (trial / linked).symlink_to(
        tmp_path / "elsewhere" / Path(linked).relative_to("live")
    )

    [meta] = TrialWatcher().watch_job(output, job_id=uuid4())

    assert meta.state is LiveStreamState.DEGRADED
    assert meta.agent_name == "unknown"
    assert meta.last_step_id == 0
    assert read_steps(trial) == []


def test_import_path_live_log_handles_startup_scrub_verifier_removal_and_seal(
    tmp_path: Path,
) -> None:
    """Follow the full lifecycle from absent file through scrub, verifier and seal."""
    output, trial, task = _watched_trial(
        tmp_path,
        {"name": None, "import_path": _IMPORT_PATH, "model_name": "test-model"},
        instruction=None,
    )
    watcher, job_id, scrub = TrialWatcher(), uuid4(), Scrubber([SECRET])

    [startup] = watcher.watch_job(output, job_id=job_id, scrub=scrub)
    assert startup.state is LiveStreamState.RUNNING
    assert startup.agent_name == "unknown"
    assert startup.model_name == "test-model"
    assert startup.live_tier is LiveTier.RAW
    assert startup.last_step_id == 0

    log = trial / "live" / "combined.log"
    for piece in (f"10:00:01  board  key  {SECRET[:11]}", f"{SECRET[11:]} end\n"):
        with log.open("a") as stream:
            stream.write(piece)
        [updated] = watcher.watch_job(output, job_id=job_id, scrub=scrub)
        assert updated.state is LiveStreamState.RUNNING

    (trial / "verifier").mkdir()
    (trial / "verifier" / "test-stdout.txt").write_text("graded\n")
    [sealed] = watcher.reconcile_job(
        output,
        job_id=job_id,
        trial_ids={},
        state=LiveStreamState.COMPLETE,
        scrub=scrub,
    )

    assert sealed.state is LiveStreamState.COMPLETE
    assert sealed.agent_name == "unknown"
    assert sealed.model_name == "test-model"
    steps = read_steps(trial)
    joined = "".join(str(step["message"]) for step in steps)
    assert SECRET[:11] not in joined
    assert "[redacted" in joined
    assert " end\nVerifier started.graded\n" in joined
    assert _IMPORT_PATH not in sealed.model_dump_json()

    (task / "task.toml").write_text('version = "1.0"\n')
    [dropped] = watcher.watch_job(output, job_id=job_id, scrub=scrub)
    assert dropped.state is LiveStreamState.COMPLETE
    persisted = read_meta(trial)
    assert persisted is not None and persisted.state is LiveStreamState.COMPLETE


def test_import_path_live_log_reaches_relay_reader_without_duplicates(
    tmp_path: Path,
) -> None:
    """VmLivePublication pushes scrubbed steps to the relay with no replay dupes."""
    output, trial, _task = _watched_trial(tmp_path, {"import_path": _IMPORT_PATH})
    (trial / "live" / "combined.log").write_text(
        f"{LINES}10:00:03  board  key  {SECRET}\n"
    )
    bucket = tmp_path / "bucket"
    store = LocalNamedObjectStore(bucket)
    job_id = uuid4()
    scrub = Scrubber([SECRET])
    publication = VmLivePublication(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=None,
        scrub=scrub,
        poll_seconds=0.01,
    )
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")

    async def run() -> None:
        """Exercise publication, replay, fresh watcher resume and reader cursors."""
        await publication.tick()
        meta = await reader.meta(trial.name)
        assert meta is not None
        assert (meta.state, meta.agent_name, meta.live_tier) == (
            LiveStreamState.RUNNING,
            "unknown",
            LiveTier.RAW,
        )
        steps, reached = await reader.steps(trial.name, after_sequence=0, after_step=0)
        assert [step["source"] for step in steps] == ["user", "agent"]
        agent_text = steps[1]["message"]
        assert LINES in agent_text
        assert SECRET not in agent_text
        assert "[redacted" in agent_text

        await publication.tick()
        TrialWatcher().watch_job(output, job_id=job_id, scrub=scrub, drain=True)
        await publication.tick()
        replayed, reached_same = await reader.steps(
            trial.name, after_sequence=0, after_step=0
        )
        delta, _ = await reader.steps(
            trial.name, after_sequence=reached, after_step=steps[-1]["step_id"]
        )
        assert replayed == steps
        assert reached_same == reached
        assert delta == []
        assert not reader.restarted

        await LiveRelayPush(store, job_id=job_id, phase="agent").sync(
            output, scrub=scrub
        )
        retried, reached_retry = await reader.steps(
            trial.name, after_sequence=reached, after_step=steps[-1]["step_id"]
        )
        assert reader.restarted
        assert retried == steps
        assert reached_retry > reached
        after_retry, _ = await reader.steps(
            trial.name,
            after_sequence=reached_retry,
            after_step=retried[-1]["step_id"],
        )
        assert after_retry == []
        assert not reader.restarted

        for path in bucket.rglob("*"):
            if path.is_file():
                assert _IMPORT_PATH not in path.name
                assert _IMPORT_PATH not in path.read_text(encoding="utf-8")
                assert SECRET not in path.read_text(encoding="utf-8")

    asyncio.run(run())


def test_import_path_live_log_removed_between_polls_degrades_preserving_steps(
    tmp_path: Path,
) -> None:
    """Dropping live_log on a later poll degrades cleanly and keeps published steps."""
    output, trial, task = _watched_trial(tmp_path, {"import_path": _IMPORT_PATH})
    (trial / "live" / "combined.log").write_text(LINES)
    (trial / "agent" / "unknown.txt").write_text("decoy unknown")
    watcher, job_id = TrialWatcher(), uuid4()

    [first] = watcher.watch_job(output, job_id=job_id)
    assert first.state is LiveStreamState.RUNNING
    assert first.last_step_id == 2

    (task / "task.toml").write_text('version = "1.0"\n')
    [second] = watcher.watch_job(output, job_id=job_id)
    assert second.state is LiveStreamState.DEGRADED
    assert second.agent_name == "unknown"
    assert second.last_step_id == 2
    assert second.detail == "trial configuration is unavailable"
    assert _text(trial) == LINES


def test_import_path_deeply_nested_toml_degrades_without_blocking_sibling(
    tmp_path: Path,
) -> None:
    """Deeply nested task.toml degrades one trial without aborting sibling discovery."""
    output = tmp_path / "jobs"
    bad_trial = output / "a_bad__trial"
    bad_task = tmp_path / "bad_bundle"
    (bad_trial / "agent").mkdir(parents=True)
    bad_task.mkdir()
    (bad_task / "task.toml").write_text("a = " + "[" * 2000 + "]" * 2000)
    (bad_trial / "config.json").write_text(
        json.dumps(
            {
                "agent": {"name": None, "import_path": _IMPORT_PATH},
                "task": {"path": str(bad_task)},
            }
        )
    )
    good_trial = output / "b_good__trial"
    good_task = tmp_path / "good_bundle"
    (good_trial / "agent").mkdir(parents=True)
    (good_trial / "live").mkdir()
    good_task.mkdir()
    (good_task / "instruction.md").write_text("Fix the parser.\n")
    (good_task / "task.toml").write_text(
        'version = "1.0"\n\n[metadata.ge]\nlive_log = "live/combined.log"\n'
    )
    (good_trial / "live" / "combined.log").write_text(LINES)
    (good_trial / "config.json").write_text(
        json.dumps(
            {
                "agent": {"name": None, "import_path": _IMPORT_PATH},
                "task": {"path": str(good_task)},
            }
        )
    )

    metas = TrialWatcher().watch_job(output, job_id=uuid4())

    by_name = {meta.trial_name: meta for meta in metas}
    bad = by_name["a_bad__trial"]
    good = by_name["b_good__trial"]
    assert bad.state is LiveStreamState.DEGRADED
    assert bad.agent_name == "unknown"
    assert bad.last_step_id == 0
    assert good.state is LiveStreamState.RUNNING
    assert good.agent_name == "unknown"
    assert _text(good_trial) == LINES
