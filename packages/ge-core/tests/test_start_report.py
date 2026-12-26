"""STA-1574: a Docker task's start is recorded part by part beside its trial."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harbor.environments.base import ExecResult, HealthcheckError
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig, HealthcheckConfig
from harbor.models.trial.paths import TrialPaths
from harbor.trial.trial import Trial

from ge_cli_core.credential_channel import SERVICE_CHANNEL_PATH_ENV
from ge_core.harbor import source_environment
from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
from ge_core.harbor.start_report import read_start_report


def environment(
    tmp_path: Path,
    task_toml: str = "",
    session_id: str = "trial__env",
    kind: type[GuardedDockerEnvironment] = GuardedDockerEnvironment,
) -> GuardedDockerEnvironment:
    """The guarded environment of a task with an `observer` beside `main`, under the
    name Harbor gives the task's own."""
    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True, exist_ok=True)
    (root / "environment" / "Dockerfile").write_text("FROM alpine\n")
    (root / "task.toml").write_text(task_toml)
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir(exist_ok=True)
    return kind(
        environment_dir=root / "environment",
        environment_name="report",
        session_id=session_id,
        trial_paths=trial,
        task_env_config=EnvironmentConfig(),
    )


def report(env: GuardedDockerEnvironment) -> dict:
    """What the agent environment wrote into the trial folder."""
    path = env.trial_paths.trial_dir / ".ge-start-trial__env.json"
    return json.loads(path.read_text())


def compose(monkeypatch, env, answers: dict[str, ExecResult]) -> list[list[str]]:
    """Answer each Compose verb from *answers*, streaming its output as Docker does."""
    calls: list[list[str]] = []

    async def run(
        command, check=True, timeout_sec=None, stdin_data=None, on_output=None
    ):
        """One Compose command: record it, stream its lines, return or time out."""
        calls.append(command)
        answer = answers[command[0]]
        if on_output is not None:
            for line in (answer.stdout or "").splitlines(keepends=True):
                await on_output(line, "stdout")
        if answer.return_code == TIMED_OUT:
            raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
        return answer

    monkeypatch.setattr(env, "_run_docker_compose_command", run)
    return calls


TIMED_OUT = -9

PS = "\n".join(
    [
        'time="now" level=warning msg="a Compose warning"',
        json.dumps(
            {"Service": "main", "State": "running", "Health": "", "ExitCode": 0}
        ),
        json.dumps({"Service": "seed", "State": "exited", "Health": "", "ExitCode": 0}),
        json.dumps({"Service": "observer", "State": "running", "Health": "unhealthy"}),
    ]
)
LOGS = "".join(f"log line {n}\n" for n in range(40))


async def test_a_failed_start_keeps_each_service_and_a_down_ones_whole_log(
    tmp_path, monkeypatch
):
    """One `ps`, logs for the unhealthy service alone, and Harbor's error unchanged."""
    env = environment(tmp_path)
    failure = RuntimeError("container observer is unhealthy")

    async def start(_self, force_build):
        """Fail as `compose up --wait` does."""
        raise failure

    monkeypatch.setattr(DockerEnvironment, "start", start)
    calls = compose(
        monkeypatch,
        env,
        {
            "ps": ExecResult(stdout=PS, return_code=0),
            "logs": ExecResult(stdout=LOGS, return_code=0),
        },
    )

    with pytest.raises(RuntimeError) as raised:
        await env.start(False)

    assert raised.value is failure
    assert [command[0] for command in calls] == ["ps", "logs"]
    assert calls[1] == ["logs", "--no-color", "--no-log-prefix", "observer"]
    main, seed, observer = report(env)["containers"]
    assert (main["service"], main["up"], main["log"]) == ("main", True, [])
    assert (seed["service"], seed["up"], seed["log"]) == ("seed", True, [])
    assert (observer["up"], observer["health"]) == (False, "unhealthy")
    assert observer["log"] == [f"log line {n}" for n in range(40)]


async def test_a_start_harbor_cuts_off_at_its_limit_is_still_recorded(
    tmp_path, monkeypatch
):
    """Harbor cancels `start` at the build limit; the containers are read first."""
    env = environment(tmp_path)
    started = asyncio.Event()

    async def start(_self, force_build):
        """A service that never becomes healthy."""
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(DockerEnvironment, "start", start)
    compose(
        monkeypatch,
        env,
        {
            "ps": ExecResult(stdout=PS, return_code=0),
            "logs": ExecResult(stdout=LOGS, return_code=0),
        },
    )

    running = asyncio.create_task(env.start(False))
    await started.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert [c["service"] for c in report(env)["containers"]][-1] == "observer"


@pytest.mark.parametrize(
    ("failure", "kept"),
    [
        (
            RuntimeError(f"Docker compose command failed.\n{LOGS}"),
            [
                "Docker compose command failed.",
                *(f"log line {n}" for n in range(40)),
            ],
        ),
        (asyncio.CancelledError(), ["CancelledError"]),
    ],
    ids=["build-failed", "cut-off"],
)
async def test_a_start_that_fails_before_any_container_keeps_its_whole_error(
    tmp_path, monkeypatch, failure, kept
):
    """A build or early Compose failure leaves nothing for `ps` to list."""
    env = environment(tmp_path)

    async def start(_self, force_build):
        """Fail before any container is made."""
        raise failure

    monkeypatch.setattr(DockerEnvironment, "start", start)
    compose(monkeypatch, env, {"ps": ExecResult(stdout="", return_code=0)})

    with pytest.raises(type(failure)):
        await env.start(False)

    read = read_start_report(tmp_path / "trial", tmp_path / "trial")

    assert read is not None
    [row] = read["containers"]
    assert (row["service"], row["state"]) == ("environment", "did not start")
    assert (row["up"], row["grader"], row["log"]) == (False, False, kept)


@pytest.mark.parametrize("fails", ["inspect", "builder", "build"])
async def test_a_source_image_that_does_not_build_is_a_start_that_failed(
    tmp_path, monkeypatch, fails
):
    """A task with image recipes builds before Harbor's start, which never runs."""
    env = environment(tmp_path, kind=source_environment.SourceDockerEnvironment)
    failure = RuntimeError(f"building\n{fails}: RUN false: exit 1")
    sources = SimpleNamespace(ordered=lambda _role: ["recipe"], image_services={})
    builder = SimpleNamespace(build=AsyncMock(), close=AsyncMock())
    steps = {
        "inspect": AsyncMock(return_value=sources),
        "builder": AsyncMock(return_value=builder),
        "build": builder.build,
    }
    steps[fails].side_effect = failure
    monkeypatch.setattr(
        source_environment,
        "inspect_image_sources",
        lambda _root: asyncio.run(steps["inspect"]()),
    )
    monkeypatch.setattr(source_environment, "make_task_image_builder", steps["builder"])
    monkeypatch.setattr(DockerEnvironment, "stop", AsyncMock())

    with pytest.raises(RuntimeError) as raised:
        await env.start(False)

    assert raised.value is failure
    read = read_start_report(tmp_path / "trial", tmp_path / "trial")
    assert read is not None
    [row] = read["containers"]
    assert (row["service"], row["state"], row["up"]) == (
        "environment",
        "did not start",
        False,
    )
    assert row["log"] == ["building", f"{fails}: RUN false: exit 1"]


@pytest.mark.parametrize(
    "kind", [GuardedDockerEnvironment, source_environment.SourceDockerEnvironment]
)
async def test_a_refused_compose_file_is_a_start_that_failed(tmp_path, kind):
    """Our own check refuses the task's Compose file before anything is built."""
    env = environment(tmp_path, kind=kind)
    (env.environment_dir / "docker-compose.yaml").write_text(
        "services:\n  main:\n    network_mode: host\n"
    )

    with pytest.raises(ValueError) as raised:
        await env.start(False)

    [row] = report(env)["containers"]
    assert row["state"] == "did not start"
    assert row["log"] == str(raised.value).splitlines()


@pytest.mark.parametrize("works", [False, True], ids=["failed", "working"])
async def test_a_log_that_cannot_be_read_keeps_every_service(
    tmp_path, monkeypatch, works
):
    """A `logs` call past its time limit raises, also with `check=False`."""
    env = environment(tmp_path)
    down = "\n".join(
        json.dumps({"Service": name, "State": "exited", "ExitCode": 3})
        for name in ("observer", "world")
    )

    async def start(_self, force_build):
        """Start, or fail as `compose up --wait` does."""
        if not works:
            raise RuntimeError("container observer exited (3)")

    async def run(command, check=True, timeout_sec=None, **_kwargs):
        """Two services down; the first one's `logs` runs out of time."""
        if command[0] == "ps":
            return ExecResult(stdout=down, return_code=0)
        if command[-1] == "observer":
            raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
        return ExecResult(stdout="no licence file\n", return_code=0)

    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(env, "_run_docker_compose_command", run)

    if works:
        await env.start(False)
    else:
        with pytest.raises(RuntimeError, match="exited"):
            await env.start(False)

    read = read_start_report(tmp_path / "trial", tmp_path / "trial")

    assert read is not None
    assert [(row["service"], row["log"]) for row in read["containers"]] == [
        ("observer", []),
        ("world", ["no licence file"]),
    ]


async def test_a_record_that_fails_leaves_the_start_as_it_was(tmp_path, monkeypatch):
    """Recording is diagnostics: a broken `ps` never fails a start that worked."""
    env = environment(tmp_path)

    async def start(_self, force_build):
        """A start that works."""

    async def broken(*_args, **_kwargs):
        """Docker cannot be asked."""
        raise RuntimeError("docker is gone")

    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(env, "_run_docker_compose_command", broken)

    await env.start(False)

    assert not list(env.trial_paths.trial_dir.glob(".ge-start-*"))


@pytest.mark.parametrize(
    ("answer", "raised"),
    [(1, HealthcheckError), (TIMED_OUT, RuntimeError)],
    ids=["failed", "ended-by-its-time-limit"],
)
async def test_a_startup_step_that_fails_keeps_its_whole_output(
    tmp_path, monkeypatch, answer, raised
):
    """Harbor drops the step's output, and a timed-out command returns none at all."""
    env = environment(tmp_path)
    compose(monkeypatch, env, {"exec": ExecResult(stdout=LOGS, return_code=answer)})
    step = HealthcheckConfig(
        command="sh /start-up.sh", retries=1, interval_sec=0, start_period_sec=0
    )

    with pytest.raises(raised):
        await env.run_healthcheck(step)

    startup = report(env)["startup"]
    assert startup["passed"] is False
    assert startup["log"] == [f"log line {n}" for n in range(40)]
    assert startup["error"]


async def test_a_startup_step_that_passes_is_recorded_without_output(
    tmp_path, monkeypatch
):
    """A step that passed says so and keeps no lines."""
    env = environment(tmp_path)
    compose(monkeypatch, env, {"exec": ExecResult(stdout=LOGS, return_code=0)})

    await env.run_healthcheck(HealthcheckConfig(command="true"))

    assert report(env)["startup"] == {"passed": True, "error": None, "log": []}


COLLECT = """
[[verifier.collect]]
service = "observer"
command = "sh /collect.sh"
"""


@pytest.mark.parametrize("part", ["startup", "collectors"])
async def test_a_cancelled_command_is_recorded_with_a_reason(
    tmp_path, monkeypatch, part
):
    """A cancel carries no message; the record names it instead of leaving it blank."""
    env = environment(tmp_path, COLLECT)

    async def cancelled(*_args, **_kwargs):
        """The run is cancelled while the command runs."""
        raise asyncio.CancelledError

    monkeypatch.setattr(env, "_run_docker_compose_command", cancelled)

    with pytest.raises(asyncio.CancelledError):
        if part == "startup":
            await env.run_healthcheck(HealthcheckConfig(command="true"))
        else:
            await env.service_exec("sh /collect.sh", service="observer")

    assert (env.trial_paths.trial_dir / ".ge-start-trial__env.json").exists()
    recorded = report(env)[part]
    assert (recorded if part == "startup" else recorded[0])["error"] == "CancelledError"


async def test_a_declared_collector_keeps_its_exit_and_message(tmp_path, monkeypatch):
    """Harbor only warns on a failed collector; a command that is none is not kept."""
    env = environment(tmp_path, COLLECT)
    message = ExecResult(stdout=f"Missing x\n{LOGS}", return_code=3)
    compose(monkeypatch, env, {"exec": message})

    await env.service_exec("ls /", service="observer")
    result = await env.service_exec("sh /collect.sh", service="observer")

    assert result is message
    assert report(env)["collectors"] == [
        {
            "service": "observer",
            "command": "sh /collect.sh",
            "exit_code": 3,
            "error": None,
            "log": ["Missing x", *(f"log line {n}" for n in range(40))],
        }
    ]


@pytest.mark.parametrize("indent", [None, 1], ids=["one-line", "many-lines"])
@pytest.mark.parametrize("part", ["container", "failed-start", "startup", "collector"])
async def test_a_judge_login_a_container_prints_is_masked_in_the_record(
    tmp_path, monkeypatch, part, indent
):
    """Harbor's scrub compares raw text, so a JSON login escaped in the record or split
    over its lines would stay; the rest of the output is kept."""
    login = json.dumps({"tokens": {"refresh_token": "made-up-token"}}, indent=indent)
    channel = tmp_path / "service-channel.json"
    channel.write_text(
        json.dumps(
            {"env": {"CODEX_AUTH_JSON": login, "OPENAI_API_KEY": "1"}, "unset": []}
        )
    )
    channel.chmod(0o600)
    monkeypatch.setenv(SERVICE_CHANNEL_PATH_ENV, str(channel))
    env = environment(tmp_path, COLLECT)
    printed = f"line 1\n{login}\nline 3"
    failed = ExecResult(stdout=printed, return_code=1)
    listed = "" if part == "failed-start" else PS
    answers = {
        "ps": ExecResult(stdout=listed, return_code=0),
        "logs": failed,
        "exec": failed,
    }
    compose(monkeypatch, env, answers)
    start = AsyncMock(side_effect=RuntimeError(printed))
    monkeypatch.setattr(DockerEnvironment, "start", start)

    if part == "startup":
        step = HealthcheckConfig(
            command="true", retries=1, interval_sec=0, start_period_sec=0
        )
        with pytest.raises(HealthcheckError):
            await env.run_healthcheck(step)
        log = report(env)["startup"]["log"]
    elif part == "collector":
        await env.service_exec("sh /collect.sh", service="observer")
        log = report(env)["collectors"][0]["log"]
    else:
        with pytest.raises(RuntimeError):
            await env.start(False)
        log = report(env)["containers"][-1]["log"]

    # "1" is a flag to Harbor's scrub, not a secret.
    assert log == ["line 1", "[REDACTED]", "line 3"]


@pytest.mark.parametrize("part", ["startup", "collectors"])
async def test_a_judge_login_in_a_commands_error_is_masked_in_the_record(
    tmp_path, monkeypatch, part
):
    """Docker's error repeats what the command printed."""
    login = json.dumps({"tokens": {"refresh_token": "made-up-token"}})
    channel = tmp_path / "service-channel.json"
    channel.write_text(json.dumps({"env": {"CODEX_AUTH_JSON": login}, "unset": []}))
    channel.chmod(0o600)
    monkeypatch.setenv(SERVICE_CHANNEL_PATH_ENV, str(channel))
    env = environment(tmp_path, COLLECT)
    ran = AsyncMock(side_effect=RuntimeError(f"failed: {login}"))
    monkeypatch.setattr(env, "_run_docker_compose_command", ran)

    with pytest.raises(RuntimeError):
        if part == "startup":
            await env.run_healthcheck(HealthcheckConfig(command="true", retries=1))
        else:
            await env.service_exec("sh /collect.sh", service="observer")

    recorded = report(env)[part]
    entry = recorded if part == "startup" else recorded[0]
    assert entry["error"] == "failed: [REDACTED]"


async def test_a_grader_built_from_the_same_folder_leaves_the_tasks_record(
    tmp_path, monkeypatch
):
    """A separate verifier with no `tests` Dockerfile runs in the task's own environment
    folder and trial folder; each instance keeps its own record."""
    grader_id = Trial._separate_verifier_session_id(
        SimpleNamespace(config=SimpleNamespace(trial_name="trial")), "trial"
    )

    async def start(_self, force_build):
        """A start that works."""

    monkeypatch.setattr(DockerEnvironment, "start", start)
    for session_id, service in (("trial__env", "world"), (grader_id, "main")):
        env = environment(tmp_path, session_id=session_id)
        row = json.dumps({"Service": service, "State": "running"})
        compose(monkeypatch, env, {"ps": ExecResult(stdout=row, return_code=0)})
        await env.start(False)
    compose(monkeypatch, env, {"exec": ExecResult(stdout="grader\n", return_code=0)})
    await env.run_healthcheck(HealthcheckConfig(command="true"))

    read = read_start_report(tmp_path / "trial", tmp_path / "trial")

    assert read is not None
    assert [(row["service"], row["grader"]) for row in read["containers"]] == [
        ("world", False),
        ("main", True),
    ]
    assert read["startup"] is None


@pytest.mark.parametrize(
    ("status", "missing"),
    [
        ("absent", ["/logs/artifacts/state.json"]),
        ("failed", ["/logs/artifacts", "/logs/artifacts/state.json"]),
    ],
)
def test_harbors_own_folder_is_listed_only_when_copying_it_failed(
    tmp_path, status, missing
):
    """Every manifest has a row for `/logs/artifacts`, declared or not; a start that
    failed never makes that folder."""
    (tmp_path / "artifacts").mkdir()
    (tmp_path / f".ge-start-{tmp_path.name}__env.json").write_text("{}")
    rows = [
        {"source": "/logs/artifacts", "status": status, "service": None},
        {"source": "/logs/artifacts/state.json", "status": "absent", "service": None},
    ]
    (tmp_path / "artifacts" / "manifest.json").write_text(json.dumps(rows))

    read = read_start_report(tmp_path, tmp_path)

    assert read is not None
    assert read["missing_files"] == missing


def test_a_copy_is_missing_only_when_its_latest_row_says_so(tmp_path):
    """Harbor appends a row per attempt, and judges each destination by its last."""
    (tmp_path / "artifacts").mkdir()
    (tmp_path / f".ge-start-{tmp_path.name}__env.json").write_text("{}")
    rows = [
        {"source": "/app/retried", "destination": "a", "status": "failed"},
        {"source": "/app/retried", "destination": "a", "status": "ok"},
        {"source": "/app/lost", "destination": "b", "status": "ok"},
        {"source": "/app/lost", "destination": "b", "status": "failed"},
        {"source": "/app/half", "destination": "c", "status": "failed"},
        {"source": "/app/half", "destination": "d", "status": "ok"},
        {"source": "/app/main", "destination": "e", "status": "ok"},
        # Harbor keeps the first artifact at a destination and skips the next.
        {"source": "/app/world", "destination": "e", "status": "skipped"},
    ]
    (tmp_path / "artifacts" / "manifest.json").write_text(json.dumps(rows))

    read = read_start_report(tmp_path, tmp_path)

    assert read is not None
    assert read["missing_files"] == ["/app/lost", "/app/half", "/app/world"]


def test_a_report_file_of_the_wrong_shapes_is_read_without_raising(tmp_path):
    """An uploaded run's folder goes through the same reader, so its file can hold
    anything."""
    part = {"containers": [1, {"service": "world"}], "collectors": 5, "startup": "up"}
    (tmp_path / f".ge-start-{tmp_path.name}__env.json").write_text(json.dumps(part))

    read = read_start_report(tmp_path, tmp_path)

    assert read is not None
    assert read["containers"] == [{"service": "world", "grader": False}]
    assert (read["collectors"], read["startup"]) == ([], None)


#: A 2026-12-24 start's folder, then a GCP Batch run's two in their shape: a front
#: cut at 32 characters, mixed case, and another ending on the grading machine.
TRIAL = "sta1574dry-separate-grader__syzrfXN"
AGENT = "sha256-0123456789abcdef012345678__H9aBcDe"
GRADING = "sha256-0123456789abcdef012345678__6xYzWvU"
#: A folder name with characters a glob or a shell would read.
ODD = "Fix.The [v2] Build, then*?__AbC1234"
VERIFIER = f"{TRIAL}__verifier__trial"


@pytest.mark.parametrize(
    ("folders", "graders"),
    [
        pytest.param([(TRIAL, [f"{TRIAL}__env"])], [False], id="one-machine-shared"),
        pytest.param(
            [(TRIAL, [f"{TRIAL}__env", VERIFIER])],
            [False, True],
            id="one-machine-separate",
        ),
        pytest.param(
            [(AGENT, [f"{AGENT}__env"]), (GRADING, [f"{GRADING}__env"])],
            [False, True],
            id="two-machines-shared",
        ),
        pytest.param(
            [(AGENT, [f"{AGENT}__env"]), (GRADING, [f"{GRADING}__verifier__trial"])],
            [False, True],
            id="two-machines-separate",
        ),
        pytest.param([(ODD, [f"{ODD}__env"])], [False], id="odd-folder-name"),
        pytest.param([(TRIAL, [VERIFIER])], None, id="one-machine-own-missing"),
        pytest.param(
            [(AGENT, []), (GRADING, [f"{GRADING}__env"])],
            None,
            id="two-machines-own-missing",
        ),
    ],
)
def test_only_the_tasks_own_record_is_not_a_graders(tmp_path, folders, graders):
    """Each lane and grader place: the first folder is the agent machine's, and with
    no record of the task's own there is none to show."""
    paths = []
    for name, sessions in folders:
        paths.append(tmp_path / name)
        paths[-1].mkdir()
        for session in sessions:
            part = {"containers": [{"service": "world"}]}
            (paths[-1] / f".ge-start-{session}.json").write_text(json.dumps(part))

    read = read_start_report(paths[0], paths[-1])

    assert (read and [row["grader"] for row in read["containers"]]) == graders
