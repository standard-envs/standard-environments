"""Detached se workflow hook worker for Claude Code."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from ge_cli._workflow_batches import Destination, Session


def _digest(*names: str) -> str:
    """Keep user-provided names out of the private state paths."""
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def _session(
    root: Path, file: Path, project: Path, workflow: str, run: dict[str, str], name: str
) -> Session:
    """Load the checkpoint for this workflow, lane, run and Claude session."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import Session

    identity = _digest(
        workflow, run.get("lane", "default"), run["run"], "claude-code", name
    )
    path = state.home() / "sessions" / f"{identity}.json"
    try:
        row = json.loads(path.read_text())
    except FileNotFoundError:
        row = dict(
            project=str(project),
            workflow_id=workflow,
            **run,
            cli="claude-code",
            session=name,
            seat=os.environ.get("SE_WORKFLOW_SEAT") or None,
            last_batch=0,
            last_step_id=0,
            offset=0,
            base_step=0,
            base_tokens=0,
        )
    return Session(path, file, root, row)


def _calls(data: bytes) -> set[str]:
    """Index spawners even when their tool call still awaits a result."""
    calls = set()
    for line in data.splitlines():
        if b'"tool_use"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "assistant":
            continue
        message = event.get("message")
        if not isinstance(message, dict) or not isinstance(
            message.get("content"), list
        ):
            continue
        for block in message["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") in ("Agent", "Task")
                and isinstance(block.get("id"), str)
            ):
                calls.add(block["id"])
    return calls


def _parent(session: Session, calls: dict[str, str]) -> str | None:
    """Link a sidechain to its spawner even when their files are siblings."""
    from ge_cli_core.harbor.safe_read import read_confined_text

    try:
        meta = json.loads(
            read_confined_text(
                session.file.with_suffix(".meta.json"), root=session.root
            )
        )
        return calls[meta["toolUseId"]]
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _read_group(lead: Session, target: Destination) -> list[tuple[Session, bytes]]:
    """Collect unread bytes from the lead and both Claude subagent layouts."""
    from ge_cli_core.harbor.safe_read import ConfinedReadRefusedError

    folder = lead.file.with_suffix("") / "subagents"
    files = {lead.row["session"]: lead}
    for pattern in ("agent-*.jsonl", "workflows/wf_*/agent-*.jsonl"):
        for path in folder.glob(pattern):
            name = path.stem.removeprefix("agent-")
            if name and name not in files:
                files[name] = _session(
                    lead.root,
                    path,
                    target.project,
                    lead.row["workflow_id"],
                    target.run,
                    name,
                )

    group = []
    calls = {}
    for name, session in files.items():
        try:
            data = session.read()
        except (FileNotFoundError, ConfinedReadRefusedError, NotADirectoryError):
            if session is lead:
                raise
            continue
        group.append((session, data))
        spawned = set(session.row.get("spawned", [])) | _calls(data)
        if spawned:
            session.row["spawned"] = sorted(spawned)
            calls.update(dict.fromkeys(spawned, name))

    resolved = group[:1]
    for child, data in group[1:]:
        if not child.started:
            parent = _parent(child, calls)
            if parent is None:
                if (
                    not lead.row.get("ending")
                    and child.row["session"] not in lead.row["stopped"]
                ):
                    continue
                parent = lead.row["session"]
            child.row["parent_session"] = parent
        resolved.append((child, data))
    return resolved


def _flush(lead: Session, target: Destination) -> None:
    """Flush every file before ending the lead's session or implicit run."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import UploadFailed

    row = lead.row
    force = row.get("ending", False)
    named = bool(state.run_name())
    group = _read_group(lead, target)
    stopped = dict(row["stopped"])
    # Snapshot after the wait. Later hooks can complete this turn or start another.
    for active, data in group:
        name = active.row["session"]
        if name in stopped and stopped[name] is None:
            stopped[name] = active.row["offset"] + len(data)
    if stopped != row["stopped"]:
        lead.save(stopped=stopped.copy())

    try:
        for active, data in group:
            name = active.row["session"]
            boundary = stopped.get(name)
            finished = False
            with active.record_refusal():
                active.send(target, data, final_at=boundary, force=force)
                finished = boundary is not None and active.row["offset"] >= boundary
            if (
                active is not lead
                and active.started
                and (finished or (force and named))
            ):
                with active.record_refusal():
                    active.end(target)
            if finished:
                stopped.pop(name)
        if force and (lead.started or (not named and any(s.started for s, _ in group))):
            with lead.record_refusal():
                lead.end(target, whole_run=not named)
                lead.save(ended=True, ending=False)
    except UploadFailed:
        return
    if force or stopped != row["stopped"]:
        lead.save(ending=False, stopped=stopped)


def _take_wakes(folder: Path, lead: Session) -> bool:
    """Coalesce the burst and save lifecycle changes before removing its wakes."""
    wakes = sorted(folder.glob("*.wake"))
    if not wakes:
        return False
    # Give later wakes a full second too. Claude can write after Stop.
    time.sleep(1)
    stopped = lead.row.get("stopped", {}).copy()
    send = False
    for wake in wakes:
        event = json.loads(wake.read_text())
        send = send or not event.get("local", False)
        kind = event["kind"]
        if (kind == "SessionStart" and event["resume"]) or (
            kind == "UserPromptSubmit" and lead.row.get("ended")
        ):
            lead.row.update(reopen=True, ending=False, ended=False)
        elif kind == "SessionEnd":
            lead.row["ending"] = True
        elif kind == "Stop":
            stopped[lead.row["session"]] = None
        elif kind == "SubagentStop" and isinstance(event["agent"], str):
            stopped[event["agent"]] = None
    lead.save(stopped=stopped)
    for wake in wakes:
        wake.unlink()
    return send


def _enqueue(
    lead: Session, event: dict[str, Any], run: dict[str, str], *, local: bool
) -> None:
    """Leave a wake before electing one sender and at most one waiter per lead."""
    import fcntl

    from ge_cli import _push
    from ge_cli import _workflow_state as state
    from ge_cli._traces import credential_materials
    from ge_cli._workflow_batches import Destination, UploadFailed
    from ge_cli_core.harbor.safe_read import read_confined_text
    from ge_cli_core.scrubber import Scrubber, has_credential_shape

    folder = lead.path.with_suffix("")
    wake = folder / f"{time.time_ns()}-{uuid4()}.wake"
    state.write_state(
        wake,
        dict(
            kind=event["hook_event_name"],
            local=local,
            resume=event.get("source") == "resume",
            agent=event.get("agent_id"),
        ),
    )
    with (folder / "send").open("a") as sender:
        with (folder / "next").open("a") as waiter:
            try:
                fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            fcntl.flock(sender, fcntl.LOCK_EX)
        # Reload after acquiring the lock: another holder may have just sent a batch.
        project = Path.cwd()
        resolved, workflow = state.connection(project)
        if workflow != lead.row["workflow_id"]:
            return
        lead = _session(
            lead.root, lead.file, resolved, workflow, run, lead.row["session"]
        )
        if not _take_wakes(folder, lead):
            return
        key = read_confined_text(state.key_path(workflow), root=state.home()).strip()
        periods = state.off_periods(resolved)
        if not key or periods.off:
            return
        try:
            login = _push.load_login()
        except _push.PushRefused:
            lead.error(UploadFailed("not signed in: run se auth"))
            return
        try:
            url = state.workflow_url(login.url, workflow)
        except _push.PushRefused as exc:
            lead.error(UploadFailed(str(exc)))
            return
        materials = credential_materials(login.key, key)
        with _push.client() as client:
            target = Destination(
                client,
                url,
                key,
                Scrubber(value for value in materials if has_credential_shape(value)),
                resolved,
                run,
                periods,
            )
            _flush(lead, target)


def upload(event: dict[str, Any]) -> None:
    """Accept a Claude hook for a connected project and its own lead transcript."""
    from ge_cli import _workflow_state as state
    from ge_cli_core.harbor.safe_read import resolve_chosen_root

    project, workflow = state.connection(Path.cwd())
    # Review #4333: ADR-0079 lets a clone name a workflow whose key the user saved.
    # Binding that key to one project would require reconnecting each checkout.
    # Code rule 14 reserves that new refusal for the principal.
    if not state.key_path(workflow).is_file():
        return
    off = state.off_periods(project).off
    kind = event["hook_event_name"]
    if (
        off
        and kind != "SessionEnd"
        and not (kind == "SessionStart" and event.get("source") == "resume")
    ):
        return
    name = event["session_id"]
    chosen = Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    ).absolute()
    root = resolve_chosen_root(chosen)
    path = Path(event["transcript_path"])
    try:
        relative = path.relative_to(chosen / "projects")
    except ValueError:
        relative = path.relative_to(root / "projects")
    path = root / "projects" / relative
    if (
        len(relative.parts) != 2
        or ".." in relative.parts
        or not isinstance(name, str)
        or not name
        or path.name != f"{name}.jsonl"
    ):
        return
    run = {"run": state.run_name() or name}
    if lane := state.lane_name():
        run["lane"] = lane
    lead = _session(root, path, project, workflow, run, name)
    if off and kind == "SessionStart" and not lead.started:
        return
    _enqueue(lead, event, run, local=off)


def main() -> None:
    """Drain the inherited stdin before loading the CLI and ignore unusable hooks."""
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
        upload(event)
    except (OSError, ValueError, TypeError, KeyError):
        return


if __name__ == "__main__":
    main()
