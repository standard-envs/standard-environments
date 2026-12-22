"""Connect a project to a workflow and manage its live run."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from uuid import UUID

import httpx
import typer

from ge_cli import COMMAND, _push
from ge_cli import _workflow_state as state
from ge_cli_core.harbor.safe_read import _open_dir_nofollow
from ge_cli_core.scrubber import scrub
from ge_cli_core.team import linked_path

app = typer.Typer(help="Connect and manage live agent workflows.", no_args_is_help=True)


@app.callback()
def _check_platform() -> None:
    """Refuse workflow commands where project configuration is unsupported."""
    try:
        state.require_supported()
    except state.WorkflowUnsupportedPlatform as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc


def _connection() -> tuple[Path, str]:
    """Read the project workflow ID and its project directory."""
    try:
        return state.connection(Path.cwd())
    except (state.WorkflowConfigLink, state.WorkflowUnsupportedPlatform) as exc:
        raise _push.PushRefused(str(exc)) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _push.PushRefused("no workflow connected in this project") from exc


def _private_write(path: Path, content: str) -> None:
    """Write an owner-readable file without following a destination symlink."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(content)


def _workflow_endpoint(workflow_id: str) -> tuple[str, str]:
    """Separate the private verification URL from the address shown to the user."""
    try:
        login = _push.load_login()
    except _push.PushRefused as exc:
        raise _push.PushRefused(
            f"Sign in first with `{COMMAND} auth --url https://<site>/api/ge`."
        ) from exc
    return state.workflow_url(login.url, workflow_id), state.display_address(login.url)


def _display_name(name: str) -> str:
    """Replace unprintable characters before printing a server workflow name."""
    return "".join(ch if ch.isprintable() else " " for ch in name.strip())


def _verify_workflow(url: str, address: str, workflow_id: str, key: str) -> str:
    """Verify the address, key and workflow with the server and return its name."""
    try:
        with _push.client() as client:
            response = client.get(url, headers=state.workflow_headers(key))
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise _push.PushRefused(f"Could not reach {address}.") from exc

    status = response.status_code
    if status == 401:
        raise _push.PushRefused(
            "The workflow API key was not accepted and may be invalid, revoked "
            "or expired."
        )
    if status == 403:
        raise _push.PushRefused(
            "The workflow is missing or the key does not match it, so copy both "
            "the workflow ID and key again from the workflow's page."
        )
    not_our_api = (
        f"{address} is not a Standard Environments API, or the server is too old "
        "to verify workflow connections."
    )
    if status in (404, 405) or 300 <= status < 400:
        raise _push.PushRefused(not_our_api)
    if status != 200:
        raise _push.PushRefused(
            f"{address} failed to verify this workflow (HTTP {status})."
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise _push.PushRefused(not_our_api) from exc
    if not isinstance(payload, dict) or payload.get("workflow_id") != workflow_id:
        raise _push.PushRefused(not_our_api)
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _push.PushRefused(not_our_api)
    return _display_name(name.replace(key, "[redacted]"))


@app.command()
def connect(
    workflow_id: str,
    key_stdin: bool = typer.Option(
        False, "--key-stdin", help="Read the key from stdin."
    ),
) -> None:
    """Connect this project using a workflow ID and an SE key."""
    try:
        workflow_id = str(UUID(workflow_id))
    except ValueError as exc:
        raise typer.BadParameter("give a workflow UUID") from exc
    try:
        url, address = _workflow_endpoint(workflow_id)
    except _push.PushRefused as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    key = (
        typer.get_text_stream("stdin").read().strip()
        if key_stdin
        else typer.prompt("Workflow API key", hide_input=True).strip()
    )
    if not key:
        raise typer.BadParameter("the workflow API key must not be empty")
    project = state.project_root(Path.cwd())
    path = project / ".se" / "workflow.json"
    try:
        for relative in (".se", ".se/workflow.json"):
            if linked_path(project, relative):
                raise _push.PushRefused(f"{project / relative} is a symlink")
        key_path = state.key_path(workflow_id)
        if key_path.is_symlink():
            raise _push.PushRefused(f"{key_path} is a symlink")
        workflow_name = _verify_workflow(url, address, workflow_id, key)
        with state.tracing_switch(project, off=False):
            path.parent.mkdir(parents=True, exist_ok=True)
            dir_fd = _open_dir_nofollow(path.parent, path=path, label=str(path.parent))
            try:
                flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(path.name, flags, 0o666, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)
            with os.fdopen(fd, "w") as handle:
                _private_write(key_path, key)
                handle.seek(0)
                handle.truncate()
                json.dump({"workflow_id": workflow_id}, handle)
                handle.write("\n")
    except (_push.PushRefused, OSError) as exc:
        message = str(exc)
        if isinstance(exc, OSError) and exc.errno == errno.ELOOP:
            message = f"{path} is a symlink"
        typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Connected workflow {workflow_name} ({workflow_id}) at {address}")


@app.command()
def off() -> None:
    """Stop sending from this project. Work done while it is off is never sent."""
    try:
        project, _ = _connection()
        with state.tracing_switch(project, off=True):
            pass
    except (_push.PushRefused, OSError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo("Workflow tracing is off for this project")


@app.command()
def status() -> None:
    """Show this project's connected workflow and its latest upload state."""
    try:
        project, workflow_id = _connection()
    except _push.PushRefused as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Workflow: {workflow_id}")
    try:
        address = state.display_address(_push.load_login().url)
    except _push.PushRefused:
        address = "not signed in"
    typer.echo(f"Address: {address}")
    try:
        key = state.key_path(workflow_id).read_text().strip()
    except OSError:
        key = ""
    periods = state.off_periods(project)
    sending = "off" if periods.off else "on"
    if not key:
        sending = "off (no key)"
    typer.echo(f"Sending: {sending}")
    if periods.damaged:
        typer.echo(state.HISTORY_REPAIR)
    rows = state.sessions(project, workflow_id)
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
    if error:
        message = str(error[1]["last_error"].get("message") or "upload failed")
        message = scrub(message.replace(key, "[redacted]")) if key else "upload failed"
        typer.echo(f"Last error: {message}")
    else:
        typer.echo("Last error: none")


@app.command()
def done() -> None:
    """End the named run, or this project's most recently sent run."""
    try:
        project, workflow_id = _connection()
        rows = state.sessions(project, workflow_id)
        sent = [row for row in rows if row[1].get("last_sent_at") and row[1].get("run")]
        latest = max(sent, key=lambda row: str(row[1]["last_sent_at"]), default=None)
        named_run = state.run_name()
        run = named_run or (latest[1]["run"] if latest else None)
        if not run:
            raise _push.PushRefused("no run to end")
        lane = state.lane_name() or (
            latest[1].get("lane") if latest and not named_run else None
        )
        body = {"run": run}
        if lane:
            body["lane"] = lane
        key = state.key_path(workflow_id).read_text().strip()
        login = _push.load_login()
        with _push.client() as client:
            response = client.post(
                f"{state.workflow_url(login.url, workflow_id)}/end",
                headers=state.workflow_headers(key),
                json=body,
            )
        if response.status_code == 404:
            typer.echo("No run to end")
            return
        if response.status_code != 200:
            message = f"platform refused end ({response.status_code})"
            raise _push.PushRefused(message)
    except (_push.PushRefused, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Ended run {run}")


@app.command()
def hook() -> None:
    """Pass an agent hook payload to the detached uploader."""
    from ge_cli._entry import launch_hook

    launch_hook()
