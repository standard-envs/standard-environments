"""Push a run recorded elsewhere into a workflow's deposit, then end it."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any, ClassVar
from uuid import uuid4

import httpx
import typer

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli._workflow_batches import Destination, Session, UploadFailed
from ge_cli._workflow_cli import WORKFLOW_CLIS, _codex_parent
from ge_cli._workflow_upload import _build_scrubber, _parents_first, _state_path
from ge_cli_core.claude_code_projection import _instant
from ge_cli_core.harbor.safe_read import open_confined_bytes


@dataclass
class _Target(Destination):
    """A destination that keeps whether each batch it sent made the run."""

    # A wrong or empty file must not make a session, or a run.
    starts_empty: ClassVar[bool] = False
    made: list[bool] = field(default_factory=list)
    traced: bool = False

    def check_periods(self) -> None:
        """A traced session is watched as tracing watches it. A log sent whole has no
        switch to watch: the CLI's settings file bounds its hooks, not this command."""
        if self.traced:
            super().check_periods()

    def post(self, route: str, body: dict[str, Any]) -> httpx.Response:
        """Send as the live uploader does, noting the receipt's `new_run`."""
        response = super().post(route, body)
        # Review, invalid: "an older API has no `new_run`". This command's API
        # ships with it or before it; without one, `run_push` says one wrong
        # sentence and the run is still pushed.
        if route == "batches" and response.status_code == 200:
            self.made.append(response.json().get("new_run") is True)
        return response


def _agent(path: Path) -> str | None:
    """The CLI whose own layout holds this log, or None for any other file."""
    parts = path.parts
    if parts[-3:-2] == ("projects",):
        return "claude-code"
    if "sessions" in parts and path.name.startswith("rollout-"):
        return "codex"
    below = parts[-4:-2] == ("agent", "sessions")
    # A log straight in that folder carries Pi's own name, <time>_<session id>.
    if below or (parts[-3:-1] == ("agent", "sessions") and "_" in path.stem):
        return "pi"
    if parts[-5:-4] == ("brain",) and path.stem in ("transcript", "transcript_full"):
        return "antigravity"
    if parts[-3:-2] == ("agent-transcripts",) and path.stem == parts[-2]:
        return "grok"
    return None


def _session_id(cli: str, path: Path, root: Path) -> str:
    """The id the CLI's live hooks give the session this log belongs to."""
    if cli == "antigravity":
        if path.parts[-5:-4] != ("brain",):
            raise _push.PushRefused(f"{path}: not in its brain/<conversation> folder")
        return path.parts[-4]
    if cli not in ("codex", "pi"):
        return path.stem
    with open_confined_bytes(path, root=root) as stream:
        first = stream.readline()
    try:
        record = json.loads(first)
        return str(record["payload"]["id"] if cli == "codex" else record["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise _push.PushRefused(f"{path}: not a {cli} session log") from exc


def _lead_of(file: Path) -> Path | None:
    """The lead's log beside this one, if Claude Code keeps this one as its sub-agent's
    or workflow's: `<lead>/subagents/`, or `workflows/wf_*/` below that."""
    for folder in (file.parent, file.parent.parent.parent):
        if folder.name == "subagents":
            return folder.parent.with_name(f"{folder.parent.name}.jsonl")
    return None


def _found(paths: Iterable[Path], cli: str | None) -> dict[tuple[str, str], list]:
    """Each session's `(root, log)` pairs by CLI and session id, oldest log first."""
    found: dict[tuple[str, str], list[tuple[Path, Path]]] = {}
    seen: set[Path] = set()
    listed: list[tuple[Path, Path, Path]] = []
    for given in paths:
        # Review, invalid: "a given link is followed". The person typed that path, as
        # with `cat`; a link found below a given folder is listed and then refused.
        given = given.expanduser().resolve()
        if given.is_dir():
            root, files = given, sorted(given.rglob("*.jsonl"))
        elif given.is_file():
            root, files = given.parent, [given]
        else:
            raise _push.PushRefused(f"{given}: no such file or folder")
        listed += [(given, root, file) for file in files]
    every = {file for _, _, file in listed}
    for given, root, file in listed:
        lead = _lead_of(file)
        if lead and (_agent(lead) or cli) == "claude-code":
            # Claude's reader takes these from beside their lead; alone, one would
            # go up as a second session.
            if lead in every:
                continue
            raise _push.PushRefused(
                f"{file}: a sub-agent's log. Give its lead's log, {lead.name}, or the "
                "folder that holds it."
            )
        # `--cli` also picks the connection, so it names only a log whose path doesn't.
        agent = _agent(file) or cli
        if agent is None and file == given:
            raise _push.PushRefused(f"{given}: unknown layout; pass --cli")
        if agent is None or file in seen:
            continue
        seen.add(file)
        logs = found.setdefault((agent, _session_id(agent, file, root)), [])
        logs.append((root, file))
    for (agent, name), logs in found.items():
        # One root that holds all of a session's logs, however each one was named.
        root = Path(os.path.commonpath([root for root, _ in logs]))
        logs[:] = [(root, file) for _, file in logs]
        if agent == "antigravity":
            # One conversation's full log holds what its short one cuts.
            logs[:] = [log for log in logs if log[1].stem == "transcript_full"] or logs
        # Only Codex writes a session into a further file, on a rewind.
        if agent == "codex":
            # Rollout names begin with their start time, so a further log reads last.
            logs.sort(key=lambda log: log[1].name)
        elif len(logs) > 1:
            both = " and ".join(str(file) for _, file in logs[:2])
            raise _push.PushRefused(f"two logs of {agent} session {name}: {both}")
    return found


def _saved(
    workflow: str, run: dict[str, str], cli: str, name: str
) -> tuple[Path, dict[str, Any]] | None:
    """What live tracing on this machine saved of a session in this run, and where."""
    path = _state_path(cli, workflow, run, name)
    try:
        return path, json.loads(path.read_text())
    except FileNotFoundError:
        return None


def _split(workflow: str, run: dict[str, str], cli: str, name: str) -> bool:
    """Whether tracing here saw `se workflow done` split this session over more than
    one run, *run* among them."""
    # Review, invalid: "a named run's lead record is missed". `done` cuts only an
    # unnamed run (`_cut_and_flush`), so a named run's record never shows a split.
    path = state.lead_path(workflow, run.get("lane", "default"), cli, name)
    try:
        lead = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    runs = [ended for ended, _ in lead.get("closed", [])] + [lead["run"]]
    return len(runs) > 1 and run["run"] in runs


def _histories(
    parents: dict[tuple[str, str], str | None],
    saved: Callable[[str, str], tuple[Path, dict[str, Any]] | None],
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[tuple[str, str]]]:
    """What tracing saved for each session or the nearest one above it, and the sessions
    whose way up leaves the pushed logs before anything saved."""
    histories, lost = {}, []
    for cli, name in parents:
        above: str | None = name
        walked: set[str] = set()
        while above and above not in walked:
            walked.add(above)
            if kept := saved(cli, above):
                histories[cli, name] = kept[1]
                break
            if (cli, above) not in parents:
                lost.append((cli, name))
                break
            above = parents[cli, above]
    return histories, lost


def _in_order(
    starts: dict[tuple[str, str], datetime | None],
    parents: dict[tuple[str, str], str | None],
) -> list[tuple[str, str]]:
    """Oldest first, so the run page lists the sessions as they began, but each one
    after its parent, whose turns bound what of it may be sent."""
    ordered: dict[tuple[str, str], None] = {}
    for one in sorted(starts, key=lambda one: (not starts[one], starts[one] or 0)):
        chain: list[tuple[str, str]] = []
        while one in starts and one not in ordered and one not in chain:
            chain.append(one)
            one = (one[0], parents[one] or "")  # no session has an empty id
        ordered.update(dict.fromkeys(reversed(chain)))
    return list(ordered)


def _group(
    logs: list,
    name: str,
    staging: Path,
    target: _Target,
    names: dict,
    saved: Callable[[str], tuple[Path, dict] | None] = lambda name: None,
    parent: str | None = None,
) -> list[tuple[Session, bytes]]:
    """One session with its bytes, and for Claude Code its sub-agents'. A session
    that *saved* knows is read as tracing read it, any other as its log stands."""
    cli = target.cli.name

    def session(root: Path, file: Path, name: str) -> Session:
        """A session to send from its start."""
        path = staging / f"{uuid4().hex}.json"
        row = dict(cli=cli, session=name, seat=None, last_batch=0, last_step_id=0)
        row.update(Session.INITIAL_CURSOR)
        traced = saved(name)
        if traced:
            was, row = traced
            # What Grok's hooks kept beside its state, copied so that theirs stays.
            for part in ("results", "cancels"):
                if (kept := was.with_suffix("") / part).is_dir():
                    shutil.copytree(kept, path.with_suffix("") / part)
        made = Session(path, file, root, {**row, **names})
        if traced and state.reset_time(target.periods) is None:
            # Tracing's own way of reading from the start again. After a repair only
            # its saved place says what the server holds, so that one stays.
            if made.started:
                # A fork's copy that tracing sent stays in: the server counted it.
                made.row.setdefault("copy_end", 0)
            made.row.update(last_batch=0, last_step_id=0, pending=None)
            made.reset_position(target, rewind=True)
        return made

    root, file = logs[-1]
    lead = session(root, file, name)
    if parent:
        lead.row["parent_session"] = parent
    if cli == "claude-code" or saved(name):
        files = [log.relative_to(root).as_posix() for _, log in logs]
        lead.row.update(ending=True, stopped={}, files={name: files})
        return target.cli.read_group(lead, target, session)
    # A rewound Codex thread's further log is read as the rest of the first.
    lead.earlier = tuple(log for _, log in logs[:-1])
    data = lead.read()
    if cli == "codex" and (own := _codex_parent(data)):
        lead.row["parent_session"] = own
    return [(lead, data)]


def _earliest(cli: str, group: list[tuple[Session, bytes]]) -> datetime | None:
    """The first step time in these logs, as their converter reads it."""
    project = WORKFLOW_CLIS[cli].project_session
    # A time nothing can read is sent as it is, as live tracing does, and dates nothing.
    times = [
        at
        for _, data in group
        for step in project(data, force=True).steps
        if (at := _instant(step.get("timestamp"))) is not None
    ]
    return datetime.fromtimestamp(min(times), UTC) if times else None


def _send(
    client: httpx.Client,
    url: str,
    auth: state.Credentials,
    found: dict[tuple[str, str], list],
    workflow: str,
    run: dict[str, str],
    seat: str | None,
) -> tuple[dict[str, int], list[bool], list[tuple[str, str]], list[str]]:
    """Send every session and count them by CLI; a failed batch stops the push. Also
    name those sent whole that tracing may have bounded, and those it held back."""
    counts: dict[str, int] = {}
    made: list[bool] = []
    mask = _build_scrubber(*auth.secrets)
    cache = Path.home() / ".cache" / "general-environments" / "tmp"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="se-workflow-", dir=cache) as folder:
        # A state folder of its own: `done` never takes a pushed session as this
        # project's last, and tracing-off periods apply only to sessions it traced.
        staging = Path(folder)
        periods = state.off_periods(staging)
        # A seat nobody gave leaves the one tracing saved.
        names = dict(project=folder, **run, **({} if seat is None else {"seat": seat}))
        targets = {
            cli: _Target(
                client,
                url,
                auth.key,
                mask,
                staging,
                dict(run),
                periods,
                WORKFLOW_CLIS[cli],
                made=made,
            )
            for cli, _ in found
        }

        def read(
            one: tuple[str, str], target: _Target, **traced: Any
        ) -> list[tuple[Session, bytes]]:
            """Read one session, so only one is held in memory at a time."""
            return _group(found[one], one[1], staging, target, names, **traced)

        starts, parents = {}, {}
        for one in found:
            group = read(one, targets[one[0]])
            starts[one] = _earliest(one[0], group)
            # Antigravity's logs name no parent; what its hooks saved of them does.
            kept = _saved(workflow, run, *one)
            parents[one] = group[0][0].row.get("parent_session") or (
                kept[1].get("parent_session") if kept else None
            )
        # Over all logs at once: a session may list before the one that started it.
        histories, lost = _histories(parents, partial(_saved, workflow, run))
        traced = {}
        for one, row in histories.items():
            project = Path(row["project"])
            # As tracing counts them: the project's switches and the CLI's settings.
            periods = state.Settings.read(WORKFLOW_CLIS[one[0]]).periods(project)
            if periods.damaged:
                file = found[one][-1][1]
                raise _push.PushRefused(f"{file}: {state.HISTORY_REPAIR}")
            traced[one] = replace(
                targets[one[0]], project=project, periods=periods, traced=True
            )
        # Sent into one of its runs, a split session would repeat the other's part.
        split = set()
        for cli, name in found:
            up: str | None = name
            walked: set[str] = set()
            while up and up not in walked:
                walked.add(up)
                if _split(workflow, run, cli, up):
                    split.add((cli, name))
                    break
                up = parents.get((cli, up))
        # `starts` was read with no off periods, so where tracing had some, a session's
        # first time may be private: it orders the sessions here and is never sent.
        known = [
            at
            for one, at in starts.items()
            if at
            and one not in split
            and not (one in traced and traced[one].periods.boundaries)
        ]
        if known:
            for target in targets.values():
                target.run["started_at"] = min(known).astimezone(UTC).isoformat()
        sent: dict[tuple[str, str], Session] = {}
        held: list[str] = []
        empty: list[str] = []
        for one in _in_order(starts, parents):
            cli = one[0]
            if one in split:
                held.append(
                    f"{cli} session {one[1]} was not sent: `se workflow done` split "
                    "its work over more than one run, and a push could store part of "
                    "it twice."
                )
                continue
            if one in traced:
                target = traced[one]
                saved = partial(_saved, workflow, run, cli)
                parent = parents[one]
                group = read(one, target, saved=saved, parent=parent)
            else:
                target, group = targets[cli], read(one, targets[cli])
            # A parent's turns bound what tracing would show of its sub-agents.
            for session, data in _parents_first(group):
                parent = session.row.get("parent_session")
                above = sent.get((cli, parent)) if parent else None
                if parent and target.periods.boundaries:
                    if above is None:
                        # Nothing says which of its turns were private.
                        held.append(
                            f"{cli} session {session.row['session']} was started, "
                            "directly or further up, by a session that is not among "
                            "these files, so nothing of it was sent. Push it with that "
                            "session's log."
                        )
                        continue
                    carried = above.row.get("carried")
                    session.parent_turns = (carried or {}).get("turns") or []
                if target.cli.prepare_read is not None:
                    data = target.cli.prepare_read(
                        above or session, session, target, data
                    )
                try:
                    session.send(
                        target, data, final_at=len(data), force=True, batches=[]
                    )
                except UploadFailed as exc:
                    raise _push.PushRefused(f"{session.file}: {exc}") from exc
                sent[cli, session.row["session"]] = session
                if session.started:
                    counts[cli] = counts.get(cli, 0) + 1
                else:
                    empty.append(
                        f"{session.file}: no step to send, so nothing of it was sent."
                    )
    if held and not counts:
        raise _push.PushRefused("\n".join(held))
    return counts, made, lost, held + empty


def _traced_lane(connection: state.Connection, agents: set[str]) -> str:
    """Tracing's lane for these CLIs' logs, or the connection's if theirs differ."""
    lanes = set()
    for agent in agents:
        # Review, not built: a broken file of an agent `--cli` did not name stops the
        # push. It takes a hand-edited file and a `--cli` against the log's own path.
        own = state.Settings.read(WORKFLOW_CLIS[agent])
        lanes.add(state.configured_lane(connection._replace(settings=own))[0])
    return lanes.pop() if len(lanes) == 1 else state.configured_lane(connection)[0]


def push(
    paths: Annotated[
        list[Path], typer.Argument(help="Saved run folders or session log files.")
    ],
    run: Annotated[str, typer.Option("--run", help="The run's name.")],
    lane: Annotated[
        str | None,
        typer.Option(help="The run's lane. Left out, the one a new traced run takes."),
    ] = None,
    seat: Annotated[
        str | None, typer.Option(help="The seat of every session pushed.")
    ] = None,
    cli: Annotated[
        str | None,
        typer.Option(
            help=f"Who wrote the logs: {', '.join(WORKFLOW_CLIS)}. Read from their "
            "folders when left out."
        ),
    ] = None,
    run_ended: Annotated[
        bool, typer.Option("--run-ended", help="Also send the run-ended event.")
    ] = False,
) -> None:
    """Push a run recorded elsewhere and end it. Files go whole, tracing off or not,
    unless this computer traced the session (or one above it) into that run."""
    from ge_cli._workflow import _single_connection

    # Trimmed as tracing's are: under other names its saved history is not found, and
    # a log goes whole into the run the server's trimming leads to.
    run, lane = state.trimmed(run), state.trimmed(lane)
    try:
        if not run:
            raise _push.PushRefused("--run is empty: give the run's name")
        if cli is not None and cli not in WORKFLOW_CLIS:
            raise _push.PushRefused(f"--cli is one of: {', '.join(WORKFLOW_CLIS)}")
        # The workflow, address and key `done` and `pull` would use.
        connection, auth = _single_connection(cli)
        workflow_id = connection.workflow
        url = connection.endpoint(auth)
        found = _found(paths, cli)
        if not found:
            raise _push.PushRefused("no session logs found")
        lane = lane or _traced_lane(connection, {agent for agent, _ in found})
        # Review, invalid: "`--lane default` is dropped". No lane reads as `default`, on
        # the server and in our keys.
        names = {"run": run} | ({} if lane == "default" else {"lane": lane})
        with _push.client() as client:
            counts, made, lost, held = _send(
                client, url, auth, found, workflow_id, names, seat
            )
            event = {"type": "workflow.run.ended", "version": 1} if run_ended else {}
            # Review, invalid: "don't end the run when no batch was sent". Ending is the
            # command (ADR-0094, decision 2), and a later `--run-ended` push sends
            # nothing new yet must reach here. An ended run keeps the end it has.
            response = client.post(
                f"{url}/end",
                headers=state.workflow_headers(auth.key),
                json={**event, **names},
            )
        if response.status_code == 404 and not made:
            raise _push.PushRefused(
                "nothing to send: the logs are empty, or it was said while tracing "
                "was off"
            )
        if response.status_code != 200:
            raise _push.PushRefused(f"platform refused end ({response.status_code})")
        run_id = response.json().get("run_id")
    except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    sent = ", ".join(f"{name} {count}" for name, count in counts.items())
    typer.echo(f"Pushed {sum(counts.values())} sessions to run {run}: {sent or 'none'}")
    for line in held:
        typer.echo(line)
    for agent, name in lost:
        typer.echo(
            f"{agent} session {name} was started, directly or further up, by a session "
            "that is not among these files, so times when tracing was off can't be "
            "left out of it."
        )
    if made and not made[0]:
        typer.echo(
            f"The lane already had a run named {run}, from live tracing or an earlier "
            "push: the sessions went into it."
        )
    typer.echo(
        "Ended the run and sent the run-ended event."
        if run_ended
        else "Ended the run; no event was sent. Add --run-ended to send it."
    )
    typer.echo(f"Once the site has saved it: se workflow pull {run_id}")
