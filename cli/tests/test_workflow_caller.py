"""A hook keeps the SE_WORKFLOW_ variables only if they belong to its own terminal."""

from __future__ import annotations

import os
import subprocess
from typing import Any

import pytest

from ge_cli import _entry
from ge_cli._workflow_cli import WORKFLOW_CLIS

NAMES = {f"SE_WORKFLOW_{name}" for name in ("ID", "RUN", "LANE", "SEAT")}
PAIR = {f"SE_WORKFLOW_{name}" for name in ("ID", "KEY", "URL")}
SEAT = "/opt/codex --dangerously-bypass-hook-trust -c a=b"
SHARED = "/opt/codex app-server --listen unix:// --managed-daemon"


class Hook:
    """One hook call: its callers as `ps` prints them, and how the uploader started."""

    def __init__(self) -> None:
        """Start with no callers and nothing launched."""
        self.callers: list[str | Exception] = []
        self.asked: list[tuple[list[str], dict[str, Any]]] = []
        self.kept: list[set[str]] = []
        self.started: list[list[str]] = []

    def ps(self, args: list[str], **options: Any) -> Any:
        """Answer for the next caller up, or fail as `ps` does."""
        self.asked.append((args, options))
        answer = self.callers[len(self.asked) - 1]
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(args, 0, stdout=answer)

    def uploader(self, args: list[str], **options: Any) -> None:
        """Record which variables the uploader would inherit."""
        self.started.append(args)
        env = options.get("env") or os.environ
        self.kept.append({name for name in env if name.startswith("SE_WORKFLOW_")})


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Hook:
    """Set all four variables and stand in for `ps` and the uploader."""
    call = Hook()
    for name in NAMES:
        monkeypatch.setenv(name, "made-up")
    monkeypatch.setattr(subprocess, "run", call.ps)
    monkeypatch.setattr(subprocess, "Popen", call.uploader)
    return call


@pytest.mark.parametrize("tty", ["pts/5", "ttys003"], ids=["linux", "macos"])
def test_own_process_keeps_the_variables(hook: Hook, tty: str) -> None:
    """A seat's own Codex calls the hook, with any shells in between."""
    hook.callers = [
        f"  91 {tty}  -zsh -lc se workflow hook codex\n",
        f"  90 {tty}  /bin/bash -c se workflow hook codex\n",
        f"  12 {tty}  {SEAT}\n",
    ]
    _entry.launch_hook("codex")
    assert hook.kept == [NAMES]
    assert [args[-1] for args, _ in hook.asked] == [str(os.getppid()), "91", "90"]


def test_a_prompt_that_names_the_server_keeps_the_variables(hook: Hook) -> None:
    """`ps` joins arguments with spaces, so only the first one is compared."""
    hook.callers = ["12 pts/5 /opt/codex --no-daemon fix the app-server\n"]
    _entry.launch_hook("codex")
    assert hook.kept == [NAMES]


@pytest.mark.parametrize(
    "caller",
    [
        f"1 ? {SHARED}\n",
        f"1 ?? {SHARED}\n",
        f"12 pts/5 {SHARED}\n",
        f"12 ? {SEAT}\n",
        f"12 ?? {SEAT}\n",
        "",
        "nonsense\n",
        FileNotFoundError("ps"),
        subprocess.CalledProcessError(1, "ps"),
        subprocess.TimeoutExpired("ps", 0.5),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "made-up"),
    ],
    ids=str,
)
def test_any_other_caller_drops_them_and_the_uploader_still_starts(
    hook: Hook, caller: str | Exception
) -> None:
    """Shared, without a terminal or unreadable: none may name this session's run."""
    hook.callers = [caller]
    _entry.launch_hook("codex")
    assert hook.kept == [set()]


@pytest.mark.parametrize(
    ("caller", "blank", "expected"),
    [
        (f"12 ? {SEAT}\n", None, PAIR),
        (f"12 ?? {SEAT}\n", None, PAIR),
        (f"12 ? {SEAT}\n", "SE_WORKFLOW_ID", set()),
        (f"12 ? {SEAT}\n", "SE_WORKFLOW_KEY", set()),
        (f"12 ? {SEAT}\n", "SE_WORKFLOW_URL", set()),
        (f"1 ? {SHARED}\n", None, set()),
        (f"12 pts/5 {SHARED}\n", None, set()),
        ("nonsense\n", None, set()),
        (f"12 pts/5 {SEAT}\n", None, NAMES | PAIR),
    ],
    ids=str,
)
def test_a_headless_caller_keeps_only_a_whole_connection(
    hook: Hook,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    blank: str | None,
    expected: set[str],
) -> None:
    """It sends where the machine is set up to, never as the seat that started it."""
    for name in PAIR:
        monkeypatch.setenv(name, " " if name == blank else "made-up")
    hook.callers = [caller]
    _entry.launch_hook("codex")
    assert hook.kept == [expected]
    assert "made-up" not in " ".join(hook.started[0])


@pytest.mark.parametrize("cli", [None, "claude-code"])
def test_a_cli_with_no_shared_server_is_not_checked(
    hook: Hook, cli: str | None
) -> None:
    """Every hook of these runs in its own terminal's process, so none pays for `ps`."""
    _entry.launch_hook(cli)
    assert hook.kept == [NAMES]
    assert not hook.asked


def test_the_check_leaves_the_payload_and_waits_half_a_second(hook: Hook) -> None:
    """The event is on standard input for the uploader, and Codex waits for the hook."""
    hook.callers = [f"12 pts/5 {SEAT}\n"]
    _entry.launch_hook("codex")
    [(_, options)] = hook.asked
    assert options["stdin"] == subprocess.DEVNULL
    assert options["timeout"] == 0.5


def test_ps_is_the_systems_own(hook: Hook) -> None:
    """A hook runs outside the sandbox, and PATH can put a project's folder first."""
    hook.callers = [f"12 pts/5 {SEAT}\n"]
    _entry.launch_hook("codex")
    assert hook.asked[0][0][0] == "/bin/ps"


def test_real_ps_answers_the_question_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """This machine's own `ps` takes these options and prints the fields expected."""
    printed: list[str] = []
    real = subprocess.run

    def spy(args: list[str], **options: Any) -> Any:
        """Run the real command, with time to spare on a busy machine."""
        done = real(args, **{**options, "timeout": 30})
        printed.append(done.stdout)
        return done

    monkeypatch.setattr(subprocess, "run", spy)
    _entry._in_own_terminal("app-server")
    parent, tty, program = printed[0].split()[:3]
    assert parent.isdecimal() and tty and program


def test_every_checked_cli_has_a_row() -> None:
    """A misspelt name in the table would switch the check off unseen."""
    assert _entry.SHARED_SERVERS.keys() <= WORKFLOW_CLIS.keys()


@pytest.mark.parametrize(
    ("caller", "expected"),
    [
        ("12 pts/5 /usr/bin/agy --model example\n", NAMES),
        ("12 pts/5 /usr/bin/agy server\n", set()),
        ("12 ? /usr/bin/agy --model example\n", set()),
    ],
    ids=["own-terminal", "shared-server", "headless"],
)
def test_antigravity_caller_selects_terminal_settings(
    hook: Hook, caller: str, expected: set[str]
) -> None:
    """Antigravity keeps its own terminal settings but drops shared ones."""
    hook.callers = [caller]
    _entry.launch_hook("antigravity")
    assert hook.kept == [expected]
