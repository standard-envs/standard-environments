"""Push a run recorded elsewhere into a workflow's deposit, then end it."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import httpx
import typer

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli._workflow_batches import Destination, Session, UploadFailed
from ge_cli._workflow_cli import WORKFLOW_CLIS, _codex_parent
from ge_cli._workflow_upload import _build_scrubber
from ge_cli_core.claude_code_projection import _instant
from ge_cli_core.harbor.safe_read import open_confined_bytes


@dataclass
class _Target(Destination):
    """A destination that keeps whether each batch it sent made the run."""

    made: list[bool] = field(default_factory=list)

    def post(self, route: str, body: dict[str, Any]) -> httpx.Response:
        """Send as the live uploader does, noting the receipt's `new_run`."""
        response = super().post(route, body)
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
    if parts[-4:-2] == ("agent", "sessions"):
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


def _found(paths: Iterable[Path], cli: str | None) -> dict[tuple[str, str], list]:
    """Each session's `(root, log)` pairs by CLI and session id, oldest log first."""
    found: dict[tuple[str, str], list[tuple[Path, Path]]] = {}
    seen: set[Path] = set()
    for given in paths:
        given = given.expanduser().resolve()
        if given.is_dir():
            root, files = given, sorted(given.rglob("*.jsonl"))
        elif given.is_file():
            root, files = given.parent, [given]
        else:
            raise _push.PushRefused(f"{given}: no such file or folder")
        for file in files:
            agent = cli or _agent(file)
            if agent is None and file == given:
                raise _push.PushRefused(f"{given}: unknown layout; pass --cli")
            # Claude's reader takes each lead's sub-agents from beside it.
            sub = cli == "claude-code" and "subagents" in file.relative_to(root).parts
            if agent is None or sub or file in seen:
                continue
            seen.add(file)
            logs = found.setdefault((agent, _session_id(agent, file, root)), [])
            logs.append((root, file))
    for (agent, name), logs in found.items():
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


def _group(
    logs: list, name: str, staging: Path, target: _Target, names: dict
) -> list[tuple[Session, bytes]]:
    """One session with its bytes, and for Claude Code its sub-agents'."""
    cli = target.cli.name

    def session(root: Path, file: Path, name: str) -> Session:
        """A session nothing was sent of yet; the server says what it holds."""
        row = dict(names, cli=cli, session=name, last_batch=0, last_step_id=0)
        row.update(Session.INITIAL_CURSOR)
        return Session(staging / f"{uuid4().hex}.json", file, root, row)

    root, file = logs[-1]
    lead = session(root, file, name)
    if cli == "claude-code":
        lead.row.update(ending=True, stopped={})
        return target.cli.read_group(lead, target, session)
    # A rewound Codex thread's further log is read as the rest of the first.
    lead.earlier = tuple(log for _, log in logs[:-1])
    data = lead.read()
    if cli == "codex" and (parent := _codex_parent(data)):
        lead.row["parent_session"] = parent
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
    key: str,
    login_key: str,
    found: dict[tuple[str, str], list],
    run: dict[str, str],
    seat: str | None,
) -> tuple[dict[str, int], list[bool]]:
    """Send every session and count them by CLI; a failed batch stops the push."""
    counts: dict[str, int] = {}
    made: list[bool] = []
    mask = _build_scrubber(login_key, key)
    cache = Path.home() / ".cache" / "general-environments" / "tmp"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="se-workflow-", dir=cache) as folder:
        # A state folder of its own: `done` never takes a pushed session as this
        # project's last, and no tracing-off period applies to files named by hand.
        staging = Path(folder)
        periods = state.off_periods(staging)
        names = dict(project=folder, seat=seat, **run)
        targets = {
            cli: _Target(
                client,
                url,
                key,
                mask,
                staging,
                dict(run),
                periods,
                WORKFLOW_CLIS[cli],
                made=made,
            )
            for cli, _ in found
        }

        def read(one: tuple[str, str]) -> list[tuple[Session, bytes]]:
            """Read one session, so only one is held in memory at a time."""
            return _group(found[one], one[1], staging, targets[one[0]], names)

        starts = {one: _earliest(one[0], read(one)) for one in found}
        known = [at for at in starts.values() if at]
        if known:
            for target in targets.values():
                target.run["started_at"] = min(known).astimezone(UTC).isoformat()
        # Oldest first, so the run page lists the sessions as they began.
        for one in sorted(found, key=lambda one: (not starts[one], starts[one] or 0)):
            # Review note: no `_parents_first` or `parent_turns` on purpose. A parent's
            # turns only bound what a tracing-off period hides; `periods` holds none.
            for session, data in read(one):
                try:
                    session.send(
                        targets[one[0]],
                        data,
                        final_at=len(data),
                        force=True,
                        batches=[],
                    )
                except UploadFailed as exc:
                    raise _push.PushRefused(f"{session.file}: {exc}") from exc
                counts[one[0]] = counts.get(one[0], 0) + 1
    return counts, made


def push(
    paths: Annotated[
        list[Path], typer.Argument(help="Saved run folders or session log files.")
    ],
    run: Annotated[str, typer.Option("--run", help="The run's name.")],
    lane: Annotated[str | None, typer.Option(help="The run's lane.")] = None,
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
    """Push a run recorded elsewhere and end it. Files named here are sent whole,
    also what was said while tracing was off."""
    from ge_cli._workflow import _connection, _workflow_endpoint

    names = {"run": run, "lane": lane} if lane else {"run": run}
    try:
        if cli is not None and cli not in WORKFLOW_CLIS:
            raise _push.PushRefused(f"--cli is one of: {', '.join(WORKFLOW_CLIS)}")
        _, workflow_id = _connection()
        url, _ = _workflow_endpoint(workflow_id)
        key = state.key_path(workflow_id).read_text().strip()
        found = _found(paths, cli)
        if not found:
            raise _push.PushRefused("no session logs found")
        login_key = _push.load_login().key
        with _push.client() as client:
            counts, made = _send(client, url, key, login_key, found, names, seat)
            event = {"type": "workflow.run.ended", "version": 1} if run_ended else {}
            response = client.post(
                f"{url}/end",
                headers=state.workflow_headers(key),
                json={**event, **names},
            )
        if response.status_code != 200:
            raise _push.PushRefused(f"platform refused end ({response.status_code})")
        run_id = response.json().get("run_id")
    except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    sent = ", ".join(f"{name} {count}" for name, count in counts.items())
    typer.echo(f"Pushed {sum(counts.values())} sessions to run {run}: {sent}")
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
