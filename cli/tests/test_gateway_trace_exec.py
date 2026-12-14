"""`se trace env`, `se trace exec` and `se trace trial` over the stored SE key."""

from __future__ import annotations

import json
import re
import signal
import subprocess
from pathlib import Path

import httpx
import pytest
from test_gateway_trace import PREFIX, _paths, _Script, _sse
from test_push import KEY, login, mock_platform  # noqa: F401
from typer.testing import CliRunner

from ge_cli import _gateway_trace
from ge_cli.main import app
from ge_core.models.saved_key_routes import URL_REASONING_LEVELS

runner = CliRunner()
pytestmark = pytest.mark.usefixtures("login")
SECRET = KEY.split(".", 1)[1]
GATEWAY = "https://gw.test"
PLACEHOLDER = "<your SE key>"
ROOT = Path(__file__).resolve().parents[2]
ANTHROPIC = {
    "ANTHROPIC_BASE_URL": f"{GATEWAY}/k/my_anthropic",
    "ANTHROPIC_AUTH_TOKEN": PLACEHOLDER,
}
OPENAI = {
    "OPENAI_API_KEY": PLACEHOLDER,
    "OPENAI_BASE_URL": f"{GATEWAY}/k/my_openai/v1",
}


def _credential(label: str, env: dict | None, **over: object) -> dict:
    """One `GET /settings/credentials` row, as the platform writes it."""
    row: dict[str, object] = {
        "credential_id": "5b0f2c1e-0000-4000-8000-000000000001",
        "provider": "anthropic",
        "kind": "api_key",
        "label": label,
        "health": "valid" if env else "revoked",
        "usable": env is not None,
        "unusable_reason": None,
        "revoked_at": None,
        "gateway_env": env,
    }
    row.update(over)
    return row


def _credentials(*rows: dict) -> httpx.Response:
    """The credentials list holding *rows*."""
    return httpx.Response(200, json=list(rows))


def _recording(on: bool) -> httpx.Response:
    """The recording switch's answer."""
    return httpx.Response(200, json={"record": on})


def _frame(event: str, data: dict, *, event_id: int | None = None) -> str:
    """One SSE frame as the trial stream writes it."""
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data)}\n\n"


def _step(step_id: int, message: str = "hi", **over: object) -> str:
    """A `step` frame carrying an ATIF step."""
    step = {"step_id": step_id, "source": "agent", "message": message}
    step.update(over)
    return _frame("step", step, event_id=step_id)


def _env(monkeypatch, *answers) -> _Script:
    """Answer the platform with *answers*, in order."""
    script = _Script(list(answers))
    mock_platform(monkeypatch, script)
    return script


def _run(monkeypatch, returncode: int = 0) -> list[dict]:
    """Replace the child process; the returned list gets each call's command and env."""
    calls: list[dict] = []

    def fake(command, env=None, **_extra):
        """Record the call and finish with *returncode*."""
        calls.append({"command": list(command), "env": env})
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(_gateway_trace.subprocess, "run", fake)
    return calls


def _shown(result) -> str:
    """Everything the command printed on either stream."""
    return result.stdout + result.stderr


def test_env_prints_the_placeholder_and_never_the_key(monkeypatch) -> None:
    """The export lines carry the placeholder, so scrollback never holds the key."""
    script = _env(monkeypatch, _credentials(_credential("my_anthropic", ANTHROPIC)))

    result = runner.invoke(app, ["trace", "env", "--saved-key", "my_anthropic"])

    assert result.exit_code == 0, _shown(result)
    assert f"export ANTHROPIC_BASE_URL={GATEWAY}/k/my_anthropic\n" in result.stdout
    assert f"export ANTHROPIC_AUTH_TOKEN='{PLACEHOLDER}'\n" in result.stdout
    assert SECRET not in _shown(result)
    assert script.seen[0].url.params["include_revoked"] == "true"


def test_env_reveal_key_prints_the_stored_key(monkeypatch) -> None:
    """`--reveal-key` is the only way the key reaches stdout."""
    _env(monkeypatch, _credentials(_credential("my_anthropic", ANTHROPIC)))

    result = runner.invoke(
        app, ["trace", "env", "--saved-key", "my_anthropic", "--reveal-key"]
    )

    assert f"export ANTHROPIC_AUTH_TOKEN={KEY}\n" in result.stdout
    assert PLACEHOLDER not in result.stdout


@pytest.mark.parametrize(
    ("flags", "name", "env", "variable", "expected"),
    [
        (
            ["--model", "gpt-6.1", "--effort", "high"],
            "my_openai",
            OPENAI,
            "OPENAI_BASE_URL",
            f"{GATEWAY}/k/my_openai/gpt-6.1/high/v1",
        ),
        (
            ["--effort", "high"],
            "my_openai",
            OPENAI,
            "OPENAI_BASE_URL",
            f"{GATEWAY}/k/my_openai/high/v1",
        ),
        (
            ["--model", "deepseek/deepseek-v4:free"],
            "my_openai",
            OPENAI,
            "OPENAI_BASE_URL",
            f"{GATEWAY}/k/my_openai/deepseek/deepseek-v4:free/v1",
        ),
        (
            ["--model", "claude-x", "--effort", "low"],
            "my_anthropic",
            ANTHROPIC,
            "ANTHROPIC_BASE_URL",
            f"{GATEWAY}/k/my_anthropic/claude-x/low",
        ),
    ],
)
def test_env_names_the_model_and_effort_before_the_route(
    monkeypatch,
    flags,
    name,
    env,
    variable,
    expected,
) -> None:
    """The model and level follow `/k/<name>`, so they land before a trailing `/v1`."""
    _env(monkeypatch, _credentials(_credential(name, env)))

    result = runner.invoke(app, ["trace", "env", "--saved-key", name, *flags])

    assert f"export {variable}={expected}\n" in result.stdout


def test_env_edits_only_the_whole_name_segment(monkeypatch) -> None:
    """A longer saved key's URL in the same lines is not this key's route."""
    env = {**OPENAI, "OTHER_URL": f"{GATEWAY}/k/my_openai_two/v1"}
    _env(monkeypatch, _credentials(_credential("my_openai", env)))

    result = runner.invoke(
        app, ["trace", "env", "--saved-key", "my_openai", "--effort", "low"]
    )

    assert f"export OPENAI_BASE_URL={GATEWAY}/k/my_openai/low/v1\n" in result.stdout
    assert f"export OTHER_URL={GATEWAY}/k/my_openai_two/v1\n" in result.stdout


@pytest.mark.parametrize(
    "flags",
    [
        ["--effort", "extreme"],
        ["--model", "a b"],
        ["--model", "a//b"],
        ["--model", "gpt-6.1/high"],
        ["--model", ""],
    ],
)
def test_env_refuses_a_route_the_gateway_would_not_parse(
    monkeypatch,
    flags,
) -> None:
    """A bad level, or a model ending in a level word, is refused before any request."""
    script = _env(monkeypatch)

    result = runner.invoke(app, ["trace", "env", "--saved-key", "my_openai", *flags])

    assert result.exit_code == 2
    assert script.seen == []


def test_env_session_adds_the_header_hint_as_a_shell_comment(monkeypatch) -> None:
    """`eval` still works: the `Session-Id` hint is a comment line, not a command."""
    _env(monkeypatch, _credentials(_credential("my_anthropic", ANTHROPIC)))

    result = runner.invoke(
        app, ["trace", "env", "--saved-key", "my_anthropic", "--session", "run-7"]
    )

    hints = [line for line in result.stdout.splitlines() if "Session-Id: run-7" in line]
    assert len(hints) == 1
    assert hints[0].startswith("#")
    assert "X-Session-Id" not in result.stdout


def test_env_prefers_the_live_row_over_a_revoked_one_of_the_same_name(
    monkeypatch,
) -> None:
    """A rotated saved key keeps its name; a revoked row must not hide the live one."""
    revoked = _credential(
        "my_anthropic",
        None,
        unusable_reason="was revoked",
        revoked_at="2026-12-01T00:00:00Z",
    )
    _env(
        monkeypatch,
        _credentials(revoked, _credential("my_anthropic", ANTHROPIC)),
    )

    result = runner.invoke(app, ["trace", "env", "--saved-key", "my_anthropic"])

    assert result.exit_code == 0, _shown(result)


@pytest.mark.parametrize(
    ("rows", "words"),
    [
        ([_credential("other", ANTHROPIC)], "no saved key named 'my_anthropic'"),
        (
            [
                _credential(
                    "my_anthropic",
                    None,
                    unusable_reason="credential 'my_anthropic' was revoked at 12-01",
                    revoked_at="2026-12-01T00:00:00Z",
                )
            ],
            "was revoked at 12-01",
        ),
        (
            [_credential("my_anthropic", None, usable=True, health="valid")],
            "has no gateway route",
        ),
    ],
)
def test_env_and_exec_refuse_a_key_with_no_gateway_route(
    monkeypatch,
    rows,
    words,
) -> None:
    """Missing, revoked and unservable keys are refused, saying why."""
    calls = _run(monkeypatch)
    for command in (["env"], ["exec"]):
        _env(monkeypatch, _credentials(*rows))
        args = ["trace", *command, "--saved-key", "my_anthropic"]
        result = runner.invoke(
            app, [*args, *(["--", "true"] if command == ["exec"] else [])]
        )

        assert result.exit_code == 2, _shown(result)
        assert words in result.stderr
    assert calls == []


def test_exec_injects_the_key_into_the_child_only(monkeypatch) -> None:
    """The child gets the real key and the route; neither stream shows the key."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )
    calls = _run(monkeypatch, returncode=0)
    monkeypatch.setenv("KEEP_ME", "kept")

    result = runner.invoke(
        app,
        ["trace", "exec", "--saved-key", "my_anthropic", "--", "python3", "-c", "x"],
    )

    assert result.exit_code == 0, _shown(result)
    assert calls[0]["command"] == ["python3", "-c", "x"]
    assert calls[0]["env"]["ANTHROPIC_AUTH_TOKEN"] == KEY
    assert calls[0]["env"]["ANTHROPIC_BASE_URL"] == f"{GATEWAY}/k/my_anthropic"
    assert calls[0]["env"]["KEEP_ME"] == "kept"
    assert SECRET not in _shown(result)


def test_exec_leaves_the_childs_options_alone_when_the_separator_is_left_out(
    monkeypatch,
) -> None:
    """Everything from the command on is the command's, so `--model` is not `se`'s."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )
    calls = _run(monkeypatch)

    result = runner.invoke(
        app,
        ["trace", "exec", "--saved-key", "my_anthropic", "codex", "--model", "x", "-p"],
    )

    assert result.exit_code == 0, _shown(result)
    assert calls[0]["command"] == ["codex", "--model", "x", "-p"]
    assert calls[0]["env"]["ANTHROPIC_BASE_URL"] == f"{GATEWAY}/k/my_anthropic"


def test_exec_options_before_the_command_are_still_the_routes(monkeypatch) -> None:
    """Only what follows the command is the command's; the route flags come first."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )
    calls = _run(monkeypatch)

    runner.invoke(
        app,
        ["trace", "exec", "--saved-key", "my_anthropic", "--model", "m1", "claude"],
    )

    assert calls[0]["command"] == ["claude"]
    assert calls[0]["env"]["ANTHROPIC_BASE_URL"] == f"{GATEWAY}/k/my_anthropic/m1"


def test_exec_passes_the_childs_own_flags_through(monkeypatch) -> None:
    """Flags after `--` belong to the child, even ones `se` has itself."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )
    calls = _run(monkeypatch)

    runner.invoke(
        app,
        [
            "trace",
            "exec",
            "--saved-key",
            "my_anthropic",
            "--",
            "claude",
            "--model",
            "x",
            "--json",
            "-p",
        ],
    )

    assert calls[0]["command"] == ["claude", "--model", "x", "--json", "-p"]


@pytest.mark.parametrize(("code", "exit_code"), [(0, 0), (7, 7), (-15, 143)])
def test_exec_exits_with_the_childs_status(monkeypatch, code, exit_code) -> None:
    """A signal death is reported the way a shell does, as 128 plus the signal."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )
    _run(monkeypatch, returncode=code)

    result = runner.invoke(
        app, ["trace", "exec", "--saved-key", "my_anthropic", "--", "true"]
    )

    assert result.exit_code == exit_code


def test_exec_warns_on_stderr_when_recording_is_off(monkeypatch) -> None:
    """Calls would go unrecorded, so say so before running the child."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(False),
    )
    calls = _run(monkeypatch)

    result = runner.invoke(
        app, ["trace", "exec", "--saved-key", "my_anthropic", "--", "true"]
    )

    assert "Recording is currently off" in result.stderr
    assert "Recording is currently off" not in result.stdout
    assert len(calls) == 1


def test_exec_session_prints_the_header_hint_on_stderr(monkeypatch) -> None:
    """An env variable cannot set a header, so the child is told to send it."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )
    _run(monkeypatch)

    result = runner.invoke(
        app,
        [
            "trace",
            "exec",
            "--saved-key",
            "my_anthropic",
            "--session",
            "run-7",
            "--",
            "true",
        ],
    )

    assert "Session-Id: run-7" in result.stderr
    assert "Session-Id" not in result.stdout


def test_exec_refuses_an_empty_command_before_asking_the_platform(monkeypatch) -> None:
    """Nothing to run is the caller's mistake, not worth a request."""
    script = _env(monkeypatch)

    result = runner.invoke(app, ["trace", "exec", "--saved-key", "my_anthropic"])

    assert result.exit_code == 2
    assert "command" in result.stderr
    assert script.seen == []


def test_exec_leaves_ctrl_c_to_the_child_and_restores_it() -> None:
    """The parent must outlive the child's own Ctrl-C handling, and a handler is used
    because an ignored signal would stay ignored in the child."""
    before = signal.getsignal(signal.SIGINT)
    during: list = []

    def fake(command, env=None, **_extra):
        """Note the parent's SIGINT disposition while the child runs."""
        during.append(signal.getsignal(signal.SIGINT))
        return subprocess.CompletedProcess(command, 0)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_gateway_trace.subprocess, "run", fake)
        _gateway_trace.run_child(["tool"], {})

    assert callable(during[0])
    assert during[0] not in (signal.SIG_DFL, signal.SIG_IGN, signal.default_int_handler)
    assert signal.getsignal(signal.SIGINT) is before


def test_exec_restores_ctrl_c_when_the_command_is_missing() -> None:
    """A refused launch must not leave the parent deaf to Ctrl-C."""
    before = signal.getsignal(signal.SIGINT)

    def missing(command, **_extra):
        """Fail the way the OS does for an unknown executable."""
        raise FileNotFoundError(command[0])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_gateway_trace.subprocess, "run", missing)
        with pytest.raises(_gateway_trace.TraceRefused):
            _gateway_trace.run_child(["no-such-tool"], {})

    assert signal.getsignal(signal.SIGINT) is before


def test_exec_names_a_command_that_is_not_installed(monkeypatch) -> None:
    """A missing executable is a refusal naming it, not a traceback."""
    _env(
        monkeypatch,
        _credentials(_credential("my_anthropic", ANTHROPIC)),
        _recording(True),
    )

    def missing(command, **_extra):
        """Fail the way the OS does for an unknown executable."""
        raise FileNotFoundError(command[0])

    monkeypatch.setattr(_gateway_trace.subprocess, "run", missing)

    result = runner.invoke(
        app, ["trace", "exec", "--saved-key", "my_anthropic", "--", "no-such-tool"]
    )

    assert result.exit_code == 2
    assert "no-such-tool" in result.stderr
    assert SECRET not in _shown(result)


def _trial(monkeypatch, *answers) -> tuple[_Script, list[float]]:
    """Answer the trial stream with *answers*; the list gets each reconnect wait."""
    waits: list[float] = []
    monkeypatch.setattr(_gateway_trace.time, "sleep", waits.append)
    return _env(monkeypatch, *answers), waits


def test_trial_prints_steps_and_exits_zero_on_complete(monkeypatch) -> None:
    """Each step prints as it arrives; the final document is not dumped."""
    script, waits = _trial(
        monkeypatch,
        _sse(
            _step(1, "hello", tool_calls=[{"function_name": "bash"}]),
            _frame("state", {"state": "running", "last_step_id": 1}),
            _frame(
                "complete",
                {"state": "complete", "trial_id": "t-1", "trajectory": {"big": "DOC"}},
            ),
        ),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 0, _shown(result)
    assert "step 1 agent: hello" in result.stdout
    assert "tool: bash" in result.stdout
    assert "running" in result.stdout
    assert "DOC" not in result.stdout
    assert _paths(script) == ["/trials/t-1/stream"]
    assert "last-event-id" not in script.seen[0].headers
    assert script.seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert waits == []


def test_trial_json_prints_every_event_as_one_line(monkeypatch) -> None:
    """NDJSON keeps the whole closing document for a script to read."""
    _trial(
        monkeypatch,
        _sse(
            _step(1),
            _frame("complete", {"state": "complete", "trajectory": {"big": "DOC"}}),
        ),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1", "--json"])

    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert [line["event"] for line in lines] == ["step", "complete"]
    assert lines[0]["data"]["step_id"] == 1
    assert lines[1]["data"]["trajectory"] == {"big": "DOC"}


def test_trial_resumes_after_a_dropped_stream(monkeypatch) -> None:
    """A body that ends with no closing event reconnects past the last step shown."""
    script, waits = _trial(
        monkeypatch,
        _sse(_step(1, "one"), _step(2, "two")),
        _sse(_step(3, "three"), _frame("complete", {"state": "complete"})),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 0, _shown(result)
    assert [line for line in result.stdout.splitlines() if line.startswith("step")] == [
        "step 1 agent: one",
        "step 2 agent: two",
        "step 3 agent: three",
    ]
    assert "last-event-id" not in script.seen[0].headers
    assert script.seen[1].headers["last-event-id"] == "2"
    assert waits == [_gateway_trace._BACKOFF_START]


def test_trial_starts_over_after_a_reset(monkeypatch) -> None:
    """A retried trial restarts at step 1, so the old cursor is not sent again."""
    script, _waits = _trial(
        monkeypatch,
        _sse(_step(1), _step(2), _frame("reset", {"reason": "execution_restarted"})),
        _sse(_frame("complete", {"state": "complete"})),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 0, _shown(result)
    assert "execution_restarted" in result.stdout
    assert "last-event-id" not in script.seen[1].headers


def test_trial_waits_longer_after_each_transient_refusal(monkeypatch) -> None:
    """A `503` while the platform reconnects is retried, doubling the wait."""
    script, waits = _trial(
        monkeypatch,
        httpx.Response(503),
        httpx.Response(503),
        _sse(_frame("complete", {"state": "complete"})),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 0, _shown(result)
    assert waits == [_gateway_trace._BACKOFF_START, _gateway_trace._BACKOFF_START * 2]
    assert len(script.seen) == 3


def test_trial_keeps_backing_off_while_a_stream_closes_with_no_new_step(
    monkeypatch,
) -> None:
    """A state frame is not progress: only a step resets the wait."""
    state = _frame("state", {"state": "running"})
    script, waits = _trial(
        monkeypatch,
        _sse(state),
        _sse(state),
        _sse(_step(1)),
        _sse(_frame("complete", {"state": "complete"})),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 0, _shown(result)
    start = _gateway_trace._BACKOFF_START
    assert waits == [start, start * 2, start]
    assert len(script.seen) == 4


def test_trial_does_not_time_out_a_quiet_stream(monkeypatch) -> None:
    """The trial stream has no heartbeat, so silence is not a dead connection."""
    script, _waits = _trial(
        monkeypatch, _sse(_frame("complete", {"state": "complete"}))
    )

    runner.invoke(app, ["trace", "trial", "t-1"])

    timeout = script.seen[0].extensions["timeout"]
    assert timeout["read"] is None
    assert timeout["connect"] is not None


@pytest.mark.parametrize("event", ["failed", "cancelled", "unsupported"])
def test_trial_exits_one_when_the_trial_did_not_finish(monkeypatch, event) -> None:
    """Anything but `complete` ends the command with 1, saying why."""
    _trial(
        monkeypatch,
        _sse(_frame(event, {"state": event, "detail": "the reason given"})),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 1
    assert "the reason given" in result.stdout


def test_trial_shows_degraded_and_keeps_listening(monkeypatch) -> None:
    """A stalled preview is a notice, not the end of the stream."""
    _trial(
        monkeypatch,
        _sse(
            _frame("degraded", {"state": "degraded", "detail": "preview is stalled"}),
            _frame("complete", {"state": "complete"}),
        ),
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 0
    assert "preview is stalled" in result.stdout


def test_trial_refuses_an_unknown_trial_without_retrying(monkeypatch) -> None:
    """A `404` is the id, so reconnecting cannot help."""
    script, waits = _trial(
        monkeypatch, httpx.Response(404, json={"detail": "no trial t-1"})
    )

    result = runner.invoke(app, ["trace", "trial", "t-1"])

    assert result.exit_code == 2
    assert "no trial t-1" in result.stderr
    assert len(script.seen) == 1
    assert waits == []


def test_trial_encodes_the_id_as_one_path_segment(monkeypatch) -> None:
    """An id with a slash cannot reach another route."""
    script, _waits = _trial(
        monkeypatch, _sse(_frame("complete", {"state": "complete"}))
    )

    runner.invoke(app, ["trace", "trial", "a/b"])

    assert script.seen[0].url.raw_path.startswith(
        f"{PREFIX}/trials/a%2Fb/stream".encode()
    )


def test_reasoning_levels_are_the_platforms() -> None:
    """The standalone copy of the levels cannot drift from ge-core's."""
    assert _gateway_trace.REASONING_LEVELS == URL_REASONING_LEVELS


def test_key_placeholder_and_model_segment_match_their_owners() -> None:
    """Both are copied because `ge-cli` cannot import the API or the gateway."""
    vault = (
        ROOT / "services/api/src/ge_api/services/credential_vault_options.py"
    ).read_text()
    runtime = (
        ROOT / "services/gateway-runtime/src/ge_gateway_runtime/main.py"
    ).read_text()
    placeholder = re.search(r'^SE_KEY_PLACEHOLDER = "(.*)"$', vault, re.M)
    segment = re.search(r'^_MODEL_SEGMENT = re\.compile\(r"(.*)"\)$', runtime, re.M)

    assert placeholder and placeholder.group(1) == _gateway_trace.KEY_PLACEHOLDER
    assert segment and segment.group(1) == _gateway_trace.MODEL_SEGMENT.pattern
