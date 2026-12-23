"""Detached se workflow hook worker driven by the per-CLI registry."""

from __future__ import annotations

import hashlib
import json
import math
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from ge_cli._workflow_batches import Destination, Session
    from ge_cli._workflow_cli import WorkflowCli


def _digest(*names: str) -> str:
    """Keep user-provided names out of the private state paths."""
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def _session(
    cli: WorkflowCli,
    root: Path,
    file: Path,
    project: Path,
    workflow: str,
    run: dict[str, str],
    name: str,
    seat: str | None = None,
) -> Session:
    """Load the checkpoint for this workflow, lane, run, CLI and session."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import Session

    identity = _digest(workflow, run.get("lane", "default"), run["run"], cli.name, name)
    path = state.home() / "sessions" / f"{identity}.json"
    try:
        row = json.loads(path.read_text())
    except FileNotFoundError:
        row = dict(
            project=str(project),
            workflow_id=workflow,
            **run,
            cli=cli.name,
            session=name,
            seat=seat,
            last_batch=0,
            last_step_id=0,
            **Session.INITIAL_CURSOR,
        )
    return Session(path, file, root, row)


def _parents_first(group: list[tuple[Session, bytes]]) -> list[tuple[Session, bytes]]:
    """Order *group* so that each parent's prompts are read before its sub-agents."""
    waiting, ordered = list(group), []
    while waiting:
        names = {active.row["session"] for active, _ in waiting}
        ready = [
            item for item in waiting if item[0].row.get("parent_session") not in names
        ]
        ordered += ready or waiting
        waiting = [item for item in waiting if item not in ready] if ready else []
    return ordered


def _flush(lead: Session, target: Destination, batches: list[list[str]]) -> None:
    """Flush every file, and the replies whose calls are in *batches*, before ending
    the lead's session or implicit run."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import UploadFailed

    row = lead.row
    force = row.get("ending", False)
    named = bool(state.run_name())

    def load_session(root: Path, file: Path, name: str) -> Session:
        """Load a sibling session under this workflow, run and CLI."""
        return _session(
            target.cli,
            root,
            file,
            target.project,
            row["workflow_id"],
            target.run,
            name,
            target.seat,
        )

    group = _parents_first(target.cli.read_group(lead, target, load_session))
    rows = {active.row["session"]: active.row for active, _ in group}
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
                data = active.reset_history(target, data)
                parent = active.row.get("parent_session")
                turns = (rows.get(parent, {}).get("carried") or {}).get("turns")
                if turns is None and parent and target.periods.boundaries:
                    # No hook named its log, or its first batch was refused.
                    turns = []
                active.parent_turns = turns
                if target.cli.prepare_read is not None:
                    data = target.cli.prepare_read(lead, active, target, data)
                active.send(
                    target, data, final_at=boundary, force=force, batches=batches
                )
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
        elif force and target.cli.on_ended is not None:
            target.cli.on_ended(lead)
    except UploadFailed:
        return
    if force or stopped != row["stopped"]:
        lead.save(ending=False, stopped=stopped)


def _take_wakes(
    folder: Path, lead: Session, adapter: WorkflowCli
) -> list[list[str]] | None:
    """Coalesce the burst and save lifecycle changes before removing its wakes.
    Return the calls of each finished reply, or None when nothing is to be sent."""
    wakes = sorted(folder.glob("*.wake"))
    if not wakes:
        return None
    # Review #4333: `next` is already released here, so a hook during this wait
    # queues behind this sender (later hooks leave wakes for it) and reads its
    # own wake after us with a full second for records flushed after Stop.
    time.sleep(1)
    # The batch hook starts just after its last tool's own, so its wake lands in this
    # wait. It stays for the next sender; its calls count only with their results.
    after = sorted(folder.glob("*.wake"))
    after_events = [json.loads(wake.read_text()) for wake in after]
    batches = [event["calls"] for event in after_events if event.get("calls")]
    stopped = lead.row.get("stopped", {}).copy()
    send = False
    for wake in wakes:
        event = json.loads(wake.read_text())
        send = send or not event.get("local", False)
        kind = event["kind"]
        if adapter.note_wake is not None:
            adapter.note_wake(lead, event)
        for name, file in event.get("files", {}).items():
            files = lead.row.setdefault("files", {}).setdefault(name, [])
            if file not in files:
                files.append(file)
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
    if adapter.peek_wake is not None:
        seen = set(wakes)
        for wake, event in zip(after, after_events, strict=True):
            if wake not in seen:
                adapter.peek_wake(lead, event)
    lead.save(stopped=stopped)
    for wake in wakes:
        wake.unlink()
    return batches if send else None


def _enqueue(
    adapter: WorkflowCli,
    lead: Session,
    wake_payload: dict[str, Any],
    run: dict[str, str],
    *,
    local: bool,
    wait: bool = False,
    project_cwd: Path | None = None,
) -> None:
    """Leave a wake before electing one sender and at most one waiter per lead."""
    import fcntl

    from ge_cli import _push
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import Destination, UploadFailed

    folder = lead.path.with_suffix("")
    wake = folder / f"{time.time_ns()}-{uuid4()}.wake"
    state.write_state(wake, {**wake_payload, "local": local})
    with (folder / "send").open("a") as sender:
        if wait:
            fcntl.flock(sender, fcntl.LOCK_EX)
        else:
            with (folder / "next").open("a") as waiter:
                try:
                    fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                fcntl.flock(sender, fcntl.LOCK_EX)
        # Reload after acquiring the lock: another holder may have just sent a batch.
        project = Path.cwd() if project_cwd is None else project_cwd
        settings = state.Settings.read(adapter)
        connection = state.connection(project, settings)
        resolved, workflow = connection.project, connection.workflow
        if workflow != lead.row["workflow_id"]:
            return
        lead = _session(
            adapter,
            lead.root,
            lead.file,
            resolved,
            workflow,
            run,
            lead.row["session"],
            settings.seat,
        )
        batches = _take_wakes(folder, lead, adapter)
        if batches is None:
            return
        latest = state.Settings.read(adapter)
        if latest != settings:
            settings = latest
            connection = state.connection(project, settings)
            resolved, workflow = connection.project, connection.workflow
            if workflow != lead.row["workflow_id"]:
                return
            if not lead.started and lead.row.get("seat") != settings.seat:
                lead.save(seat=settings.seat)
        periods = settings.periods(resolved)
        if periods.off:
            return
        auth: state.Credentials | None = None
        try:
            auth = connection.credentials()
            url = connection.endpoint(auth)
        except _push.PushRefused as exc:
            message = auth.redact(str(exc)) if auth is not None else str(exc)
            lead.error(UploadFailed(message))
            return
        with _push.client() as client:
            target = Destination(
                client,
                url,
                auth.key,
                _build_scrubber(*auth.secrets),
                resolved,
                run,
                periods,
                adapter,
                settings.seat,
            )
            _flush(lead, target, batches)


def _build_scrubber(*keys: str) -> Any:
    """Build a scrubber from known shapes, provider env vars and configured keys."""
    from ge_cli._traces import credential_materials
    from ge_cli_core.scrubber import Scrubber, has_credential_shape

    materials = credential_materials(*keys)
    return Scrubber(value for value in materials if has_credential_shape(value))


def upload(
    event: dict[str, Any],
    *,
    cli: str | None = None,
    wait: bool = False,
    pos: int | None = None,
    generation: int | None = None,
    reset: float | None = None,
    at: float | None = None,
) -> None:
    """Accept a hook payload for a registered CLI and connected project."""
    from ge_cli import _push
    from ge_cli import _workflow_cli as registry
    from ge_cli import _workflow_state as state
    from ge_cli._entry import POS_CAPTURE, hook_cwd
    from ge_cli._workflow_batches import UploadFailed

    adapter = registry.WORKFLOW_CLIS.get(registry.DEFAULT_CLI if cli is None else cli)
    if adapter is None:
        return
    project_cwd = hook_cwd(event, adapter.cwd_key)
    if project_cwd is None:
        return
    accepted = adapter.accept_hook(event)
    if accepted is None:
        return
    if pos is not None:
        pos_key = POS_CAPTURE.get(adapter.name, {}).get("wake_key", "pos")
        if pos_key in accepted.wake:
            accepted.wake[pos_key] = pos
    settings = state.Settings.read(adapter)
    connection = state.connection(project_cwd, settings)
    project, workflow = connection.project, connection.workflow
    # Review #4333: ADR-0079 lets a clone name a workflow whose key the user saved.
    # Binding that key to one project would require reconnecting each checkout.
    # Code rule 14 reserves that new refusal for the principal.
    if not settings.has_inline_key(workflow) and not state.key_path(workflow).is_file():
        return
    periods = settings.periods(project)
    off = periods.off
    kind = accepted.wake["kind"]
    # A time that is damaged or still to come would hide new lines, so it is dropped.
    if accepted.wake.get("fork") and at is not None and at <= time.time():
        accepted.wake["fork_at"] = at
    forked = "fork_at" in accepted.wake
    if adapter.note_wake is not None:
        if generation is None:
            effective_gen = len(periods.boundaries)
        elif reset is not None and reset != state.reset_time(periods):
            effective_gen = 0
        else:
            effective_gen = generation
        accepted.wake["generation"] = effective_gen
    if (
        off
        and kind != "SessionEnd"
        and not (kind == "SessionStart" and (accepted.wake.get("resume") or forked))
        and adapter.record_off_hook is None
    ):
        return
    run = {"run": state.run_name() or accepted.session_id}
    if lane := state.lane_name():
        run["lane"] = lane
    lead = _session(
        adapter,
        accepted.root,
        accepted.file,
        project,
        workflow,
        run,
        accepted.session_id,
        settings.seat,
    )
    if off and kind not in ("SessionEnd", "SessionStart"):
        if adapter.record_off_hook is not None:
            adapter.record_off_hook(lead, accepted)
        return
    if off and kind == "SessionStart" and not lead.started and not forked:
        return
    # Review #4409 (5027060103), invalid: off racing with record_hook matches
    # off landing just after it; nothing private is sent, and keeping mode-0600
    # masked results across an off SessionEnd preserves unsent visible turns
    # (e.g., missing login with pending=None) until resumed with tracing on.
    if not off and adapter.record_hook is not None:
        try:
            adapter.record_hook(
                lead, event, lambda: _build_scrubber(*connection.credentials().secrets)
            )
        except _push.PushRefused as exc:
            lead.error(UploadFailed(str(exc)))
            return
    _enqueue(
        adapter,
        lead,
        accepted.wake,
        run,
        local=off,
        wait=wait,
        project_cwd=project_cwd,
    )


def main(
    cli: str | None = None,
    *,
    wait: bool = False,
    pos: int | None = None,
    generation: int | None = None,
    reset: float | None = None,
    at: float | None = None,
) -> None:
    """Drain the inherited stdin before loading the CLI and ignore unusable hooks."""
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
        upload(
            event,
            cli=cli,
            wait=wait,
            pos=pos,
            generation=generation,
            reset=reset,
            at=at,
        )
    except (OSError, ValueError, TypeError, KeyError):
        return


def _parse_argv(
    argv: list[str],
) -> tuple[str | None, bool, int | None, int | None, float | None, float | None]:
    """Parse the CLI name, `--wait`, `--pos`, `--generation`, `--reset` and `--at=`."""
    cli: str | None = None
    wait_flag = False
    pos: int | None = None
    generation: int | None = None
    reset: float | None = None
    at: float | None = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--wait":
            wait_flag = True
        elif arg == "--pos" and idx + 1 < len(argv):
            idx += 1
            raw = argv[idx]
            if raw.isascii() and raw.isdigit():
                pos = int(raw)
        elif arg == "--generation" and idx + 1 < len(argv):
            idx += 1
            raw = argv[idx]
            if raw.isascii() and raw.isdigit():
                generation = int(raw)
        elif arg == "--reset" and idx + 1 < len(argv):
            idx += 1
            try:
                parsed = float(argv[idx])
                if math.isfinite(parsed):
                    reset = parsed
            except ValueError:
                pass
        elif arg.startswith("--at="):
            with suppress(ValueError):
                at = float(arg.removeprefix("--at="))
        elif not arg.startswith("-") and cli is None:
            cli = arg
        idx += 1
    return cli, wait_flag, pos, generation, reset, at


if __name__ == "__main__":
    cli_arg, wait_flag, pos_arg, generation_arg, reset_arg, at_arg = _parse_argv(
        sys.argv[1:]
    )
    main(
        cli_arg,
        wait=wait_flag,
        pos=pos_arg,
        generation=generation_arg,
        reset=reset_arg,
        at=at_arg,
    )
