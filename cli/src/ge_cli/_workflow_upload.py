"""Detached se workflow hook worker driven by the per-CLI registry."""

from __future__ import annotations

import json
import math
import sys
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx

if TYPE_CHECKING:
    from ge_cli._workflow_batches import Destination, Session
    from ge_cli._workflow_cli import AcceptedHook, WorkflowCli

# 2026-11-03 release: 84 s API gap, 120 s ge-release.sh fallback recreate.
_END_RETRY_DELAYS: tuple[float, ...] = (1, 2, 4, 8, 16, 32, 64)
# Grok SessionEnd --wait has a 10 s timeout (2026-12-23 hooks); stay by 8 s.
_WAIT_RETRY_BUDGET_SECONDS = 8.0


def _run_dict(meta: dict[str, Any]) -> dict[str, str]:
    """Build the API run/lane payload dictionary from a lead routing record."""
    run = {"run": str(meta["run"])}
    lane = meta.get("lane")
    if isinstance(lane, str) and lane and lane != "default":
        run["lane"] = lane
    return run


def _unnamed_run(session: str, seq: int) -> str:
    """Use the lead ID for its first run and number the rest."""
    return session if seq == 1 else f"{session}-{seq}"


def _state_path(cli: str, workflow: str, run: dict[str, str], name: str) -> Path:
    """Where this machine keeps a session's state for one workflow, lane and run."""
    from ge_cli import _workflow_state as state

    identity = state.digest(workflow, run.get("lane", "default"), run["run"], cli, name)
    return state.home() / "sessions" / f"{identity}.json"


def _session(
    cli: WorkflowCli,
    root: Path,
    file: Path,
    project: Path,
    workflow: str,
    run: dict[str, str],
    name: str,
    seat: str | None = None,
    *,
    start_offset: int = 0,
    folder: Path | None = None,
) -> Session:
    """Load the checkpoint for this workflow, lane, run, CLI and session."""
    from ge_cli._workflow_batches import Session

    path = _state_path(cli.name, workflow, run, name)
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
        row.update(offset=start_offset, start_offset=start_offset)
    return Session(path, file, root, row, folder=folder)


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


def _load_meta(
    path: Path,
    adapter: WorkflowCli,
    accepted: AcceptedHook,
    project: Path,
    workflow: str,
    lane: str,
    named_run: str,
) -> dict[str, Any]:
    """Load or initialize the per-CLI-session lead routing record."""
    from ge_cli import _workflow_state as state

    try:
        meta = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        meta = dict(
            project=str(project),
            workflow_id=workflow,
            lane=lane,
            lane_from_variable=bool(state.lane_name()),
            cli=adapter.name,
            session=accepted.session_id,
            run=named_run or accepted.session_id,
            seq=1,
            named=bool(named_run),
            # A session joining a named run after its `done` must not reopen it.
            done=state.ended_named_run(project, workflow, lane) is not None,
            root=str(accepted.root),
            file=str(accepted.file),
        )
    if accepted.file != accepted.root:
        meta["file"] = str(accepted.file)
    meta["root"] = str(accepted.root)
    return meta


def _flush_end_pending(
    meta_path: Path, meta: dict[str, Any], lead: Session, target: Destination
) -> bool:
    """Send a deferred `done` end once batch 1 lands; report a retryable failure."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import UploadFailed

    retryable = False
    if not meta.get("end_pending"):
        return retryable
    stored = state.stored_runs(target.project, meta["workflow_id"], meta.get("lane"))
    for run in list(meta["end_pending"]):
        if run in stored:
            destination = replace(target, run=dict(target.run, run=run))
            owner = lead
            if run != meta["run"]:
                owner = _session(
                    target.cli,
                    lead.root,
                    lead.file,
                    target.project,
                    meta["workflow_id"],
                    destination.run,
                    meta["session"],
                    target.seat,
                )
            try:
                owner.end(destination, done=True, cleanup=False)
            except UploadFailed as exc:
                owner.error(exc)
                if exc.status not in state.PERMANENT_REFUSALS:
                    if owner is lead:
                        raise
                    retryable = retryable or exc.retryable
                    continue
        else:
            error = lead.row.get("last_error") or {}
            if (
                run != meta["run"]
                or error.get("status") not in state.PERMANENT_REFUSALS
            ):
                continue
        meta["end_pending"].remove(run)
        state.write_state(meta_path, meta)
    return retryable


def _child_run(
    name: str,
    group: dict[str, tuple[Session, bytes]],
    meta: dict[str, Any],
    ending: bool,
) -> str | None:
    """Follow a nested child to its ancestor and locate that start between prompts."""
    from ge_cli._workflow_cli import child_start

    if meta.get("seq", 1) == 1:
        return str(meta["run"])
    closed = meta.get("closed", [])
    visited = set()
    while name in group and name not in visited:
        visited.add(name)
        child, data = group[name]
        if child.path.exists():
            return str(child.row["run"])
        parent = child.row["parent_session"]
        if parent == meta["session"]:
            if not closed:
                return str(meta["run"])
            seen, at = meta.get("first_seen", {}).get(name, (len(closed), None))
            start = child_start(data)
            if start is None:
                if not ending:
                    return None
                if at is None:
                    return str(closed[seen][0] if seen < len(closed) else meta["run"])
                start = at
            for index, (run, prompt) in enumerate(closed):
                if start < prompt or (start == prompt and seen <= index):
                    return str(run)
            return str(meta["run"])
        name = parent
    return None


def _flush(
    meta_path: Path,
    meta: dict[str, Any],
    lead: Session,
    target: Destination,
    batches: list[list[str]],
    *,
    waiting: bool = False,
) -> tuple[list[tuple[Session, bytes]] | None, bool]:
    """Flush one run's lead and subagent group and report a retryable failure."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_batches import UploadFailed

    row, named = lead.row, bool(meta.get("named"))
    ending = bool(row.get("ending"))

    def checkpoint(root: Path, file: Path, name: str, run: str) -> Session:
        """Load one child from a specific run's checkpoint."""
        return _session(
            target.cli,
            root,
            file,
            target.project,
            row["workflow_id"],
            dict(target.run, run=run),
            name,
            target.seat,
        )

    seen = meta.setdefault("first_seen", {})
    known = len(seen)

    def load_session(root: Path, file: Path, name: str) -> Session:
        """Resume an existing checkpoint even if the lead moved on."""
        for seq in range(1, meta.get("seq", 1)):
            run = _unnamed_run(meta["session"], seq)
            child = checkpoint(root, file, name, run)
            if child.path.exists():
                return child
        seen.setdefault(name, (len(meta.get("closed", [])), None))
        return checkpoint(root, file, name, row["run"])

    try:
        group = target.cli.read_group(lead, target, load_session)
    except UploadFailed as exc:
        return None, exc.retryable
    if len(seen) != known:
        state.write_state(meta_path, meta)
    children = {s.row["session"]: (s, data) for s, data in group if s is not lead}
    # An ended parent sends nothing more, but its turns still tell what was public.
    rows = {active.row["session"]: active.row for active, _ in group}
    group = [(s, data) for s, data in group if s is lead]
    if not lead.cutting and not waiting:
        for name, (child, data) in children.items():
            run = _child_run(name, children, meta, ending)
            if run is None or (child.row.get("ended") and not data):
                continue
            if run != child.row["run"]:
                child.row["run"] = run
                child.path = checkpoint(child.root, child.file, name, run).path
            group.append((child, data))

    group = _parents_first(group)
    stopped = dict(row.get("stopped", {}))
    for active, data in group:
        name = active.row["session"]
        if not active.cutting and name in stopped and stopped[name] is None:
            stopped[name] = active.row["offset"] + len(data)
    if stopped != row.get("stopped", {}):
        lead.save(stopped=stopped.copy())
    failed = False
    retryable = False
    try:
        for active, data in group:
            name = active.row["session"]
            boundary = None if active.cutting else stopped.get(name)
            destination = replace(target, run=_run_dict(active.row))
            finished = False
            with active.record_refusal():
                data = active.reset_history(destination, data)
                parent = active.row.get("parent_session")
                turns = (rows.get(parent, {}).get("carried") or {}).get("turns")
                if turns is None and parent and target.periods.boundaries:
                    # No hook named its log, or its first batch was refused.
                    turns = []
                active.parent_turns = turns
                if target.cli.prepare_read is not None:
                    data = target.cli.prepare_read(lead, active, target, data)
                active.send(
                    destination,
                    data,
                    final_at=boundary,
                    force=active.cutting or ending,
                    batches=batches,
                )
                finished = boundary is not None and active.row["offset"] >= boundary
            if (
                active is not lead
                and active.started
                and (
                    finished or (ending and (named or active.row["run"] != row["run"]))
                )
            ):
                with active.record_refusal():
                    active.end(destination)
                    active.save(ended=True)
            if finished:
                stopped.pop(name, None)
    except UploadFailed as exc:
        failed = True
        retryable = exc.retryable
    try:
        end_retryable = _flush_end_pending(meta_path, meta, lead, target)
        if failed:
            return None, retryable
        retryable = retryable or end_retryable
        if (
            not lead.cutting
            and ending
            and not meta.get("done")
            and (lead.started or (not named and any(s.started for s, _ in group)))
        ):
            with lead.record_refusal():
                lead.end(target, whole_run=not named)
                lead.save(ended=True, ending=False)
                if not named:
                    meta["ended"] = True
                    state.write_state(meta_path, meta)
        elif not lead.cutting and ending and target.cli.on_ended is not None:
            target.cli.on_ended(lead)
    except UploadFailed as exc:
        return None, exc.retryable
    if (not lead.cutting and ending) or stopped != row.get("stopped", {}):
        lead.save(ending=lead.cutting and ending, stopped=stopped)
    return group, retryable


def _cut_and_flush(
    meta_path: Path,
    meta: dict[str, Any],
    lead: Session,
    target: Destination,
    batches: list[list[str]],
) -> bool:
    """Cut at the next prompt after `done` and report a retryable failure."""
    from ge_cli import _workflow_state as state
    from ge_cli._workflow_cli import find_next_prompt
    from ge_cli_core.harbor.safe_read import ConfinedReadRefusedError

    retryable = False
    done_at = meta.get("done_at")
    if meta.get("done") and isinstance(done_at, (int, float)) and not meta.get("named"):
        if logs := meta.get("files", {}).get(lead.row["session"]):
            *earlier, current = (lead.root / rel for rel in logs)
            lead.file, lead.earlier = current, tuple(earlier)
        try:
            lead_data = lead.read()
        except (
            FileNotFoundError,
            ConfinedReadRefusedError,
            NotADirectoryError,
            IsADirectoryError,
        ):
            lead_data = b""
        # Review #4422 (5039857056), not built: "a Grok rewrite moves the saved cut".
        # The only rewrites seen came from a person using /rewind or Ctrl+C. Such a
        # turn can join the ended run; following it would rework how Grok is read.
        checked, found = find_next_prompt(
            target.cli,
            lead,
            lead_data,
            done_at,
            meta.get("done_pos"),
            meta.get("last_prompt_at"),
        )
        # A group read or retry can see bytes appended after this scan.
        split_at = lead.read_through = lead.row["offset"] + checked
        if found is not None and (
            float(meta.get("last_prompt_at") or 0.0) >= done_at
            or not target.cli.new_work_events
        ):
            lead.cutting = True
            group, retryable = _flush(meta_path, meta, lead, target, batches)
            if group is None or lead.row.get("pending"):
                return retryable
            meta.setdefault("closed", []).append((meta["run"], found))
            lead_sid = meta["session"]
            meta.update(
                seq=int(meta.get("seq", 1)) + 1,
                done=False,
                done_at=None,
                done_pos=None,
                ended=False,
            )
            meta["run"] = _unnamed_run(lead_sid, meta["seq"])
            new_lead = _session(
                target.cli,
                lead.root,
                lead.file,
                target.project,
                meta["workflow_id"],
                _run_dict(meta),
                lead_sid,
                target.seat,
                start_offset=split_at,
                folder=lead.folder,
            )
            new_lead.earlier = lead.earlier
            keys = (
                "saved",
                "antigravity_idle",
                "reset",
                "interval",
                "fork_cutoff",
                "turns",
                "grok_marks",
                "grok_stops",
            )
            carry = {k: lead.row[k] for k in keys if k in lead.row}
            new_lead.save(
                carried=lead.row.get("carried"),
                files=lead.row.get("files", {}),
                stopped=lead.row.get("stopped", {}),
                ending=bool(lead.row.get("ending")),
                spawned=lead.row.get("spawned", []),
                **carry,
            )
            state.write_state(meta_path, meta)
            lead, target = new_lead, replace(target, run=_run_dict(meta))
        elif found is not None:
            _, retryable = _flush(meta_path, meta, lead, target, batches, waiting=True)
            return retryable
    group, final_retryable = _flush(meta_path, meta, lead, target, batches)
    if group is None:
        return final_retryable
    return retryable or final_retryable


def _take_wakes(
    folder: Path,
    meta_path: Path,
    meta: dict[str, Any],
    lead: Session,
    adapter: WorkflowCli,
) -> tuple[list[list[str]] | None, bool] | None:
    """Coalesce the burst and save lifecycle changes before removing its wakes."""
    from ge_cli import _workflow_state as state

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
    had_idle = False
    for wake in wakes:
        event = json.loads(wake.read_text())
        send = send or not event.get("local", False)
        had_idle = had_idle or bool(event.get("idle"))
        kind = event["kind"]
        if adapter.note_wake is not None:
            adapter.note_wake(lead, event)
        if event.get("file") and event["file"] != event.get("root"):
            meta["file"] = event["file"]
        for name, file in event.get("files", {}).items():
            mfiles = meta.setdefault("files", {}).setdefault(name, [])
            if file not in mfiles:
                mfiles.append(file)
            lfiles = lead.row.setdefault("files", {}).setdefault(name, [])
            if file not in lfiles:
                lfiles.append(file)
        if isinstance(agent := event.get("agent"), str) and agent != meta["session"]:
            meta.setdefault("first_seen", {}).setdefault(
                agent, (len(meta.get("closed", [])), event.get("at"))
            )
        if kind in adapter.new_work_events:
            meta["last_prompt_at"] = max(
                float(meta.get("last_prompt_at") or 0.0),
                float(event.get("ts") or event.get("at") or 0.0),
            )
        # Review, shown invalid: "named runs keep sending without reopen after done".
        # Contract §§4, 11.2 and Stop 1 ruling #2 require ended named runs to stay
        # closed while accepting late batches without reopening; status tells the
        # user to pick a new SE_WORKFLOW_RUN for new work.
        if not meta.get("done") and (
            (kind == "SessionStart" and event["resume"])
            or (kind == "UserPromptSubmit" and lead.row.get("ended"))
        ):
            lead.row.update(reopen=True, ending=False, ended=False)
            meta["ended"] = False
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
    state.write_state(meta_path, meta)
    for wake in wakes:
        wake.unlink()
    return (batches if send else None), had_idle


def _send_locked(
    adapter: WorkflowCli,
    meta_path: Path,
    accepted: AcceptedHook,
    project: Path,
    workflow: str,
    lane: str,
    named_run: str,
    *,
    folder: Path,
    project_cwd: Path | None,
    take_wakes: bool,
    wake_idle: bool = False,
    deadline: float = math.inf,
) -> tuple[bool, bool, bool, bool]:
    """Reload under the send lock; return sent, retryable, idle and ending."""
    from ge_cli import _push
    from ge_cli import _workflow_state as state
    from ge_cli._entry import notice_marker
    from ge_cli._workflow_batches import Destination, UploadFailed

    project = project if project_cwd is None else project_cwd
    settings = state.Settings.read(adapter)
    connection = state.connection(project, settings)
    resolved, current_workflow = connection.project, connection.workflow
    if current_workflow != workflow:
        return False, False, False, False
    meta = _load_meta(meta_path, adapter, accepted, resolved, workflow, lane, named_run)
    run = _run_dict(meta)
    lead_file = Path(meta["file"])
    lead = _session(
        adapter,
        accepted.root,
        lead_file,
        resolved,
        workflow,
        run,
        accepted.session_id,
        settings.seat,
        folder=folder,
    )
    if (cut_at := lead.row.get("done_at")) is not None:
        meta.update(done=True, done_at=cut_at)
    batches: list[list[str]] = []
    had_idle = wake_idle
    if take_wakes:
        taken = _take_wakes(folder, meta_path, meta, lead, adapter)
        if taken is None:
            return False, False, False, False
        taken_batches, had_idle = taken
        if taken_batches is None:
            return False, False, had_idle, False
        batches = taken_batches
    latest = state.Settings.read(adapter)
    if latest != settings:
        settings = latest
        connection = state.connection(project, settings)
        resolved, workflow = connection.project, connection.workflow
        if workflow != lead.row["workflow_id"]:
            return False, False, had_idle, False
        if not lead.started and lead.row.get("seat") != settings.seat:
            lead.save(seat=settings.seat)
    periods = settings.periods(resolved)
    if periods.off:
        return False, False, had_idle, False
    if (
        not take_wakes
        and not had_idle
        and not lead.row.get("ending")
        and not meta.get("end_pending")
    ):
        return False, False, had_idle, False
    auth: state.Credentials | None = None
    try:
        auth = connection.credentials()
        url = connection.endpoint(auth)
    except _push.PushRefused as exc:
        message = auth.redact(str(exc)) if auth is not None else str(exc)
        lead.error(UploadFailed(message))
        return False, False, had_idle, False
    try:
        client = _push.client()
    except Exception as exc:
        # Only the type: httpx's text can hold part of a proxy password.
        lead.error(
            UploadFailed(
                f"could not make the HTTP client ({type(exc).__name__}); "
                "check your proxy and certificate variables"
            )
        )
        return False, False, had_idle, False
    if math.isfinite(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            client.close()
            return False, False, had_idle, False
        client.timeout = httpx.Timeout(remaining)
    with client:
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
            notice_marker(adapter.name, accepted.session_id),
        )
        retryable = _cut_and_flush(meta_path, meta, lead, target, batches)
    return True, retryable, had_idle, bool(lead.row.get("ending"))


def _retry_final_send(
    adapter: WorkflowCli,
    meta_path: Path,
    accepted: AcceptedHook,
    project: Path,
    workflow: str,
    lane: str,
    named_run: str,
    *,
    folder: Path,
    deadline: float,
    project_cwd: Path | None,
    had_idle: bool,
) -> None:
    """Retry a failed final send with bounded backoff outside the send lock."""
    import fcntl

    with (folder / "retry").open("a") as retry_lock:
        try:
            fcntl.flock(retry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for delay in _END_RETRY_DELAYS:
            if time.monotonic() + delay > deadline:
                break
            # polling-allowed: retry _retry_final_send failure-only backoff after end
            time.sleep(delay)
            with (folder / "send").open("a") as sender:
                fcntl.flock(sender, fcntl.LOCK_EX)
                sent, retryable, _, _ = _send_locked(
                    adapter,
                    meta_path,
                    accepted,
                    project,
                    workflow,
                    lane,
                    named_run,
                    folder=folder,
                    project_cwd=project_cwd,
                    take_wakes=False,
                    wake_idle=had_idle,
                    deadline=deadline,
                )
            if not sent or not retryable:
                break


def _enqueue(
    adapter: WorkflowCli,
    meta_path: Path,
    accepted: AcceptedHook,
    project: Path,
    workflow: str,
    lane: str,
    named_run: str,
    *,
    local: bool,
    wait: bool = False,
    project_cwd: Path | None = None,
) -> None:
    """Leave a wake before electing one sender and at most one waiter per lead."""
    import fcntl

    from ge_cli import _workflow_state as state

    deadline = time.monotonic() + _WAIT_RETRY_BUDGET_SECONDS if wait else math.inf
    folder = state.lead_folder(meta_path)
    wake = folder / f"{time.time_ns()}-{uuid4()}.wake"
    state.write_state(
        wake,
        {
            **accepted.wake,
            "local": local,
            "at": time.time(),
            "file": str(accepted.file),
            "root": str(accepted.root),
        },
    )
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
        sent, retryable, had_idle, ending = _send_locked(
            adapter,
            meta_path,
            accepted,
            project,
            workflow,
            lane,
            named_run,
            folder=folder,
            project_cwd=project_cwd,
            take_wakes=True,
            deadline=deadline,
        )
    if sent and retryable and (ending or had_idle):
        _retry_final_send(
            adapter,
            meta_path,
            accepted,
            project,
            workflow,
            lane,
            named_run,
            folder=folder,
            deadline=deadline,
            project_cwd=project_cwd,
            had_idle=had_idle,
        )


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
    if not settings.has_key(workflow):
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
    named_run = state.run_name()
    lane = state.run_lane(connection, adapter.name, accepted.session_id, named_run)
    meta_path = state.lead_path(
        workflow, lane, adapter.name, accepted.session_id, named_run=named_run
    )
    meta = _load_meta(meta_path, adapter, accepted, project, workflow, lane, named_run)
    lead = _session(
        adapter,
        accepted.root,
        Path(meta["file"]),
        project,
        workflow,
        _run_dict(meta),
        accepted.session_id,
        settings.seat,
        folder=state.lead_folder(meta_path),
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
        meta_path,
        accepted,
        project,
        workflow,
        lane,
        named_run,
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
