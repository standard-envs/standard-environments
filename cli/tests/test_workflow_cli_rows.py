"""Per-CLI workflow uploader registry dispatches through rows without CLI branches."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli_core.claude_code_projection import SessionPiece, TracingPeriods
from ge_cli_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

WORKFLOW = "12345678-1234-4234-8234-123456789abc"
KEY = "mapped-workflow-fixture-key"
URL = "https://example.test/api"


@pytest.fixture
def connected_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Connect an isolated project with no Claude folder present."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SE_WORKFLOW_ID", WORKFLOW)
    for name in (
        *PROVIDER_CREDENTIAL_ENV_NAMES,
        "CLAUDE_CONFIG_DIR",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_SEAT",
    ):
        monkeypatch.delenv(name, raising=False)
    _push.save_login(_push.Login(url=URL, key="login-key-never-sent"))
    key = state.key_path(WORKFLOW)
    key.parent.mkdir(parents=True)
    key.write_text(KEY)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return tmp_path


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture serialized batch and end requests with valid receipts."""
    requests: list[tuple[str, dict[str, Any]]] = []

    def accept(request: httpx.Request) -> httpx.Response:
        """Accept batches and ends and echo authoritative counters."""
        body = json.loads(request.content)
        route = request.url.path.split("/")[-1]
        requests.append((route, body))
        if route == "end":
            return httpx.Response(
                200, json={"run_id": str(uuid4()), "ended_at": "2026-12-22T00:00:00Z"}
            )
        return httpx.Response(
            200,
            json={
                "run_id": str(uuid4()),
                "session_id": str(uuid4()),
                "stored": True,
                "last_batch": body["batch"],
                "last_step_id": body["steps"][-1]["step_id"] if body["steps"] else 0,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(accept))
    )
    return requests


def _synthetic_row(root: Path) -> Any:
    """Build a non-Claude row proving the uploader has no Claude-only branches."""
    from ge_cli._workflow_cli import AcceptedHook, WorkflowCli

    def accept_hook(event: dict[str, Any]) -> AcceptedHook | None:
        """Accept a custom envelope under *root* and normalize its wake kind."""
        sid = event.get("id")
        log = event.get("log")
        op = event.get("op")
        if not (
            isinstance(sid, str)
            and sid
            and isinstance(log, str)
            and isinstance(op, str)
        ):
            return None
        file = Path(log)
        try:
            file.relative_to(root)
        except ValueError:
            return None
        kind = {"prompt": "UserPromptSubmit", "end": "SessionEnd"}.get(op, "Activity")
        return AcceptedHook(
            root=root,
            file=file,
            session_id=sid,
            wake={"kind": kind, "resume": op == "resume", "agent": None},
        )

    def read_group(lead: Any, _target: Any, _loader: Any) -> list[tuple[Any, bytes]]:
        """Read only the lead session without any folder sweep."""
        return [(lead, lead.read())]

    def project_session(
        data: bytes,
        *,
        next_step_id: int = 1,
        subagent: bool = False,
        final: bool = False,
        final_before: int | None = None,
        force: bool = False,
        periods: TracingPeriods | None = None,
        previous: int | None = None,
        carried: dict[str, Any] | None = None,
    ) -> SessionPiece:
        """Project newline-delimited `msg:<text>` lines into ATIF steps."""
        del subagent, final, final_before, force, periods, previous, carried
        steps: list[dict[str, Any]] = []
        consumed = 0
        step_id = next_step_id
        for raw in data.splitlines(keepends=True):
            if not raw.endswith(b"\n"):
                break
            consumed += len(raw)
            text = raw.decode("utf-8").strip()
            if text.startswith("msg:"):
                steps.append(
                    {
                        "step_id": step_id,
                        "source": "user",
                        "message": text.removeprefix("msg:"),
                        "metrics": {"prompt_tokens": 7, "completion_tokens": 3},
                    }
                )
                step_id += 1
        return SessionPiece(
            steps=steps,
            consumed=consumed,
            next_step_id=step_id,
            total_tokens=len(steps) * 10,
            model_name="synth-1",
            agent_version="0.1",
            interval=None,
        )

    return WorkflowCli(
        name="synthetic",
        home=lambda: root,
        accept_hook=accept_hook,
        read_group=read_group,
        project_session=project_session,
    )


def test_registry_defaults_to_claude_code() -> None:
    """A hook that names no CLI stays Claude Code's."""
    from ge_cli._workflow_cli import DEFAULT_CLI, WORKFLOW_CLIS

    assert DEFAULT_CLI == "claude-code"
    assert set(WORKFLOW_CLIS) == {"claude-code", "codex", "antigravity", "pi", "grok"}


def test_synthetic_cli_row_uploads_without_claude_branches(
    connected_project: Path,
    sent: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second row drives upload, batching, masking and end with its own CLI name."""
    from ge_cli import _workflow_cli
    from ge_cli._workflow_upload import upload

    root = connected_project / "synth"
    root.mkdir()
    log = root / "s1.log"
    log.write_text(f"msg:hello {KEY}\n")
    row = _synthetic_row(root)
    monkeypatch.setitem(_workflow_cli.WORKFLOW_CLIS, row.name, row)

    upload({"id": "s1", "log": str(log), "op": "prompt"}, cli="synthetic")
    upload({"id": "s1", "log": str(log), "op": "end"}, cli="synthetic")

    assert [route for route, _ in sent] == ["batches", "end"]
    batch = sent[0][1]
    assert batch["cli"] == "synthetic"
    assert batch["session"] == "s1"
    assert batch["model_name"] == "synth-1"
    assert batch["agent_version"] == "0.1"
    assert batch["total_tokens"] == 10
    assert KEY not in json.dumps(batch)
    assert "hello" in batch["steps"][0]["message"]
    assert sent[1][1] == {"run": "s1"}
    [(_, saved)] = state.sessions(connected_project, WORKFLOW)
    assert saved["cli"] == "synthetic"
    assert saved["ended"] is True
    assert not (connected_project / ".claude").exists()


def test_synthetic_row_with_named_run_ends_session_with_its_cli_name(
    connected_project: Path,
    sent: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named runs send the row's own cli name on session end."""
    from ge_cli import _workflow_cli
    from ge_cli._workflow_upload import upload

    monkeypatch.setenv("SE_WORKFLOW_RUN", "team-run")
    root = connected_project / "synth"
    root.mkdir()
    log = root / "s2.log"
    log.write_text("msg:work\n")
    row = _synthetic_row(root)
    monkeypatch.setitem(_workflow_cli.WORKFLOW_CLIS, row.name, row)

    upload({"id": "s2", "log": str(log), "op": "end"}, cli="synthetic")

    assert sent[0][1]["cli"] == "synthetic"
    assert sent[1] == ("end", {"run": "team-run", "cli": "synthetic", "session": "s2"})


def test_unknown_cli_exits_quietly_without_sending(
    connected_project: Path,
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    """An unregistered CLI name performs no work and writes no state."""
    from ge_cli._workflow_upload import upload

    upload({"session_id": "s1", "hook_event_name": "Stop"}, cli="unknown-cli")
    assert not sent
    assert not state.sessions(connected_project, WORKFLOW)


def test_hook_startup_does_not_import_workflow_cli() -> None:
    """The fast hook entry stays isolated from the registry and uploader modules."""
    probe = (
        "import json, sys; import ge_cli._entry as e; "
        "e.subprocess.Popen = lambda *a, **kw: None; "
        "sys.argv = ['se', 'workflow', 'hook']; e.main(); "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('ge_cli'))))"
    )
    out = subprocess.check_output([sys.executable, "-P", "-c", probe], text=True)
    loaded = json.loads(out)
    assert loaded == ["ge_cli", "ge_cli._entry"]
