"""STA-1581: a run shows the one log its task names, live, in place of its agent's."""

from __future__ import annotations

import tomllib
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli_core.scrubber import Scrubber
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live.task_log import read_task_live_log, task_live_log
from ge_core.live_trajectory import (
    LiveStreamState,
    LiveTier,
    read_latest_step_batch,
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
