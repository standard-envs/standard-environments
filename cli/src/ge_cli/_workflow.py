"""Connect a project to a workflow and manage its live run."""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
import typer

from ge_cli import COMMAND, _push
from ge_cli import _workflow_state as state
from ge_cli._workflow_cli import WORKFLOW_CLIS, run_end_instruction
from ge_cli._workflow_push import push
from ge_cli_core.harbor.safe_read import _open_dir_nofollow
from ge_cli_core.scrubber import scrub
from ge_cli_core.team import linked_path
from ge_cli_core.workflow_names import clean_lane
from ge_cli_core.workflow_outcomes import WorkflowOutcomes

_INSTALLERS = {
    name: row.add_hooks for name, row in WORKFLOW_CLIS.items() if row.add_hooks
}

app = typer.Typer(help="Connect and manage live agent workflows.", no_args_is_help=True)


@app.callback()
def _check_platform() -> None:
    """Refuse workflow commands where project configuration is unsupported."""
    try:
        state.require_supported()
    except state.WorkflowUnsupportedPlatform as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc


def _connections(
    cli: str | None, *, errors: dict[str, str] | None = None
) -> list[state.Connection]:
    """Collect independent CLI errors for status and stop at the first for done."""
    if cli is not None and cli not in WORKFLOW_CLIS:
        raise _push.PushRefused(f"Choose --cli from {', '.join(WORKFLOW_CLIS)}")
    connections = []
    uses_project = False
    for name, row in WORKFLOW_CLIS.items():
        if cli is not None and name != cli:
            continue
        try:
            file = state.Settings.read(row)
            if file.changed is None:
                uses_project = True
            else:
                connections.append(_connection(file))
        except (OSError, _push.PushRefused) as exc:
            if errors is None:
                raise _push.PushRefused(str(exc)) from exc
            errors[name] = str(exc)
    if uses_project:
        # Include the shared project once when any selected CLI falls back to it.
        try:
            connections.insert(0, _connection())
        except _push.PushRefused:
            if not connections and not errors:
                raise
    return connections


def _connection(file: state.Settings | None = None) -> state.Connection:
    """Resolve the workflow without exposing malformed configuration values."""
    try:
        return state.connection(Path.cwd(), file)
    except (state.WorkflowConfigLink, state.WorkflowUnsupportedPlatform) as exc:
        raise _push.PushRefused(str(exc)) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if file:
            raise _push.PushRefused("Missing or invalid workflow_id") from exc
        raise _push.PushRefused("no workflow connected in this project") from exc


def _private_write(path: Path, content: str) -> None:
    """Write an owner-readable file without following a destination symlink."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(content)


def _workflow_endpoint(workflow: str, *, key_stdin: bool) -> tuple[str, str]:
    """Return the checked API address to connect *workflow* at, and the environment's
    key when it is the one to connect with."""
    key, address = state.environment_pair()
    if key and not (key_stdin and address):
        state.check_environment(address, workflow)
        state.workflow_url(address, workflow)
        return address.rstrip("/"), key
    try:
        login = _push.load_login()
    except _push.PushRefused as exc:
        raise _push.PushRefused(
            f"Sign in first with `{COMMAND} auth --url https://<site>/api/ge`."
        ) from exc
    state.check_environment(login.url, workflow)
    state.workflow_url(login.url, workflow)
    return login.url.rstrip("/"), ""


class _OtherWorkflowsKey(_push.PushRefused):
    """The key does not open the workflow it was tried on."""


def _display_name(name: str) -> str:
    """Replace unprintable characters before printing a server workflow name."""
    return "".join(ch if ch.isprintable() else " " for ch in name.strip())


def _not_our_api(address: str) -> _push.PushRefused:
    """The refusal for an answer no Standard Environments API gives."""
    return _push.PushRefused(
        f"{address} is not a Standard Environments API, or the server is too old "
        "to verify workflow connections."
    )


def _ask(url: str, address: str, key: str) -> object:
    """Return the server's JSON answer to *key*, or say what is wrong with either."""
    try:
        with _push.client() as client:
            response = client.get(url, headers=state.workflow_headers(key))
    except (httpx.HTTPError, httpx.InvalidURL, ImportError, OSError, ValueError) as exc:
        raise _push.PushRefused(f"Could not reach {address}.") from exc

    status = response.status_code
    if status == 401:
        raise _push.PushRefused(
            "The workflow API key was not accepted and may be invalid, revoked "
            "or expired."
        )
    if status == 403:
        # Review #4437: "Settings > API keys" is the page. Its form sends no
        # workflow ID; only a direct API call can set one.
        raise _OtherWorkflowsKey(
            "The workflow is missing or the key does not match it. Check the "
            "workflow's name or ID and create a new key for that workflow. A key "
            "made under Settings > API keys belongs to no workflow."
        )
    if status in (404, 405) or 300 <= status < 400:
        raise _not_our_api(address)
    if status != 200:
        raise _push.PushRefused(
            f"{address} failed to verify this workflow (HTTP {status})."
        )
    try:
        return response.json()
    except ValueError as exc:
        raise _not_our_api(address) from exc


def _verify_workflow(url: str, address: str, workflow_id: str, key: str) -> str:
    """Verify the address, key and workflow with the server and return its name."""
    payload = _ask(url, address, key)
    if not isinstance(payload, dict) or payload.get("workflow_id") != workflow_id:
        raise _not_our_api(address)
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _not_our_api(address)
    return _display_name(name.replace(key, "[redacted]"))


def _workflow_named(name: str, base_url: str, address: str, key: str) -> str:
    """Return the ID of the workflow called *name* that *key* opens."""
    folders = _ask(state.api_url(base_url, "trace-folders"), address, key)
    if not isinstance(folders, list):
        raise _not_our_api(address)
    try:
        # The API trims a name when it is saved, so the two compare as they are.
        found = [str(UUID(f["folder_id"])) for f in folders if f["name"] == name]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise _not_our_api(address) from exc
    if not found:
        raise _push.PushRefused(
            f'No workflow named "{_display_name(name)}" is open to this key. Copy '
            "the name from the Workflows page."
        )
    # A workflow shared with the key's owner can have the same name as their own.
    for workflow_id in found[:-1]:
        with suppress(_OtherWorkflowsKey):
            url = state.workflow_url(base_url, workflow_id)
            _verify_workflow(url, address, workflow_id, key)
            return workflow_id
    return found[-1]


def _replace_settings(path: Path, content: str) -> None:
    """Replace a user's settings file whole, keeping its link and its permissions."""
    path = path.resolve()
    before = path.read_text() if path.exists() else None
    if content == before:
        return
    mode = 0o600 if before is None else path.stat().st_mode & 0o777
    state.replace_file(path, content, mode=mode)


def _save_project(
    project: Path,
    path: Path,
    key_path: Path,
    key: str | None,
    workflow_id: str,
    lane: str | None,
) -> None:
    """Save a project connection, with any *key*, and close its private interval."""
    with state.tracing_switch(project, off=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        dir_fd = _open_dir_nofollow(path.parent, path=path, label=str(path.parent))
        try:
            flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path.name, flags, 0o666, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
        with os.fdopen(fd, "w") as handle:
            if key:
                _private_write(key_path, key)
            handle.seek(0)
            handle.truncate()
            saved = {"workflow_id": workflow_id} | ({"lane": lane} if lane else {})
            json.dump(saved, handle)
            handle.write("\n")


def _checked_settings(
    name: str, key: str, workflow_id: str, base_url: str
) -> state.Settings:
    """Read the current defaults and refuse to reassign an inline key."""
    file = state.Settings.read(WORKFLOW_CLIS[name])
    if file.key and (
        file.key != key
        or file.data.get("workflow_id") != workflow_id
        or file.data.get("api_url", "").rstrip("/") != base_url
    ):
        raise _push.PushRefused(
            f"Remove or update api_key privately in {file.path} first"
        )
    return file


@app.command()
def connect(
    workflow: Annotated[
        str,
        typer.Argument(help="The workflow's name, quoted if it has spaces, or its ID."),
    ],
    key_stdin: bool = typer.Option(
        False, "--key-stdin", help="Read the key from stdin."
    ),
    all_projects: Annotated[
        bool,
        typer.Option(
            "--all-projects",
            help="Set the default for each selected CLI across projects.",
        ),
    ] = False,
    cli: Annotated[
        list[str] | None,
        typer.Option(
            help=f"Select from {', '.join(WORKFLOW_CLIS)} with --all-projects. "
            f"Install hooks for {', '.join(_INSTALLERS)}."
        ),
    ] = None,
    lane: Annotated[
        str | None,
        typer.Option(
            help="The lane these runs go to. Left out, a saved one is removed."
        ),
    ] = None,
) -> None:
    """Connect this project to a workflow, by name or ID, with its SE key."""
    workflow = workflow.strip()
    if not workflow:
        raise typer.BadParameter("give the workflow's name or ID")
    if lane is not None:
        try:
            lane = clean_lane(lane)
        except ValueError as exc:
            raise typer.BadParameter(f"--lane {exc}") from exc
    chosen = list(dict.fromkeys(cli or []))
    allowed = WORKFLOW_CLIS if all_projects else _INSTALLERS
    if all_projects and not chosen:
        raise typer.BadParameter("--all-projects requires --cli")
    if unknown := [name for name in chosen if name not in allowed]:
        raise typer.BadParameter(
            f"--cli {unknown[0]}: choose from {', '.join(allowed)}"
        )
    try:
        base_url, given = _workflow_endpoint(workflow, key_stdin=key_stdin)
        address = state.display_address(base_url)
    except _push.PushRefused as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    key = given or (
        typer.get_text_stream("stdin").read().strip()
        if key_stdin
        else typer.prompt("Workflow API key", hide_input=True).strip()
    )
    if not key:
        raise typer.BadParameter("the workflow API key must not be empty")
    project = state.project_root(Path.cwd())
    path = project / ".se" / "workflow.json"
    try:
        try:
            workflow_id = str(UUID(workflow))
        except ValueError:
            workflow_id = _workflow_named(workflow, base_url, address, key)
        url = state.workflow_url(base_url, workflow_id)
        # Read every settings file before changing anything.
        installers = [name for name in chosen if name in _INSTALLERS]
        for name in installers:
            _INSTALLERS[name]()
        if all_projects:
            for name in chosen:
                _checked_settings(name, key, workflow_id, base_url)
        for relative in () if all_projects else (".se", ".se/workflow.json"):
            if linked_path(project, relative):
                raise _push.PushRefused(f"{project / relative} is a symlink")
        key_path = state.key_path(workflow_id)
        if key_path.is_symlink():
            raise _push.PushRefused(f"{key_path} is a symlink")
        workflow_name = _verify_workflow(url, address, workflow_id, key)
        if all_projects:
            # Recheck every file after verification before saving the key.
            for name in chosen:
                _checked_settings(name, key, workflow_id, base_url)
            if not given:
                _private_write(key_path, key)
            # Review #4417 (5039259660), not built: every file is checked before the
            # first write; a write error exits 1 naming the failed path and rerunning
            # writes the same values, so no rollback is needed.
            for name in chosen:
                file = _checked_settings(name, key, workflow_id, base_url)
                data = file.data.copy()
                data.setdefault("agent_id", name)
                data.update(enabled=True, workflow_id=workflow_id, api_url=base_url)
                data.pop("lane", None)
                if lane:
                    data["lane"] = lane
                if data != file.data or file.readable:
                    state.write_state(file.path, data)
        else:
            saved_key = None if given else key
            _save_project(project, path, key_path, saved_key, workflow_id, lane)
    except (_push.PushRefused, OSError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Connected workflow {workflow_name} ({workflow_id}) at {address}")
    if lane:
        typer.echo(f"Lane: {lane}")
    if given:
        typer.echo(
            f"The key was not saved: keep {state.KEY_VARIABLE} and "
            f"{state.URL_VARIABLE} set where your agents run."
        )
    # Hooks go last, so a connection that fails never leaves them behind. The file is
    # read again here, as the user can edit it while the server answers.
    for name in installers:
        try:
            _replace_settings(*_INSTALLERS[name]())
        except (OSError, ValueError) as exc:
            saved = "defaults saved" if all_projects else "the project is connected"
            typer.secho(
                f"error: {saved}, but the {name} hooks were not added: {exc}",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1) from exc
        typer.echo(WORKFLOW_CLIS[name].approval)
        if WORKFLOW_CLIS[name].format_session_start is None:
            typer.echo(
                f"Add this line to AGENTS.md so {name} knows when to end a run: "
                f"{run_end_instruction(name)}"
            )


@app.command()
def off() -> None:
    """Stop sending from this project. Work done while it is off is never sent."""
    try:
        project = state.project_for(state.project_config(Path.cwd()))
        with state.tracing_switch(project, off=True):
            pass
    except (state.WorkflowConfigLink, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo("Workflow tracing is off for this project")


@app.command()
def status(
    cli: str | None = None,
    check: bool = typer.Option(False, "--check", help="Ask the server, check hooks."),
) -> None:
    """Show the source of each setting and the latest upload state."""
    errors: dict[str, str] = {}
    # Review, not built: "resolve connections first". Hooks are per CLI, worth saying.
    hooks = []
    for name, row in WORKFLOW_CLIS.items():
        if check and cli in (None, name):
            ok, words = row.check_hooks(row)
            hooks.append(ok)
            typer.echo(f"Hooks ({name}): {words}")
    passed = [any(hooks) or not hooks]
    try:
        for connection in _connections(cli, errors=errors):
            try:
                passed.append(_status(connection, cli=cli, check=check))
            except _push.PushRefused as exc:
                if not connection.settings:
                    raise
                errors[connection.settings.cli] = str(exc)
        for name, message in errors.items():
            typer.secho(f"CLI: {name}\nerror: {message}", fg=typer.colors.RED, err=True)
        if errors or not all(passed):
            raise typer.Exit(1)
    except _push.PushRefused as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc


def _status(
    connection: state.Connection, *, cli: str | None = None, check: bool = False
) -> bool:
    """Report the resolved settings without printing any key; False if *check* fails."""
    project, workflow_id, source, file = connection
    auth, url, refused = _connection_target(connection)
    filename = str(file.path) if file else ""
    if file:
        typer.echo(f"CLI: {file.cli}")
    address = state.display_address(auth.address)
    if not auth.signed_in and not auth.paired:
        address = "not signed in"
    elif auth.address is None and auth.address_source == state.URL_VARIABLE:
        address = "not set"
    seat = file.seat if file else os.environ.get("SE_WORKFLOW_SEAT")
    seat_source = "SE_WORKFLOW_SEAT" if os.environ.get("SE_WORKFLOW_SEAT") else filename
    periods = file.periods(project) if file else state.off_periods(project)
    sending = f"off ({refused})" if refused else "off" if periods.off else "on"
    lane, lane_source = state.configured_lane(connection)
    typer.echo(auth.redact(f"Workflow: {workflow_id} ({source})"))
    typer.echo(auth.redact(f"Lane: {lane} ({lane_source})"))
    typer.echo(auth.redact(f"Address: {address} ({auth.address_source})"))
    typer.echo(auth.redact(f"Key: {auth.key_source}"))
    typer.echo(auth.redact(f"Seat: {seat} ({seat_source})" if seat else "Seat: unset"))
    if file:
        typer.echo(
            auth.redact(
                f'Set "enabled": false in {filename} to stop this CLI everywhere.'
            )
        )
        if file.key and file.readable:
            typer.secho(
                "Warning: others can read api_key. Use chmod 600 on this file.",
                fg=typer.colors.YELLOW,
            )
    origin = (
        "se workflow off" if state.off_periods(project).off else filename or "default"
    )
    typer.echo(auth.redact(f"Sending: {sending} ({origin})"))
    passed = True
    if check:
        try:
            if not url:
                raise _push.PushRefused(refused)
            name = _verify_workflow(url, address, workflow_id, auth.key)
            result = f'ok, workflow "{name}"'
        except _push.PushRefused as exc:
            passed, result = False, f"failed: {exc}"
        typer.echo(auth.redact(f"Server check: {result}"))
    if periods.damaged:
        typer.echo(state.HISTORY_REPAIR)
    rows = state.sessions(project, workflow_id)
    selected_cli = file.cli if file else cli
    if selected_cli:
        rows = [row for row in rows if row[1].get("cli") == selected_cli]
    sent = max(
        rows, key=lambda row: str(row[1].get("last_sent_at") or ""), default=None
    )
    errors = [row for row in rows if isinstance(row[1].get("last_error"), dict)]
    error = max(
        errors, key=lambda row: str(row[1]["last_error"].get("at") or ""), default=None
    )
    typer.echo(
        f"Last batch: {sent[1].get('last_batch')} at {sent[1].get('last_sent_at')}"
        if sent and sent[1].get("last_sent_at")
        else "Last batch: none"
    )
    page = "none yet"
    found = state.page_run(
        project, workflow_id, cli=selected_cli, clis=WORKFLOW_CLIS, configured=lane
    )
    if url and found:
        site = _push.Login(state.display_address(auth.address), "")
        link = site.page_link(f"/tasks/workflows/{workflow_id}/runs/{found[1]}")
        page = f"{link} (run {found[0]})"
    typer.echo(auth.redact(f"Run page: {page}"))
    if state.run_name():
        named = state.select_run_to_end(
            project, workflow_id, cli=selected_cli, clis=WORKFLOW_CLIS, configured=lane
        )
        if ended_run := state.ended_named_run(project, workflow_id, named.lane):
            typer.echo(
                f"Run: {ended_run} (ended; set a new SE_WORKFLOW_RUN for new work)"
            )
    if error:
        message = str(error[1]["last_error"].get("message") or "upload failed")
        message = scrub(auth.redact(message)) if auth.key else "upload failed"
        typer.echo(f"Last error: {message}")
    else:
        typer.echo("Last error: none")
    return passed


def _connection_target(
    connection: state.Connection,
) -> tuple[state.Credentials, str | None, str | None]:
    """Resolve a connection's credentials and endpoint or its refusal text."""
    auth = connection.credentials()
    try:
        return auth, connection.endpoint(auth), None
    except _push.PushRefused as exc:
        return auth, None, str(exc)


def _single_connection(cli: str | None) -> tuple[state.Connection, state.Credentials]:
    """Resolve one unambiguous connection for commands targeting a single endpoint."""
    connections = _connections(cli)
    if len(connections) == 1:
        return connections[0], connections[0].credentials()
    targets = [(item, *_connection_target(item)) for item in connections]
    if any(error is None for _, _, _, error in targets):
        targets = [
            entry
            for entry in targets
            if entry[0].settings is not None or entry[3] is None
        ]
    connection, auth, url, error = targets[0]
    if any(
        other.workflow != connection.workflow
        or (other_auth.key, other_url, other_error) != (auth.key, url, error)
        for other, other_auth, other_url, other_error in targets[1:]
    ):
        raise _push.PushRefused("Choose --cli to select the workflow connection")
    return connection, auth


@app.command()
def pull(
    run_id: str,
    root: Annotated[
        Path, typer.Option(help="Directory to receive the saved run.")
    ] = Path("."),
    cli: str | None = None,
) -> None:
    """Download a finished run into its lane and dated folder."""
    from ge_cli._workflow_pull import pull_run

    try:
        connection, auth = _single_connection(cli)
        run_id = str(UUID(run_id))
        url = connection.endpoint(auth)
        destination = pull_run(f"{url}/runs/{run_id}/files", auth.key, root)
    except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Saved run: {destination}")


@app.command()
def done(
    cli: str | None = None,
    outcomes: Annotated[
        str | None, typer.Option(help="Run outcomes as JSON with counts and seats.")
    ] = None,
) -> None:
    """End the named run, the calling session's run, or the sole open run."""
    try:
        report = (
            WorkflowOutcomes.model_validate_json(outcomes).model_dump()
            if outcomes is not None
            else None
        )
    except ValueError as exc:
        raise typer.BadParameter(
            "expected JSON with seven nonnegative counts and a seats array",
            param_hint="--outcomes",
        ) from exc
    try:
        connection, auth = _single_connection(cli)
        project, workflow_id = connection.project, connection.workflow
        target = state.select_run_to_end(
            project,
            workflow_id,
            cli=cli,
            clis=WORKFLOW_CLIS,
            configured=state.configured_lane(connection)[0],
        )
        body = {**state.RUN_ENDED, "run": target.run}
        if target.lane:
            body["lane"] = target.lane
        url = connection.endpoint(auth)
        with state.locked_leads(target) as (rows, legacy):
            # Review of 83a291f38, invalid: "a cut between select and lock prints Ended
            # with nothing sent". Only a run already marked `done` is ever cut, so its
            # end was sent then or is saved for the sender to retry.
            if (
                report is None
                and target.leads
                and all(r.get("done_at") is not None for _, r in legacy)
                and all(
                    r.get("done") and target.run not in r.get("end_pending", [])
                    for _, r in rows
                )
            ):
                typer.echo(auth.redact(f"Ended run {target.run}"))
                return
            cut_at = time.time()
            if report is None:
                for _, meta in rows:
                    report = meta.get("end_outcomes", {}).get(target.run)
                    if report is not None:
                        break
            if report is not None:
                body["outcomes"] = report
            pending = {}
            for path, meta in rows:
                # Review #4422 (5039857043), not built: "a prompt can land while `/end`
                # is answered after a plain close". Only forcing that order showed it;
                # the position is then read after the reply, past that one prompt.
                if not meta.get("named") and not meta.get("ended"):
                    pending[path] = meta.copy()
                    if not meta.get("done"):
                        meta.update(
                            done=True,
                            done_at=cut_at,
                            done_pos=state.lead_position(meta),
                        )
                    waiting = meta.get("end_pending", [])
                    if target.run not in waiting:
                        meta["end_pending"] = [*waiting, target.run]
                    if report is not None:
                        meta["end_outcomes"] = {
                            **meta.get("end_outcomes", {}),
                            target.run: report,
                        }
                    if meta != pending[path]:
                        state.write_state(path, meta)
            try:
                with _push.client() as client:
                    response = client.post(
                        f"{url}/end",
                        headers=state.workflow_headers(auth.key),
                        json=body,
                    )
                    status = response.status_code
            except (httpx.HTTPError, httpx.InvalidURL):
                status = None
            if status == 404 and (
                not pending
                or target.run
                not in state.stored_runs(project, workflow_id, target.lane)
            ):
                typer.echo(
                    auth.redact(f"Ended run {target.run}")
                    if pending
                    else "No run to end"
                )
                return
            # Review of 83a291f38, invalid: "a 404 for a stored run drops the saved end"
            # The platform no longer has that run, so a retry could only get 404 again.
            if status not in (200, 404):
                if status in state.PERMANENT_REFUSALS:
                    for path, meta in pending.items():
                        state.write_state(path, meta)
                elif pending:
                    raise _push.PushRefused(
                        "End saved. Will send with the session's next update."
                    )
                raise _push.PushRefused(
                    f"platform refused end ({status})"
                    if status
                    else "could not send end"
                )
            if status == 200:
                for path, meta in legacy:
                    meta.setdefault("done_at", cut_at)
                    state.write_state(path, dict(meta, ended=True))
            for path, meta in rows:
                if meta.get("done_at") is None:
                    meta.update(done_at=time.time(), done_pos=state.lead_position(meta))
                state.clear_pending_end(meta, target.run)
                state.write_state(path, dict(meta, done=True))
        try:
            returned_run_id = (
                UUID(response.json().get("run_id")) if status == 200 else None
            )
        except (AttributeError, TypeError, ValueError):
            returned_run_id = None
    except (_push.PushRefused, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo(auth.redact(f"Ended run {target.run}"))
    if returned_run_id is not None:
        pull_cmd = f"se workflow pull {returned_run_id}"
        if cli is not None:
            pull_cmd = f"{pull_cmd} --cli {cli}"
        typer.echo(f"Once the site has saved it, download it with: {pull_cmd}")


app.command()(push)


@app.command()
def hook(
    cli: Annotated[
        str | None, typer.Argument(help=f"The CLI calling: {', '.join(WORKFLOW_CLIS)}.")
    ] = None,
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Wait for the detached uploader to finish before exiting.",
    ),
    capture_pos: bool = typer.Option(
        False,
        "--capture-pos",
        help="Measure the confined transcript byte position before detaching.",
    ),
    session_start: bool = typer.Option(
        False,
        "--session-start",
        help="Emit the CLI's run-end instruction JSON before detaching.",
    ),
) -> None:
    """Pass an agent hook payload to the detached uploader."""
    from ge_cli._entry import launch_hook

    launch_hook(cli, wait=wait, capture_pos=capture_pos, session_start=session_start)
