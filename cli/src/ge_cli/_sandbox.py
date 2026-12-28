"""Local checks for sandbox configurations, and sandbox management commands."""

from __future__ import annotations

import getpass
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import IO, Annotated, Any, get_args
from uuid import UUID

import httpx
import typer
from pydantic import ValidationError

from ge_cli import COMMAND, _gateway_trace, _push, _sandbox_ssh
from ge_cli_core.harness_package import local_files, pack
from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    MAX_MANIFEST_BYTES,
    manifest_candidates,
)
from ge_cli_core.sandbox_manifest import (
    SandboxAccess,
    SandboxInvalid,
    SandboxSection,
    duration,
    read_sandbox,
    validate_sandbox,
)

app = typer.Typer(
    help="Check sandbox configurations and manage sandboxes.", no_args_is_help=True
)
setup_app = typer.Typer(
    help="Set up this computer for sandboxes.", no_args_is_help=True
)
app.add_typer(setup_app, name="setup")
secret_app = typer.Typer(help="Manage sandbox secrets.", no_args_is_help=True)
app.add_typer(secret_app, name="secret")

_COLLECTION_PATHS = frozenset(
    {"/sandboxes", "/sandbox-setups", "/sandbox-sizes", "/sandbox-connections"}
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SIZES = get_args(SandboxSection.model_fields["size"].annotation)


class Refused(_push.PushRefused):
    """A failed sandbox call, with the status beside the server's text."""

    def __init__(self, detail: str, status: int) -> None:
        """Keep the status so a caller can hide a value before printing."""
        super().__init__(detail)
        self.status = status


class _StreamDropped(Exception):
    """SSE stream ended or returned a transient status; reconnect with backoff."""


def _wait_live[T](
    subject: str,
    on_wake: Callable[[], T | None],
    *,
    login: _push.Login,
    client: httpx.Client,
) -> T:
    """Follow `/live/stream` for *subject* and run *on_wake* only on real wakes."""
    wait = _gateway_trace._BACKOFF_START
    while True:
        try:
            with client.stream(
                "GET",
                f"{login.url}/live/stream",
                params={"s": subject},
                headers=login.headers,
                timeout=_gateway_trace._STREAM_TIMEOUT,
            ) as response:
                if response.status_code in _gateway_trace._TRANSIENT:
                    raise _StreamDropped
                if not response.is_success:
                    response.read()
                    raise Refused(_push._detail(response), response.status_code)
                ready = False
                for name, data in _gateway_trace.iter_sse_events(response.iter_lines()):
                    if name == "ready":
                        if not _gateway_trace._names(data, subject):
                            raise _push.PushRefused(
                                "Live sandbox updates are not enabled on this server."
                            )
                        ready = True
                        wait = _gateway_trace._BACKOFF_START
                        if (done := on_wake()) is not None:
                            return done
                    elif (
                        ready
                        and (
                            name == "resync"
                            or (
                                name == "message"
                                and _gateway_trace._names(data, subject)
                            )
                        )
                        and (done := on_wake()) is not None
                    ):
                        return done
                raise _StreamDropped
        except (_StreamDropped, ServerError, httpx.HTTPError):
            pass
        # polling-allowed: retry _wait_live failure-only SSE reconnect backoff
        time.sleep(wait)
        wait = min(wait * 2, _gateway_trace._BACKOFF_MAX)


def _field(row: Any, key: str, status: int = 200) -> Any:
    """Return *row[key]* from a JSON object or raise `InvalidResponse`."""
    if not isinstance(row, dict) or key not in row or row[key] is None:
        raise InvalidResponse(f"server response missing {key!r}", status)
    return row[key]


def _workspace(
    login: _push.Login, client: httpx.Client
) -> tuple[UUID | None, str | None]:
    """Return `(organization_id, name)` where launches go, or explain a 404."""
    try:
        payload = request("GET", "/sandbox-workspace", login=login, client=client)
    except Refused as exc:
        if exc.status == 404:
            # Check whether the server lacks sandboxes altogether or just this route.
            request("GET", "/sandboxes", login=login, client=client)
            raise Refused("This server is too old for this command.", 404) from None
        raise
    if not isinstance(payload, dict) or "organization_id" not in payload:
        raise InvalidResponse("server response missing 'organization_id'", 200)
    raw_org = payload["organization_id"]
    if raw_org is None:
        return None, None
    try:
        org_id = UUID(str(raw_org))
    except ValueError as exc:
        raise InvalidResponse(f"invalid workspace organization id: {exc}", 200) from exc
    name = payload.get("name")
    return org_id, str(name) if name is not None else None


class CreditRefused(Refused):
    """Server refused a sandbox call for lack of prepaid credit (HTTP 402)."""


class ServerError(Refused):
    """Server returned 5xx, so a write may or may not have landed."""


class InvalidResponse(Refused):
    """Server answered with non-JSON bytes."""


def _load(folder: Path) -> tuple[SandboxSection, str]:
    """Read the newest manifest name present and check its build file."""
    for name in manifest_candidates(DEFAULT_MANIFEST_PATH):
        try:
            with (folder / name).open("rb") as stream:
                raw = stream.read(MAX_MANIFEST_BYTES + 1)
        except FileNotFoundError:
            continue
        except OSError:
            raise SandboxInvalid(f"cannot read {name}") from None
        try:
            section = read_sandbox(raw)
        except SandboxInvalid as exc:
            raise SandboxInvalid(f"{name}: {exc}") from None
        if section is None:
            raise SandboxInvalid(f"{name} has no [sandbox] table")
        try:
            exists = (folder / section.dockerfile).is_file()
        except OSError:
            exists = False
        if not exists:
            raise SandboxInvalid("sandbox.dockerfile must name an existing file")
        return section, name
    raise SandboxInvalid(f"missing {DEFAULT_MANIFEST_PATH}")


def _upload_and_build(
    section: SandboxSection,
    archive: bytes,
    file_count: int,
    *,
    login: _push.Login,
    client: httpx.Client,
    user_id: str,
    organization_id: UUID | None,
    as_json: bool,
    pull: bool = False,
) -> tuple[str, str, dict[str, Any]]:
    """Save the folder as a setup, build or rebuild its image, and follow it."""
    saved = request(
        "POST",
        "/sandbox-setups",
        login=login,
        client=client,
        headers={"Content-Type": "application/gzip"},
        params={"organization_id": str(organization_id)} if organization_id else None,
        content=archive,
    )
    setup_id = str(_field(saved, "setup_id"))
    revision_id = str(_field(saved, "revision_id"))
    number = _field(saved, "number")
    typer.echo(
        f"Setup    {_cell(section.name)}, revision {number} ({file_count} files)",
        err=as_json,
    )
    if not section.start.command:
        typer.echo(
            "A blank start.command opens an idle shell and skips the image's CMD.",
            err=as_json,
        )
    image_id: str | None = None
    log_after: str | None = None

    def _read_build() -> dict[str, Any] | None:
        """Re-read this image build and drain unseen log lines."""
        nonlocal log_after
        assert image_id is not None
        while True:
            params = {"image_id": image_id}
            if log_after is not None:
                params["log_after"] = log_after
            detail = request(
                "GET",
                f"/sandbox-setups/{setup_id}",
                login=login,
                client=client,
                params=params,
            )
            image = _field(detail, "latest_image")
            state = _field(image, "state")
            _field(image, "id")
            lines = image.get("lines") or []
            if not isinstance(lines, list):
                raise InvalidResponse("server response has invalid 'lines'", 200)
            last_id = log_after
            for entry in lines:
                line_id = str(_field(entry, "entry_id"))
                typer.echo(_cell(str(entry.get("line", ""))), err=as_json)
                last_id = line_id
            advanced = last_id != log_after
            log_after = last_id
            if state not in ("ready", "failed"):
                return None
            if not lines or not advanced:
                return image

    def _running_note(started_id: str | None) -> str:
        """Return the billed-build notice for an interrupted or aborted wait."""
        if started_id is not None:
            return (
                f"Build {_cell(started_id)} keeps running on the server and "
                "is billed for builder time."
            )
        return (
            "Build interrupted while starting; if accepted, it keeps running "
            "on the server and is billed for builder time."
        )

    try:
        try:
            started = request(
                "POST",
                f"/sandbox-setups/{setup_id}/images",
                login=login,
                client=client,
                json={"revision_id": revision_id} | ({"pull": True} if pull else {}),
            )
            image_id = str(_field(started, "id"))
        except (httpx.TransportError, ServerError, InvalidResponse) as exc:
            detail = str(exc) or type(exc).__name__
            finished = (
                "; if it has already finished, that starts and bills another build"
                if pull
                else ""
            )
            raise _push.PushRefused(
                f"{detail}; the build may be running on the server and is "
                "billed for builder time, run the same command again to "
                f"follow it{finished}"
            ) from exc
        typer.echo(f"Image    building ({_cell(image_id)})", err=as_json)
        try:
            image = _wait_live(
                f"sandboxes:{user_id}",
                _read_build,
                login=login,
                client=client,
            )
        except _push.PushRefused:
            typer.echo(_running_note(image_id), err=True)
            raise
    except KeyboardInterrupt:
        typer.echo(_running_note(image_id), err=True)
        raise typer.Exit(130) from None
    return setup_id, revision_id, image


@app.command()
def build(
    path: Annotated[Path, typer.Argument(help="Repository root.")] = Path("."),
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
    pull: Annotated[
        bool, typer.Option("--pull", help="Build again with the newest base image.")
    ] = False,
) -> None:
    """Save a sandbox setup folder and build its image."""
    with _errors():
        section, _ = _load(path)
        files = local_files(path)
        # Only [sandbox] text fields are scanned (_load); the owner's setup
        # archive is not published to others, and local_files skips .git,
        # .env secrets, symlinks, and gitignored files. Refusing here would
        # add an unrequested gate (CLAUDE.md Code rule 14).
        archive = pack(files)
        login = _push.load_login()
        with _push.client() as http:
            org_id, _org_name = _workspace(login, http)
            user_id = _push.whoami(login, http)
            setup_id, revision_id, image = _upload_and_build(
                section,
                archive,
                len(files),
                login=login,
                client=http,
                user_id=user_id,
                organization_id=org_id,
                as_json=as_json,
                pull=pull,
            )
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "setup_id": setup_id,
                    "revision_id": revision_id,
                    "image_id": image["id"],
                    "state": image["state"],
                    "error": image.get("error"),
                },
                indent=2,
            )
        )
    if image["state"] == "failed":
        _print_error(_cell(image.get("error") or "image build failed"))
        raise typer.Exit(1)
    if not as_json:
        typer.echo(f"Image    ready ({_cell(image['id'])})")


def _member_key(organization_id: UUID) -> str:
    """The `owner_key` the server gives what a shared organization owns."""
    return f"org_member:{organization_id}"


def _confirm_own_keys(
    names: list[str],
    organization_id: UUID,
    organization: str | None,
    *,
    login: _push.Login,
    client: httpx.Client,
) -> None:
    """Ask once before the caller's own keys go where an organization can use them."""
    # Review (consent for a file's keys in one's own workspace), invalid: running a
    # folder runs its file, as it runs its Dockerfile, and `create` names the keys.
    # Most keys go in as a made-up value, a plain one as itself.
    preview = request(
        "GET",
        "/sandbox-secrets",
        login=login,
        client=client,
        params={"organization_id": str(organization_id)},
    )
    # Review (`KeyError`, `of None`), invalid: the server's entries always carry these
    # keys, and an organization's name is a non-null column that cannot be empty.
    shared = _member_key(organization_id)
    own = [
        name
        for name in names
        if any(
            entry["name"] == name and entry["selected"] and entry["owner_key"] != shared
            for entry in _field(preview, "entries")
        )
    ]
    if not own:
        return
    for name in own:
        typer.echo(
            f"{name}: Members of {_cell(organization)} can use this while the "
            "sandbox runs.",
            err=True,
        )
    if not _is_tty():
        flags = " ".join(f"--secret {name}" for name in names)
        raise _push.PushRefused(
            f"cannot ask without a terminal, so nothing was built; add: {flags}"
        )
    if not _confirm("Use your own keys?"):
        raise _push.PushRefused("nothing was built")


def _launch_fields(**given: Any) -> dict[str, Any]:
    """The options given, under the launch body's keys."""
    return {key: value for key, value in given.items() if value not in (None, [])}


def _github_app(source: UUID | None, scope: str | None) -> dict[str, str] | None:
    """Check and shape the optional personal connected-repository launch field."""
    if scope is not None and scope not in ("read", "write"):
        raise _push.PushRefused("--github-app-scope must be read or write.")
    if source is None:
        if scope is not None:
            raise _push.PushRefused("--github-app-scope requires --github-app-source.")
        return None
    return {"source_id": str(source), "scope": scope or "read"}


def _check_options(section: SandboxSection, fields: dict[str, Any]) -> None:
    """Refuse, in the file's words, an option value the launch would refuse."""
    table = section.model_dump()
    # No disk is sent, and the launch holds only a sent one to the size.
    del table["disk_gb"]
    for key, value in fields.items():
        if key in SandboxAccess.model_fields:
            table["access"][key] = value
        # The server makes a name out of any text, so `--name` is not checked.
        elif key != "name" and key in SandboxSection.model_fields:
            table[key] = value
    try:
        SandboxSection.model_validate(table)
    except ValidationError:
        # Only for the words: its scan for keys is no rule of the launch.
        validate_sandbox(table)


def _print_summary(row: dict[str, Any], *, err: bool) -> None:
    """Print what was launched and what it costs, before the wait."""
    price = _price_text(row)
    asked = _parse_utc(row["expires_at"]) - _parse_utc(row["created_at"])
    if (micros := row.get("hourly_price_micros")) is not None:
        total = int(micros * asked.total_seconds() / 3600)
        price += (
            f"; estimated compute until expiry about ${_format_price(total)} "
            "(at least 60 seconds; saving is charged too; the build and outbound "
            "traffic are extra)"
        )
    left = _format_remaining(row["expires_at"], now=_parse_utc(row["created_at"]))
    for label, value in (
        ("Repo", _repo_text(row)),
        ("Sandbox", f"{_cell(row['name'])}  {_size_text(row, 'linux/amd64')}"),
        ("Price", price),
        *_data_price(row),
        ("Expires", f"{_format_timestamp(row['expires_at'])} (in {left})"),
    ):
        typer.echo(f"{label.ljust(9)}{value}", err=err)


def _follow_start(
    row: dict[str, Any], *, user_id: str, login: _push.Login, client: httpx.Client
) -> None:
    """Re-read the sandbox into *row* on each notice until it has started or ended."""

    def _read() -> bool | None:
        """One read; `True` once there is nothing more to wait for."""
        path = f"/sandboxes/{row['sandbox_id']}"
        row.update(request("GET", path, login=login, client=client))
        settled = row["state"] in ("saving", "ended", "failed", "stopped") or (
            row["state"] == "running" and bool(row.get("ready_at") or row.get("error"))
        )
        return True if settled else None

    _wait_live(f"sandboxes:{user_id}", _read, login=login, client=client)


def _emit_row(row: dict[str, Any]) -> None:
    """Print the sandbox as JSON, with its SSH name only when it can be reached."""
    # By id: your own and an organization's sandbox can share a name.
    extra = {"ssh": f"{row['sandbox_id']}.sandbox"} if _connectable(row) else {}
    typer.echo(json.dumps({**row, **extra}, indent=2))


def _report_start(row: dict[str, Any], *, as_json: bool, existing: bool = False) -> int:
    """Print how the start ended and return the exit code."""
    name, state = _cell(row["name"]), row["state"]
    sandbox_id = _cell(row["sandbox_id"])
    code = 0
    if _connectable(row):
        typer.echo("Starting ... ready", err=as_json)
    elif state == "running":
        _print_error(_cell(row["error"]))
        verb, tool = ("Stop", "stop") if existing else ("Delete", "rm")
        typer.echo(
            f"{name} still runs and costs money. {verb} it with "
            f"`{COMMAND} sandbox {tool} {sandbox_id}`.",
            err=True,
        )
        code = 1
    elif state == "stopped":
        typer.echo(f"{name} is stopped.", err=as_json)
    else:
        ended_by = (row.get("end_reason") or "").replace("_", " ")
        reason = _cell(row.get("error") or ended_by or "it is saving its files")
        if state == "failed" or not row.get("ready_at"):
            _print_error(f"{name} did not start: {reason}")
            code = 1
        else:
            typer.echo(f"{name} ended: {reason}", err=as_json)
    if as_json:
        _emit_row(row)
    elif _connectable(row):
        typer.echo(f"ssh {sandbox_id}.sandbox")
    return code


def _carry_in_parts(path: Path) -> tuple[str, list[str]]:
    """Split *path* into its anchor and non-empty segments, refusing dirs or empty."""
    raw = os.fspath(path)
    seps = (os.sep, os.altsep) if os.altsep else (os.sep,)
    if not raw or raw.endswith(seps):
        raise _push.PushRefused(f"{path} is not a regular file")
    raw_parts = path.parts[1:] if path.is_absolute() else path.parts
    rest = [part for part in raw_parts if part not in ("", ".")]
    if not rest or rest[-1] in (".", ".."):
        raise _push.PushRefused(f"{path} is not a regular file")
    return (path.anchor if path.is_absolute() else "."), rest


def _open_carry_in_posix(path: Path) -> int:
    """Walk every path component with O_NOFOLLOW so no parent or leaf link resolves."""
    anchor, rest = _carry_in_parts(path)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_only = getattr(os, "O_DIRECTORY", 0)
    dir_flags = os.O_RDONLY | os.O_NOFOLLOW | dir_only | cloexec
    leaf_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | cloexec
    parent_fd: int | None = None
    try:
        parent_fd = os.open(anchor, os.O_RDONLY | dir_only | cloexec)
        for part in rest[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        fd = os.open(rest[-1], leaf_flags, dir_fd=parent_fd)
    except OSError as exc:
        raise _push.PushRefused(f"{path} is not a regular file") from exc
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
    return fd


@contextmanager
def _open_carry_in(path: Path | None) -> Iterator[IO[bytes] | None]:
    """Open *path* before launch and keep that descriptor until upload finishes."""
    if path is None:
        yield None
        return
    if not hasattr(os, "O_NOFOLLOW") or not os.supports_dir_fd:
        raise _push.PushRefused("--carry-in is not supported on Windows yet")
    fd = _open_carry_in_posix(path)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _push.PushRefused(f"{path} is not a regular file")
    if hasattr(os, "O_NONBLOCK") and hasattr(os, "set_blocking"):
        os.set_blocking(fd, True)
    with os.fdopen(fd, "rb") as handle:
        yield handle


def _carry_in_note(sandbox_id: str) -> str:
    """Tell the person what a lost or failed carry-in upload may leave behind."""
    return (
        f"The file may not have arrived; if it did not, sandbox {sandbox_id} waits "
        "up to an hour (or until expiry if sooner) and fails with no charge; "
        f"if it did, it starts and costs money. Look with `{COMMAND} sandbox ls`, "
        f"end it with `{COMMAND} sandbox rm {sandbox_id}`."
    )


#: How much of a carry-in file one read takes. httpx's own file reads are one
#: line each (`IteratorByteStream` in `httpx/_content.py`), so a file with no
#: newline would be one read of the whole file.
_CARRY_IN_CHUNK = 65_536


def _read_chunk(handle: IO[bytes], size: int = _CARRY_IN_CHUNK) -> bytes:
    """One read of a carry-in file, *size* bytes at a time."""
    return handle.read(size)


def _upload_carry_in(
    sandbox_id: str,
    handle: IO[bytes],
    *,
    login: _push.Login,
    client: httpx.Client,
) -> None:
    """Stream an open carry-in file to the server without reading or logging it."""

    # `request()` parses every answer as JSON, and this route answers 204 with
    # none, so the post goes out directly and shares only the status mapping.
    def _chunks() -> Iterator[bytes]:
        """Read the file in fixed pieces, so one long line is not one read."""
        while piece := _read_chunk(handle):
            yield piece

    response = client.post(
        f"{login.url}/sandboxes/{sandbox_id}/carry-in",
        headers={**login.headers, "Content-Type": "application/octet-stream"},
        content=_chunks(),
    )
    if response.is_success:
        return
    detail = _push._detail(response)
    if response.status_code == 402:
        raise CreditRefused(detail, 402)
    if response.status_code >= 500:
        raise ServerError(detail, response.status_code)
    raise Refused(detail, response.status_code)


def _create(
    folder: Path,
    fields: dict[str, Any],
    *,
    carry_in: IO[bytes] | None = None,
    as_json: bool,
) -> tuple[dict[str, Any], int]:
    """Build the folder's image, launch it once and follow it to a start or an end."""
    section, manifest = _load(folder)
    _check_options(section, fields)
    exclude = os.fstat(carry_in.fileno()) if carry_in is not None else None
    files = local_files(folder, exclude=exclude)
    archive = pack(files)
    login = _push.load_login()
    row: dict[str, Any] = {}
    # What Ctrl-C says, moved along as the money starts.
    note = "Nothing was started."
    try:
        with _push.client() as http:
            user_id = _push.whoami(login, http)
            organization_id, organization = _workspace(login, http)
            if organization_id and "secrets" not in fields and section.access.secrets:
                _confirm_own_keys(
                    section.access.secrets,
                    organization_id,
                    organization,
                    login=login,
                    client=http,
                )
            if keys := fields.get("secrets", section.access.secrets):
                source = "" if "secrets" in fields else f" (from {manifest})"
                typer.echo(f"Secrets  {_cell(', '.join(keys))}{source}", err=as_json)
            setup_id, revision_id, image = _upload_and_build(
                section,
                archive,
                len(files),
                login=login,
                client=http,
                user_id=user_id,
                organization_id=organization_id,
                as_json=as_json,
            )
            if image["state"] == "failed":
                _print_error(_cell(image.get("error") or "image build failed"))
                raise typer.Exit(1)
            typer.echo(f"Image    ready ({_cell(image['id'])})", err=as_json)
            look = f"check `{COMMAND} sandbox ls`"
            note = f"The sandbox may be running; {look}."
            body = {"setup_id": setup_id, "revision_id": revision_id, **fields}
            if carry_in is not None:
                body["wait_for_carry_in"] = True
            try:
                # Sent once: every launch that lands is another paid sandbox.
                row = request("POST", "/sandboxes", login=login, client=http, json=body)
                # Review (`KeyError` after launch), invalid: every key read later is a
                # required field of the server's row, so a 201 cannot lack one.
                sandbox_id = _cell(_field(row, "sandbox_id"))
                name = _cell(_field(row, "name"))
            except (httpx.TransportError, ServerError, InvalidResponse) as exc:
                raise _push.PushRefused(
                    f"{exc}; the sandbox may be running, {look}"
                ) from exc
            remove = f"`{COMMAND} sandbox rm {sandbox_id}`"
            if carry_in is not None:
                note = _carry_in_note(sandbox_id)
                _print_summary(row, err=as_json)
                try:
                    try:
                        _upload_carry_in(sandbox_id, carry_in, login=login, client=http)
                    finally:
                        # The wait that follows can run a long time, so the file
                        # is let go the moment the upload returns.
                        carry_in.close()
                except CreditRefused as exc:
                    if as_json:
                        _emit_row(row)
                    # Kept as CreditRefused so `_errors` exits 3, not 2.
                    raise CreditRefused(f"{exc}; {note}", exc.status) from exc
                except (Refused, httpx.HTTPError, OSError) as exc:
                    if as_json:
                        _emit_row(row)
                    raise _push.PushRefused(f"{exc}; {note}") from exc
            else:
                _print_summary(row, err=as_json)
            note = f"{name} keeps running and costs money; delete it with {remove}."
            try:
                _follow_start(row, user_id=user_id, login=login, client=http)
            except _push.PushRefused as exc:
                if as_json:
                    _emit_row(row)
                raise _push.PushRefused(
                    f"{exc}; {name} may still be running, delete it with {remove}"
                ) from exc
    except KeyboardInterrupt:
        typer.echo(note, err=True)
        if as_json and row:
            _emit_row(row)
        raise typer.Exit(130) from None
    return row, _report_start(row, as_json=as_json)


_NameOption = Annotated[
    str | None, typer.Option("--name", help="Sandbox name; the file's without it.")
]
_TypeOption = Annotated[
    str | None, typer.Option("--type", help=f"Size: {', '.join(_SIZES)}.")
]
_TtlOption = Annotated[
    str | None, typer.Option("--ttl", help="How long it runs, such as 90m or 24h.")
]
_PromptOption = Annotated[
    str | None, typer.Option("--prompt", help="Text for the start command.")
]
_RepoOption = Annotated[
    str | None, typer.Option("--repo", help="Repository to clone, as owner/name.")
]
_BranchOption = Annotated[str | None, typer.Option("--branch", help="Branch to clone.")]
_GithubAppSourceOption = Annotated[
    UUID | None,
    typer.Option(
        "--github-app-source",
        metavar="UUID",
        help="Connected repository source_id for this personal launch.",
    ),
]
_GithubAppScopeOption = Annotated[
    str | None,
    typer.Option(
        "--github-app-scope",
        help="GitHub App scope: read (default) or write.",
    ),
]
_SecretOption = Annotated[
    list[str] | None,
    typer.Option("--secret", help="Secret to give it. Repeat; replaces the file's."),
]
_McpOption = Annotated[
    list[str] | None,
    typer.Option("--static-mcp", help="MCP server. Repeat; replaces the file's."),
]
_NetworkOption = Annotated[
    str | None, typer.Option("--network", help="Network setting.")
]
_PrivilegedOption = Annotated[
    bool | None,
    typer.Option(
        "--privileged/--no-privileged",
        help="Run the container privileged or not; the file decides without either.",
    ),
]
_CarryInOption = Annotated[
    Path | None,
    typer.Option(
        "--carry-in",
        readable=False,
        help="File sent to the sandbox before its start command.",
    ),
]
_OnTimeoutOption = Annotated[
    str | None,
    typer.Option(
        "--on-timeout",
        help=(
            "At the time limit, stop keeps it (a stopped sandbox still costs a "
            "little) and delete saves its files and deletes it. Left out, the "
            "setup's own choice stands."
        ),
    ),
]


@app.command()
def create(
    path: Annotated[Path, typer.Argument(help="Repository root.")] = Path("."),
    name: _NameOption = None,
    size: _TypeOption = None,
    ttl: _TtlOption = None,
    prompt: _PromptOption = None,
    repo: _RepoOption = None,
    branch: _BranchOption = None,
    github_app_source: _GithubAppSourceOption = None,
    github_app_scope: _GithubAppScopeOption = None,
    secret: _SecretOption = None,
    static_mcp: _McpOption = None,
    network: _NetworkOption = None,
    privileged: _PrivilegedOption = None,
    on_timeout: _OnTimeoutOption = None,
    carry_in: _CarryInOption = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Build a sandbox from a folder, start it and print how to reach it."""
    with _errors():
        github_app = _github_app(github_app_source, github_app_scope)
        fields = _launch_fields(
            name=name,
            size=size,
            stop_after=ttl,
            prompt=prompt,
            repo=repo,
            branch=branch,
            github_app=github_app,
            secrets=secret,
            mcp=static_mcp,
            network=network,
            privileged=privileged,
            on_timeout=on_timeout,
        )
        with _open_carry_in(carry_in) as carry_handle:
            _, code = _create(path, fields, carry_in=carry_handle, as_json=as_json)
    raise typer.Exit(code)


#: A row a start can still bring back. `stopping` is not one of them: the server
#: refuses a start until the row has stopped (workflow.py `start` validator).
_STARTABLE = frozenset({"stopped", "resuming"})


def _named_existing(target: str) -> dict[str, Any] | None:
    """The stopped or stopping sandbox *target* names, for `run --detach`."""
    if Path(target).name != target or target == "..":
        return None
    rows = request("GET", "/sandboxes")
    named = _matches(target, rows)
    if named and named[0]["state"] in (*_STARTABLE, "stopping"):
        return find(target, rows=named)
    return None


def _named_running(target: str) -> dict[str, Any] | None:
    """The sandbox *target* names that a shell opens on, or None to create one."""
    if Path(target).name != target or target == "..":
        return None
    # Review (a failed list stops `run NAME`), invalid: taking that for "not running"
    # would start a second paid sandbox, and `./NAME` asks for no list.
    rows = request("GET", "/sandboxes")
    named = _matches(target, rows)
    # The server lets the owner in once it is ready, or to look at its error.
    running = [
        row
        for row in named
        if row["state"] == "running" and (row.get("ready_at") or row.get("error"))
    ]
    if running:
        return find(target, rows=running)
    if named and named[0]["state"] in (*_STARTABLE, "stopping"):
        return find(target, rows=named)
    if named:
        state = named[0]["state"]
        # Running with neither is still starting.
        said = "starting" if state == "running" else state
        hint = ""
        if Path(target).is_dir():
            hint = f"; to start another from the folder, write ./{_cell(target)}"
        raise _push.PushRefused(f"{_cell(target)} is {_cell(said)}{hint}")
    return None


def _note_running(
    target: str, row: dict[str, Any], fields: dict[str, Any], *, carry_in: bool = False
) -> None:
    """Say so when `run NAME` leaves options, or a folder of that name, unused."""
    unused = ["the options are not used"] if fields else []
    if carry_in:
        unused.append("the carry-in file was not sent")
    if Path(target).is_dir():
        unused.append(f"to start from the folder, write ./{_cell(target)}")
    if unused:
        state = "running" if row["state"] == "running" else "already there"
        typer.echo(f"{_cell(target)} is {state}; " + "; ".join(unused), err=True)


@app.command("run")
def run_sandbox(
    target: Annotated[
        str,
        typer.Argument(help="Repository root, or a sandbox's name or id."),
    ] = ".",
    detach: Annotated[
        bool,
        typer.Option("--detach", "-d", help="Start it without opening a shell."),
    ] = False,
    name: _NameOption = None,
    size: _TypeOption = None,
    ttl: _TtlOption = None,
    prompt: _PromptOption = None,
    repo: _RepoOption = None,
    branch: _BranchOption = None,
    github_app_source: _GithubAppSourceOption = None,
    github_app_scope: _GithubAppScopeOption = None,
    secret: _SecretOption = None,
    static_mcp: _McpOption = None,
    network: _NetworkOption = None,
    privileged: _PrivilegedOption = None,
    on_timeout: _OnTimeoutOption = None,
    carry_in: _CarryInOption = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON (with --detach).")
    ] = False,
) -> None:
    """Start a sandbox and open its shell, or open one that is already there."""
    with _errors():
        github_app = _github_app(github_app_source, github_app_scope)
        fields = _launch_fields(
            name=name,
            size=size,
            stop_after=ttl,
            prompt=prompt,
            repo=repo,
            branch=branch,
            github_app=github_app,
            secrets=secret,
            mcp=static_mcp,
            network=network,
            privileged=privileged,
            on_timeout=on_timeout,
        )
        if as_json and not detach:
            raise _push.PushRefused(
                "--json needs --detach (-d): without it `run` opens a shell"
            )
        with _open_carry_in(carry_in) as carry_handle:
            if not detach and (running := _named_running(target)):
                sent = carry_in is not None
                if running["state"] in (*_STARTABLE, "stopping"):
                    _note_running(target, running, fields, carry_in=sent)
                    code = _open_existing(running, detach=False)
                else:
                    _note_running(target, running, fields, carry_in=sent)
                    if running.get("error"):
                        _print_error(_cell(running["error"]))
                    code = _sandbox_ssh.run(running["sandbox_id"], [])
            elif detach and (existing := _named_existing(target)):
                _note_running(target, existing, fields, carry_in=carry_in is not None)
                code = _open_existing(existing, detach=True, as_json=as_json)
            else:
                row, code = _create(
                    Path(target), fields, carry_in=carry_handle, as_json=as_json
                )
                if not detach and _connectable(row):
                    code = _sandbox_ssh.run(row["sandbox_id"], [])
    raise typer.Exit(code)


@app.command()
def check(
    path: Annotated[Path, typer.Argument(help="Repository root.")] = Path("."),
) -> None:
    """Check the sandbox in se.toml locally and show the effective settings."""
    try:
        section, _ = _load(path)
    except SandboxInvalid as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    typer.echo(section.model_dump_json(indent=2))
    typer.echo("Platform: linux/amd64. Rebuild ARM-only images for linux/amd64.")
    if not section.start.command:
        typer.echo(
            "A blank start.command opens an idle shell and skips the image's CMD."
        )


@contextmanager
def _errors() -> Iterator[None]:
    """Print a refused or failed call as `error: ...` and exit 2 (3 on 402)."""
    try:
        yield
    except CreditRefused as exc:
        _print_error(str(exc))
        raise typer.Exit(3) from exc
    except ImportError as exc:
        if "socks" not in str(exc).lower():
            raise
        _print_error("SOCKS proxies are not supported for sandbox SSH.")
        raise typer.Exit(2) from exc
    except (ValueError, OSError, httpx.HTTPError) as exc:
        _print_error(str(exc))
        raise typer.Exit(2) from exc


def _print_error(message: str) -> None:
    """Print `error: ...` in red on stderr."""
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)


def request(
    method: str,
    path: str,
    *,
    login: _push.Login | None = None,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> Any:
    """Call the server with the stored login; return its JSON or raise `PushRefused`."""
    active = login or _push.load_login()
    extra_headers = kwargs.pop("headers", None)
    headers = {**active.headers, **extra_headers} if extra_headers else active.headers
    cm = nullcontext(client) if client is not None else _push.client()
    with cm as http:
        response = http.request(
            method, f"{active.url}{path}", headers=headers, **kwargs
        )
    detail = _push._detail(response)
    if (
        response.status_code == 404
        and path in _COLLECTION_PATHS
        and detail in ("Not Found", "HTTP 404")
    ):
        raise Refused("This server does not run sandboxes.", 404)
    if response.status_code == 402:
        raise CreditRefused(detail, 402)
    if response.status_code >= 500:
        raise ServerError(detail, response.status_code)
    if not response.is_success:
        raise Refused(detail, response.status_code)
    # The delete route declares 204 with no body; any other empty answer stays
    # unreadable, so `rm` says the secret may be deleted rather than guess.
    if response.status_code == 204 and method == "DELETE":
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise InvalidResponse(
            f"invalid JSON from server: {exc}", response.status_code
        ) from exc


def _row_for_attach(name: str) -> dict[str, Any]:
    """The live sandbox *name* has, or the newest ended one, to say why it ended."""
    rows = request("GET", "/sandboxes")
    if not _matches(name, rows):
        # Newest first, so one ended row is enough to say why.
        rows = _matches(name, request("GET", "/sandboxes", params={"ended": "true"}))[
            :1
        ]
    return find(name, rows=rows)


def find(
    name: str,
    *,
    rows: list[dict[str, Any]] | None = None,
    login: _push.Login | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """The live sandbox with this id, else this name, ignoring case and `.sandbox`."""
    wanted = name.lower().removesuffix(".sandbox")
    items = (
        request("GET", "/sandboxes", login=login, client=client)
        if rows is None
        else rows
    )
    matches = _matches(name, items)
    if not matches:
        raise _push.PushRefused(f"no sandbox named {wanted}")
    if len(matches) > 1:
        ids = " ".join(row["sandbox_id"] for row in matches)
        raise _push.PushRefused(
            f"several sandboxes are named {wanted}; use an id: {ids}"
        )
    return matches[0]


def _matches(name: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows with this id, else this name, ignoring case and `.sandbox`."""
    wanted = name.lower().removesuffix(".sandbox")
    key = "sandbox_id" if _uuid_str(wanted) is not None else "name"
    return [row for row in rows if row[key].lower() == wanted]


def _connectable(row: dict[str, Any]) -> bool:
    """True when the sandbox is running, ready and without a setup error."""
    return (
        row["state"] == "running"
        and row.get("ready_at") is not None
        and not row.get("error")
    )


def _repo_text(row: dict[str, Any]) -> str:
    """The sandbox's repository and branch, or `none`."""
    if not row.get("repo"):
        return "none"
    if not row.get("branch"):
        return _cell(row["repo"])
    return f"{_cell(row['repo'])}, branch {_cell(row['branch'])}"


def _size_text(row: dict[str, Any], *extra: str) -> str:
    """The size and its machine, with anything *extra* inside the brackets."""
    parts = [
        f"{row['vcpus']} vCPU",
        f"{row['memory_gib']} GB memory",
        f"{row['disk_gib']} GB disk",
        *extra,
    ]
    return f"{_cell(row['size'])} ({', '.join(parts)})"


def _price_now(row: dict[str, Any]) -> int | None:
    """The hourly price being charged: a stopped sandbox has its own, lower one."""
    stopped = row["state"] == "stopped"
    return row.get("attempt_hourly_price_micros" if stopped else "hourly_price_micros")


def _price_text(row: dict[str, Any]) -> str:
    """The hourly price as a person reads it, or `-` when none is charged."""
    micros = _price_now(row)
    return "-" if micros is None else f"${_format_price(micros)} per hour"


def _data_price(row: dict[str, Any]) -> list[tuple[str, str]]:
    """The line with the price of the data it sends, or none without a price."""
    micros = row.get("data_price_micros_per_gib")
    return (
        [] if micros is None else [("Data", f"${_format_price(micros)} per GiB sent")]
    )


def _cell(value: object) -> str:
    """Replace control chars so server strings cannot break tables or terminals."""
    return _CONTROL_CHARS.sub("?", str(value))


def _parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    return datetime.fromisoformat(value).astimezone(UTC)


def _format_timestamp(value: str | None) -> str:
    """Format an ISO-8601 timestamp in UTC, or `-` when absent."""
    if value is None:
        return "-"
    return f"{_parse_utc(value):%Y-%m-%d %H:%M} UTC"


def _format_price(price_micros: int | None) -> str:
    """Format micro-dollars with 2 to 4 decimal places, or `-`."""
    if price_micros is None:
        return "-"
    val = (Decimal(price_micros) / Decimal(1_000_000)).quantize(Decimal("0.0001"))
    whole, _, frac = f"{val:f}".partition(".")
    return f"{whole}.{frac.rstrip('0').ljust(2, '0')}"


def _format_remaining(
    expires_at: str, *, ended_at: str | None = None, now: datetime | None = None
) -> str:
    """Format time remaining until *expires_at*, or `ended`/`expired`."""
    if ended_at is not None:
        return "ended"
    remaining = _parse_utc(expires_at) - (now or datetime.now(UTC))
    seconds = int(remaining.total_seconds())
    if seconds <= 0:
        return "expired"
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _uuid_str(value: str) -> str | None:
    """Return *value* when it matches the canonical lowercase UUID shape."""
    try:
        parsed = str(UUID(value))
    except ValueError:
        return None
    return parsed if parsed == value else None


def _print_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    """Echo an aligned plain-text table."""
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    for line_cells in (headers, *rows):
        line = "  ".join(
            cell.ljust(widths[i]) for i, cell in enumerate(line_cells)
        ).rstrip()
        typer.echo(line)


@app.command("ls")
def list_sandboxes(
    ended: Annotated[
        bool, typer.Option("--ended", help="Include ended sandboxes.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of a table.")
    ] = False,
) -> None:
    """List your live sandboxes (also the ended ones with --ended)."""
    with _errors():
        login = _push.load_login()
        with _push.client() as http:
            kwargs: dict[str, Any] = {"params": {"ended": "true"}} if ended else {}
            rows = request("GET", "/sandboxes", login=login, client=http, **kwargs)
            if as_json:
                typer.echo(json.dumps(rows, indent=2))
                return
            if not rows:
                typer.echo("No sandboxes.")
                return
            me = (
                _push.whoami(login, http)
                if any(row.get("launched_by") == "user" for row in rows)
                else None
            )
    now = datetime.now(UTC)
    at_expiry = any(row.get("on_timeout") for row in rows)
    table: list[tuple[str, ...]] = []
    for row in rows:
        if row.get("launched_by") == "user":
            uid = row.get("user_id")
            sender = "you" if uid == me else _cell(uid or "-")
        else:
            sender = _cell(row.get("launched_by") or "-")
        # Review (no `expires_at` while stopping), invalid: the server's column is not
        # null and nothing clears it; a finished stop sets it to the day it is kept to.
        if row["state"] == "stopped":
            left = f"paused, kept until {_format_timestamp(row['expires_at'])}"
        else:
            ended_at = row.get("ended_at")
            left = _format_remaining(row["expires_at"], ended_at=ended_at, now=now)
        cells = (
            _cell(row["name"]),
            _cell(row["state"]),
            _cell(row["size"]),
            _format_price(_price_now(row)),
            left,
            *([_cell(row.get("on_timeout") or "-")] if at_expiry else []),
            sender,
        )
        table.append((_cell(row["sandbox_id"]), *cells) if ended else cells)
    headers: tuple[str, ...] = ("NAME", "STATE", "SIZE", "$/HOUR", "EXPIRES IN")
    headers += (*(["AT EXPIRY"] if at_expiry else []), "FROM")
    if ended:
        headers = ("ID", *headers)
    _print_table(headers, table)


@app.command()
def inspect(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Show one sandbox's details."""
    with _errors():
        login = _push.load_login()
        target = name.lower().removesuffix(".sandbox")
        with _push.client() as http:
            sandbox_id = _uuid_str(target)
            if sandbox_id is None:
                rows = request("GET", "/sandboxes", login=login, client=http)
                sandbox_id = str(find(name, rows=rows)["sandbox_id"])
            detail = request(
                "GET", f"/sandboxes/{sandbox_id}", login=login, client=http
            )
    if as_json:
        typer.echo(json.dumps(detail, indent=2))
        return
    fields = [
        ("ID", _cell(detail["sandbox_id"])),
        ("Name", _cell(detail["name"])),
        ("State", _cell(detail["state"])),
        ("Repo", _repo_text(detail)),
        ("Size", _size_text(detail)),
        ("Platform", "linux/amd64"),
        ("Privileged", "yes" if detail["privileged"] else "no"),
        ("Price", _price_text(detail)),
        *_data_price(detail),
    ]
    # A stopped sandbox's clock stands still, and `expires_at` is the day it is kept to.
    if detail["state"] == "stopped":
        kept = _format_timestamp(detail["expires_at"])
        fields += [("Clock", "paused"), ("Kept until", kept)]
    else:
        latest = _format_timestamp(detail.get("latest_expires_at"))
        expires = _format_timestamp(detail["expires_at"])
        fields += [("Expires", expires), ("Latest expiry", latest)]
    if detail.get("on_timeout"):
        fields.append(("At expiry", _cell(detail["on_timeout"])))
    if _connectable(detail):
        fields.append(("SSH", f"ssh {_cell(target)}.sandbox"))
    if detail.get("end_reason"):
        fields.append(("End reason", _cell(detail["end_reason"])))
    if detail.get("error"):
        fields.append(("Error", _cell(detail["error"])))
    width = max(len(label) for label, _ in fields)
    for label, value in fields:
        typer.echo(f"{label.ljust(width)}  {value}")


@app.command()
def ttl(
    first: Annotated[
        str,
        typer.Argument(
            help="Sandbox name or id, or +DURATION before it (for example +4h)."
        ),
    ],
    second: Annotated[
        str | None,
        typer.Argument(help="Sandbox name or id when +DURATION is given."),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Show a sandbox's expiry, or add time to it (`ttl +4h NAME`)."""
    with _errors():
        if second is None:
            if first.startswith("+"):
                raise _push.PushRefused("missing sandbox name after duration")
            target, add = first, None
        else:
            if not first.startswith("+"):
                raise _push.PushRefused(
                    "expected +DURATION before sandbox name "
                    f"(for example: `{COMMAND} sandbox ttl +4h NAME`)"
                )
            add = first[1:]
            try:
                duration(add)
            except SandboxInvalid as exc:
                raise _push.PushRefused(str(exc)) from exc
            target = second
        login = _push.load_login()
        with _push.client() as http:
            sandbox_id = str(find(target, login=login, client=http)["sandbox_id"])
            if add is None:
                row = request(
                    "GET", f"/sandboxes/{sandbox_id}", login=login, client=http
                )
            else:
                try:
                    row = request(
                        "POST",
                        f"/sandboxes/{sandbox_id}/ttl",
                        login=login,
                        client=http,
                        json={"add": add},
                    )
                except (httpx.TransportError, ServerError, InvalidResponse) as exc:
                    raise _push.PushRefused(
                        f"{exc}; the time may have been added — check with "
                        f"`{COMMAND} sandbox ttl {target}`"
                    ) from exc
    if as_json:
        typer.echo(json.dumps(row, indent=2))
        return
    state = row.get("state")
    if state in ("stopping", "stopped", "resuming"):
        typer.echo(f"State {state}")
    if state == "stopped":
        kept = _format_timestamp(row["expires_at"])
        typer.echo(f"Clock paused; kept until {kept}")
    else:
        left = _format_remaining(row["expires_at"], ended_at=row.get("ended_at"))
        typer.echo(f"Expires {_format_timestamp(row['expires_at'])} ({left})")
    if row.get("on_timeout"):
        typer.echo(f"At expiry {_cell(row['on_timeout'])}")


def _is_tty() -> bool:
    """True when standard input is an interactive terminal."""
    return sys.stdin.isatty()


def _prompt_value(name: str) -> str:
    """Ask for a secret on a terminal without showing what is typed."""
    return getpass.getpass(f"Value for {_cell(name)}: ")


def _confirm_delete(name: str, discard: bool = False) -> bool:
    """Prompt on stderr for deletion without touching stdout, defaulting to No."""
    # Without --discard this command sends no body, so the service saves files first.
    if discard:
        return _confirm(
            f"Delete {_cell(name)} without saving? Its files, its unpushed commits "
            "and its save paths are lost."
        )
    return _confirm(f"Delete {_cell(name)}? Its files are saved first.")


def _confirm(question: str) -> bool:
    """Ask a yes-or-no *question* on stderr; anything but yes is no."""
    typer.echo(f"{question} [y/N]: ", nl=False, err=True)
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


@app.command()
def rm(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Delete without asking. Its files are saved first unless --discard.",
        ),
    ] = False,
    discard: Annotated[
        bool,
        typer.Option(
            "--discard",
            help="Delete without saving the files. Asks first, unless --force.",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of text.")
    ] = False,
) -> None:
    """Delete a sandbox. Its files are saved first unless --discard."""
    with _errors():
        if not force and not _is_tty():
            how = "without saving" if discard else "(its files are saved first)"
            raise _push.PushRefused(
                f"cannot confirm without a terminal; pass --force to delete {how}"
            )
        login = _push.load_login()
        with _push.client() as http:
            row = find(name, login=login, client=http)
            if not force and not _confirm_delete(row["name"], discard=discard):
                raise typer.Exit(1)
            answered = request(
                "POST",
                f"/sandboxes/{row['sandbox_id']}/delete",
                login=login,
                client=http,
                json={"discard": True} if discard else None,
            )
    if as_json:
        typer.echo(json.dumps(answered, indent=2))
        return
    typer.echo(
        f"delete requested; {_cell(answered['name'])}: {_cell(answered['state'])}"
    )


def _settled(row: dict[str, Any]) -> bool:
    """True when the row has a setup result, so a shell needs no live stream."""
    return bool(row.get("ready_at") or row.get("error"))


def _why_not(row: dict[str, Any]) -> str:
    """Why *row* cannot be opened: it ended, or the state it is still in."""
    name = _cell(row["name"])
    if row["state"] in ("ended", "failed"):
        reason = _cell(row.get("error") or row.get("end_reason") or row["state"])
        return f"{name} has ended: {reason}"
    # Running with neither mark is still being set up.
    state = "starting" if row["state"] == "running" else row["state"]
    return f"{name} is {_cell(state)}"


def _open_existing(row: dict[str, Any], *, detach: bool, as_json: bool = False) -> int:
    """Start the sandbox *row* names, once, and open its shell unless *detach*."""
    login, sandbox_id = _push.load_login(), row["sandbox_id"]
    note = "Nothing was started."
    try:
        with _push.client() as http:
            user_id = _push.whoami(login, http)
            row = request("GET", f"/sandboxes/{sandbox_id}", login=login, client=http)
            mine = row["user_id"] == user_id
            if row["state"] == "stopping" and mine:
                _follow_start(row, user_id=user_id, login=login, client=http)
            to_start = row["state"] in _STARTABLE
            started = to_start and row["state"] == "stopped"
            if to_start:
                note = (
                    f"The start of {_cell(row['name'])} may have been sent; check "
                    f"`{COMMAND} sandbox ls`."
                )
                try:
                    row = _ask_move(row, "start", login=login, client=http)
                except (httpx.TransportError, ServerError, InvalidResponse) as exc:
                    raise _push.PushRefused(
                        f"{exc}; the start may have been sent, check "
                        f"`{COMMAND} sandbox ls`"
                    ) from exc
                stop_cmd = f"`{COMMAND} sandbox stop {_cell(sandbox_id)}`"
                note = (
                    f"{_cell(row['name'])} may be running and costs money; stop "
                    f"it with {stop_cmd}."
                )
            if mine and (
                row["state"] == "resuming"
                or (row["state"] in ("starting", "running") and not _settled(row))
            ):
                try:
                    _follow_start(row, user_id=user_id, login=login, client=http)
                except _push.PushRefused as exc:
                    if not started:
                        raise
                    if as_json:
                        _emit_row(row)
                    stop_cmd = f"`{COMMAND} sandbox stop {_cell(sandbox_id)}`"
                    raise _push.PushRefused(
                        f"{exc}; {_cell(row['name'])} may still be running, stop "
                        f"it with {stop_cmd}"
                    ) from exc
    except KeyboardInterrupt:
        typer.echo(note, err=True)
        if as_json and row:
            _emit_row(row)
        raise typer.Exit(130) from None
    if row["state"] == "running" and _settled(row):
        if detach:
            return _report_start(row, as_json=as_json, existing=True)
        if row.get("error"):
            _print_error(_cell(row["error"]))
        typer.echo(f"Opening {_cell(row['name'])}.", err=True)
        return _sandbox_ssh.run(sandbox_id, [])
    if detach and not mine and to_start and row["state"] in ("running", "resuming"):
        if as_json:
            _emit_row(row)
        else:
            typer.echo(f"{_cell(row['name'])} is starting.", err=True)
        return 0
    if (
        not detach
        and started
        and not mine
        and row["state"]
        in (
            "starting",
            "running",
            "resuming",
        )
    ):
        stop_cmd = f"`{COMMAND} sandbox stop {_cell(sandbox_id)}`"
        raise _push.PushRefused(
            f"The start of {_cell(row['name'])} was sent; {_why_not(row)}. Check "
            f"`{COMMAND} sandbox ls` or stop it with {stop_cmd}."
        )
    if detach and to_start and row["state"] in ("stopped", "failed", "ended", "saving"):
        return _report_start(row, as_json=as_json, existing=True)
    raise _push.PushRefused(_why_not(row))


def _ask_move(
    row: dict[str, Any], route: str, *, login: _push.Login, client: httpx.Client
) -> dict[str, Any]:
    """Send one sandbox's `stop` or `start` and return the row the server answers."""
    path = f"/sandboxes/{row['sandbox_id']}/{route}"
    try:
        return request("POST", path, login=login, client=client)
    except Refused as exc:
        # A server without the route says `Not Found`, unlike for a missing sandbox.
        unrouted = exc.status == 404 and str(exc) in ("Not Found", "HTTP 404")
        if unrouted or exc.status == 405:
            # Not a `PushRefused`: every name would get it, so it ends the command.
            raise ValueError("This server cannot stop or resume sandboxes.") from exc
        raise


def _move(
    names: list[str], command: str, *, route: str, done: str, as_json: bool
) -> None:
    """Stop or resume each named sandbox; one that fails does not skip the rest."""
    answered: list[dict[str, Any]] = []
    code = 0
    with _errors():
        login = _push.load_login()
        with _push.client() as http:
            rows = request("GET", "/sandboxes", login=login, client=http)
            # Review (a name given twice), invalid: the server's stop and start answer
            # a repeat with the state the sandbox is in, not with a refusal.
            for name in names:
                try:
                    row = find(name, rows=rows)
                    try:
                        answer = _ask_move(row, route, login=login, client=http)
                    except (httpx.TransportError, ServerError, InvalidResponse) as exc:
                        raise _push.PushRefused(
                            f"{exc}; it may have been {done}, check "
                            f"`{COMMAND} sandbox ls`"
                        ) from exc
                except _push.PushRefused as exc:
                    _print_error(f"{_cell(name)}: {exc}")
                    code = max(code, 3 if isinstance(exc, CreditRefused) else 2)
                    continue
                # Review (bare field reads), invalid: the route's one 2xx is the
                # server's row, whose `name` and `state` are required, as `rm` reads.
                answered.append(answer)
                if not as_json:
                    said = f"{_cell(answer['name'])}: {_cell(answer['state'])}"
                    typer.echo(f"{command} requested; {said}")
    if as_json:
        typer.echo(json.dumps(answered, indent=2))
    if code:
        raise typer.Exit(code)


_NamesArgument = Annotated[list[str], typer.Argument(help="Sandbox names or ids.")]
_EachJsonOption = Annotated[
    bool, typer.Option("--json", help="Emit a JSON list instead of text.")
]


@app.command(
    help="Stop sandboxes without removing them: memory and disk are kept.\n\n"
    "A stopped one still costs a little. Each name is asked on its own, so those that "
    "stopped stay stopped; exit 3 if any lacked credit, else 2 if any failed."
)
def stop(names: _NamesArgument, as_json: _EachJsonOption = False) -> None:
    """Stop each named sandbox."""
    _move(names, "stop", route="stop", done="stopped", as_json=as_json)


@app.command(
    help="Start stopped sandboxes again, with their memory and disk and a new time "
    "limit.\n\nEach name is asked on its own; exit 3 if any lacked credit, else 2 if "
    "any failed."
)
def resume(names: _NamesArgument, as_json: _EachJsonOption = False) -> None:
    """Start each named sandbox."""
    _move(names, "resume", route="start", done="resumed", as_json=as_json)


def _remote_side(side: str) -> str | None:
    """The sandbox name in `NAME:PATH`, or `None` when *side* is a local path.

    A side starting with `:` or with a `/` before the first colon is local, as
    `scp` reads it, so `./a:b` names a local file whose name has a colon.
    """
    name, sep, _path = side.partition(":")
    if not sep or not name or "/" in name:
        return None
    return name


def _local_word(path: str) -> str:
    """*path* as `scp` reads it: a leading `-` would be an option, so `./` first."""
    return f"./{path}" if path.startswith("-") else path


def _remote_word(sandbox_id: str, path: str, *, source: bool) -> str:
    """`<id>.sandbox:<path>`, with `\\*?[` escaped in a source so the name is itself.

    `scp` in SFTP mode expands `*?[` in a remote source, and reads a backslash
    before one as the character itself.
    """
    if source:
        path = re.sub(r"([\\*?[])", r"\\\1", path)
    return f"{sandbox_id}.sandbox:{path}"


@app.command("cp")
def cp(
    src: Annotated[str, typer.Argument(help="Source path, local or NAME:/path.")],
    dst: Annotated[str, typer.Argument(help="Destination path, local or NAME:/path.")],
) -> None:
    """Copy a file or folder between here and a sandbox.

    One side is NAME:/path; relative paths start in the sandbox work folder.
    Links are followed; a local colon name is ./a:b; OpenSSH 8.7+ is needed.
    """
    with _errors():
        ends = (_remote_side(src), _remote_side(dst))
        if ends == (None, None):
            raise _push.PushRefused("one side names a sandbox, as NAME:/path")
        if None not in ends:
            raise _push.PushRefused("copying between two sandboxes is not supported")
        if src == "-" or dst == "-":
            raise _push.PushRefused("copying from stdin or to stdout is not supported")
        remote = src if ends[0] is not None else dst
        row = find(_remote_side(remote) or "")
        config = str(_sandbox_ssh.write_config())
        words = [
            _remote_word(row["sandbox_id"], src.split(":", 1)[1], source=True)
            if ends[0] is not None
            else _local_word(src),
            _remote_word(row["sandbox_id"], dst.split(":", 1)[1], source=False)
            if ends[1] is not None
            else _local_word(dst),
        ]
        # Review (Codex security PR 4810, symlinks), invalid: links are followed on
        # purpose, as `scp -r` does and the help says. Refusing links breaks ordinary
        # folders (node_modules/.bin, venvs), and remote links arrive as files, so a
        # download writes only through a link already in the caller's destination.
        try:
            code = subprocess.run(["scp", "-s", "-r", "-F", config, *words]).returncode
        except FileNotFoundError:
            raise _push.PushRefused("scp was not found on PATH") from None
    raise typer.Exit(code)


@app.command("exec")
def exec_command(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    command: Annotated[
        list[str],
        typer.Argument(help="Command to run, after --."),
    ],
) -> None:
    """Run one command inside a sandbox, over SSH."""
    with _errors():
        code = _sandbox_ssh.run(find(name)["sandbox_id"], command, join=True, tty=False)
    raise typer.Exit(code)


@app.command()
def attach(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
) -> None:
    """Open a sandbox's shell, starting it first when it is stopped."""
    with _errors():
        code = _open_existing(_row_for_attach(name), detach=False)
    raise typer.Exit(code)


@app.command()
def ssh(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    command: Annotated[
        list[str] | None,
        typer.Argument(help="Command to run, after --. A shell without one."),
    ] = None,
) -> None:
    """Open a shell in a sandbox, or run one command in it."""
    with _errors():
        code = _sandbox_ssh.run(find(name)["sandbox_id"], command or [])
    raise typer.Exit(code)


@app.command("ssh-connect", hidden=True)
def ssh_connect(
    host: Annotated[str, typer.Argument(help="Target sandbox host (`%h`).")],
    ssh_dir: Annotated[Path | None, typer.Option("--dir")] = None,
    socket_dir: Annotated[Path | None, typer.Option("--socket-dir")] = None,
    config_home: Annotated[Path | None, typer.Option("--config-home")] = None,
    port: Annotated[int, typer.Option("--port")] = 22,
) -> None:
    """Open an SSH WebSocket relay for OpenSSH `ProxyCommand`."""
    with _errors():
        code = _sandbox_ssh.connect(
            host,
            ssh_dir=ssh_dir,
            socket_dir=socket_dir,
            config_home=config_home,
            port=port,
        )
    raise typer.Exit(code)


_LOST_ANSWER = "the save may have landed; run the same command again to be sure"


def _read_value(name: str) -> str:
    """The secret from a hidden prompt on a terminal, else all of standard input."""
    if _is_tty():
        value = _prompt_value(name)
    else:
        raw = sys.stdin.buffer.read()
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith(b"\n"):
            raw = raw[:-1]
        try:
            value = raw.decode()
        except UnicodeDecodeError:
            raise _push.PushRefused("the value is not text") from None
    return value


def _hosts(hosts: list[str]) -> set[str]:
    """Hosts as the server stores them: trimmed, lower case, trailing dot dropped."""
    return {host.strip().lower().rstrip(".") for host in hosts}


def _registry_host(host: str) -> str:
    """Match the server's Docker Hub registry host aliases."""
    host = host.strip().lower().rstrip(".")
    return "index.docker.io" if host in ("docker.io", "registry-1.docker.io") else host


def _organization(name: str | None) -> str | None:
    """The organization id, or `None` for the caller's own secrets."""
    if name is None:
        return None
    if _uuid_str(name) is None:
        raise _push.PushRefused("--org takes the organization's id")
    return name


def _preset_of(name: str, presets: dict[str, Any]) -> str | None:
    """The preset a name stands for: itself, or the one listing it as a variable."""
    if name in presets:
        return name
    for preset, body in presets.items():
        if name in body.get("variables", []):
            return str(preset)
    return None


def _secret_name(name: str, presets: dict[str, Any]) -> str:
    """The preset a name sets, or a refusal listing the names `set` knows."""
    if preset := _preset_of(name, presets):
        return preset
    known = " ".join(_cell(preset) for preset in sorted(presets))
    raise _push.PushRefused(
        f"{_cell(name)} is not a sandbox secret; use `{COMMAND} sandbox secret "
        f"set-custom`. Names set knows: {known}"
    )


def _own_entry(
    entries: list[dict[str, Any]], name: str, owner: str
) -> dict[str, Any] | None:
    """The sandbox secret of this owner and name, ignoring provider keys."""
    matches = [
        entry
        for entry in entries
        if entry["name"] == name
        and entry["owner_key"] == owner
        and entry["source"] == "sandbox"
        and entry.get("secret_id")
    ]
    return matches[0] if matches else None


def _differs(entry: dict[str, Any], *, hosts: set[str], header: str, fmt: str) -> str:
    """Which of kind, hosts, header or format keeps this secret from updating."""
    fields = []
    if entry["kind"] != "stand_in":
        fields.append("kind")
    if _hosts(entry["hosts"]) != hosts:
        fields.append("hosts")
    if (entry.get("header") or "").lower() != header.lower():
        fields.append("header")
    if entry.get("value_format") != fmt:
        fields.append("format")
    return " ".join(fields)


_FIELDS = (
    "name",
    "kind",
    "organization_id",
    "hosts",
    "header",
    "value_format",
    "value",
    "username",
    "secret_id",
    "body",
)


def _write_refusal(exc: Refused, method: str, name: str) -> str:
    """Our sentence for a write the server refused, never the server's words."""
    status = exc.status
    if status == 409 and method == "POST":
        return f"{_cell(name)} is already in use"
    if status == 404:
        if method == "PUT":
            return f"{_cell(name)} was removed; run the command again"
        return "No such organization"
    if status == 422 and type(exc) is Refused:
        text = str(exc)
        field = text.removeprefix("invalid ").removeprefix("missing ")
        if text.startswith(("invalid ", "missing ")) and field in _FIELDS:
            return text
        return "HTTP 422"
    if isinstance(exc, InvalidResponse):
        detail = "The server's answer could not be read"
    else:
        detail = f"HTTP {status}"
    if status >= 500 or isinstance(exc, InvalidResponse):
        detail = f"{detail}; {_LOST_ANSWER}"
    return detail


def _preview(
    org: str | None, *, login: _push.Login, client: httpx.Client
) -> dict[str, Any]:
    """The secrets this workspace could use, and the names `set` knows."""
    params = {"organization_id": org} if org else None
    try:
        # The route is served by the hosted service, like the other sandbox calls.
        return request(
            "GET", "/sandbox-secrets", login=login, client=client, params=params
        )
    except Refused as exc:
        if exc.status == 404 and org is None:
            raise Refused("This server does not run sandboxes.", 404) from None
        raise


def _secret_cells(entry: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """One `secret ls` row: name, owner, what the agent gets, hosts and a note."""
    notes = []
    if entry["source"] != "sandbox":
        label = f" ({entry['label']})" if entry["label"] else ""
        notes.append(f"from Settings > Credentials{label}")
    if not entry["available"]:
        notes.append("not available to a sandbox")
    return (
        _cell(entry["name"]),
        "you" if entry["owner_key"].startswith("user:") else "organization",
        {"stand_in": "a made-up value", "registry": "builder pulls only"}.get(
            entry["kind"], "the value itself"
        ),
        _cell(",".join(entry["hosts"]) or "-"),
        _cell("; ".join(notes)),
    )


def _entry_to_delete(
    preview: dict[str, Any], name: str, owner: str, org: str | None
) -> dict[str, Any]:
    """This owner's secret of *name*, else of the preset that lists that name."""
    entries = preview["entries"]
    # Review (`rm GH_TOKEN` deletes GITHUB), invalid: `set GH_TOKEN` saves that very
    # secret as GITHUB, and the question, the output and --json all name GITHUB.
    names = [name, _preset_of(name, preview["presets"])]
    for wanted in names:
        if wanted and (entry := _own_entry(entries, wanted, owner)):
            return entry
    # Provider and proxy entries are only ever your own.
    if org is None and any(
        e["name"] in names and e["source"] != "sandbox" for e in entries
    ):
        raise _push.PushRefused(
            f"{_cell(name)} is managed in Settings > Credentials; nothing was deleted"
        )
    holder = "the organization has" if org else "you have"
    raise _push.PushRefused(f"{holder} no sandbox secret named {_cell(name)}")


@contextmanager
def _unsure(advice: str) -> Iterator[None]:
    """Turn a lost, 5xx or unreadable answer into one sentence plus *advice*."""
    try:
        yield
    except httpx.TransportError:
        raise _push.PushRefused(f"The connection was lost; {advice}") from None
    except ServerError as exc:
        raise _push.PushRefused(f"HTTP {exc.status}; {advice}") from None
    except InvalidResponse:
        raise _push.PushRefused(
            f"The server's answer could not be read; {advice}"
        ) from None


def _delete(
    path: str,
    name: str,
    listing: str,
    *,
    login: _push.Login,
    client: httpx.Client,
) -> None:
    """DELETE *path*, never calling *name* deleted unless the server said so."""
    check = f"{name} may be deleted, check `{listing}`"
    try:
        with _unsure(check):
            request("DELETE", path, login=login, client=client)
    except Refused as exc:
        if exc.status == 404:
            raise _push.PushRefused(f"{name} was already gone") from None
        raise


def _delete_secret(
    entry: dict[str, Any],
    org: str | None,
    *,
    login: _push.Login,
    client: httpx.Client,
) -> None:
    """Delete *entry*, never calling it deleted unless the server said so."""
    name = _cell(entry["name"])
    listing = f"{COMMAND} sandbox secret ls" + (f" --org {org}" if org else "")
    path = f"/sandbox-secrets/{entry['secret_id']}"
    _delete(path, name, listing, login=login, client=client)


def _save_secret(
    name: str,
    *,
    org_name: str | None,
    hosts: list[str] | None,
    header: str | None,
    fmt: str | None,
    as_json: bool,
) -> None:
    """Create or replace one sandbox secret, printing the name and never the value."""
    login = _push.load_login()
    with _push.client() as http:
        org = _organization(org_name)
        preview = _preview(org, login=login, client=http)
        me = _push.whoami(login, http)
        owner = f"org_member:{org}" if org else f"user:{me}"
        if hosts is None:
            name = _secret_name(name, preview["presets"])
            preset = preview["presets"][name]
            wanted = (_hosts(preset["hosts"]), preset["header"], preset["value_format"])
            body: dict[str, Any] = {
                "name": name,
                "kind": "stand_in",
                "organization_id": org,
            }
        else:
            wanted = (_hosts(hosts), header, fmt)
            body = {
                "name": name,
                "kind": "stand_in",
                "organization_id": org,
                "hosts": hosts,
                "header": header,
                "value_format": fmt,
            }
        entry = _own_entry(preview["entries"], name, owner)
        if entry is None:
            method, path, action = "POST", "/sandbox-secrets", "saved"
        else:
            fields = _differs(entry, hosts=wanted[0], header=wanted[1], fmt=wanted[2])
            if fields:
                raise _push.PushRefused(f"{_cell(name)} differs: {fields}")
            method, path = "PUT", f"/sandbox-secrets/{entry['secret_id']}/value"
            action, body = "updated", {}
        # The name, the organization and the saved secret are settled first,
        # so a refusal never reads a value it does not send.
        value = _read_value(name)
        body["value"] = value
        try:
            request(method, path, login=login, client=http, json=body)
        except httpx.TransportError:
            raise _push.PushRefused(
                f"The connection was lost; {_LOST_ANSWER}"
            ) from None
        except CreditRefused:
            raise CreditRefused(
                "No prepaid credit left; add credit in Settings.", 402
            ) from None
        except Refused as exc:
            raise Refused(_write_refusal(exc, method, name), exc.status) from None
    if as_json:
        typer.echo(json.dumps({"name": name, "action": action, "organization_id": org}))
    else:
        typer.echo(f"{action} {_cell(name)}")


@secret_app.command("set")
def secret_set(
    name: Annotated[str, typer.Argument(help="A known secret name.")],
    org: Annotated[
        str | None,
        typer.Option("--org", help="Organization id; yours without it."),
    ] = None,
    password_stdin: Annotated[
        bool,
        typer.Option(
            "--password-stdin",
            help="Accepted for Docker scripts. A pipe is read with or without it.",
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Save a sandbox secret by a name the server already knows."""
    del password_stdin
    with _errors():
        _save_secret(
            name,
            org_name=org,
            hosts=None,
            header=None,
            fmt=None,
            as_json=as_json,
        )


@secret_app.command("set-custom")
def secret_set_custom(
    env: Annotated[str, typer.Option("--env", help="Name to save the value under.")],
    host: Annotated[
        list[str] | None,
        typer.Option("--host", help="Host the value is sent to. Repeat for more."),
    ] = None,
    header: Annotated[
        str, typer.Option("--header", help="Header that carries the value.")
    ] = "Authorization",
    fmt: Annotated[
        str, typer.Option("--format", help="How the value is written.")
    ] = "Bearer {value}",
    org: Annotated[
        str | None,
        typer.Option("--org", help="Organization id; yours without it."),
    ] = None,
    value_stdin: Annotated[
        bool,
        typer.Option(
            "--value-stdin",
            help="Accepted for Docker scripts. A pipe is read with or without it.",
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Save a sandbox secret under any name, with the hosts it goes to."""
    del value_stdin
    with _errors():
        if not host:
            raise _push.PushRefused("set-custom needs at least one --host")
        _save_secret(
            env,
            org_name=org,
            hosts=host,
            header=header,
            fmt=fmt,
            as_json=as_json,
        )


@secret_app.command("set-registry")
def secret_set_registry(
    name: Annotated[str, typer.Argument(help="Registry credential name.")],
    registry: Annotated[str, typer.Option("--registry", help="Registry host.")],
    username: Annotated[str, typer.Option("--username", help="Registry username.")],
    org: Annotated[str | None, typer.Option("--org", help="Organization id.")] = None,
    password_stdin: Annotated[bool, typer.Option("--password-stdin")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Save a build-only registry credential from stdin or a hidden prompt."""
    del password_stdin
    with _errors():
        organization = _organization(org)
        login = _push.load_login()
        with _push.client() as http:
            preview = _preview(organization, login=login, client=http)
            me = _push.whoami(login, http)
            owner = f"org_member:{organization}" if organization else f"user:{me}"
            entry = _own_entry(preview["entries"], name, owner)
            host = _registry_host(registry)
            if entry is not None:
                differences = []
                if entry["kind"] != "registry":
                    differences.append("kind")
                if {_registry_host(h) for h in entry["hosts"]} != {host}:
                    differences.append("hosts")
                if differences:
                    raise _push.PushRefused(
                        f"{_cell(name)} differs: {' '.join(differences)}"
                    )
                method, path, action = (
                    "PUT",
                    f"/sandbox-secrets/{entry['secret_id']}/value",
                    "updated",
                )
                body: dict[str, Any] = {}
            else:
                method, path, action = "POST", "/sandbox-secrets", "saved"
                # The server owns the host rule: it answers a port with 422 and
                # saves nothing, so this never prints `saved` for one.
                body = {
                    "name": name,
                    "kind": "registry",
                    "hosts": [registry],
                    "organization_id": organization,
                }
            body.update(username=username, value=_read_value(name))
            try:
                request(method, path, login=login, client=http, json=body)
            except httpx.TransportError:
                raise _push.PushRefused(
                    f"The connection was lost; {_LOST_ANSWER}"
                ) from None
            except CreditRefused:
                raise CreditRefused(
                    "No prepaid credit left; add credit in Settings.", 402
                ) from None
            except Refused as exc:
                raise Refused(_write_refusal(exc, method, name), exc.status) from None
        if as_json:
            typer.echo(
                json.dumps(
                    {"name": name, "action": action, "organization_id": organization}
                )
            )
        else:
            typer.echo(f"{action} {_cell(name)}")


@secret_app.command("ls")
def secret_ls(
    org: Annotated[
        str | None,
        typer.Option("--org", help="Organization id; lists its secrets with yours."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """List sandbox secrets by name; no value is ever shown."""
    with _errors():
        organization = _organization(org)
        login = _push.load_login()
        with _push.client() as http:
            entries = _preview(organization, login=login, client=http)["entries"]
    if as_json:
        typer.echo(json.dumps(entries, indent=2))
    elif not entries:
        typer.echo("No secrets.")
    else:
        _print_table(
            ("NAME", "OWNER", "AGENT GETS", "HOSTS", "NOTE"),
            sorted(_secret_cells(entry) for entry in entries),
        )


@secret_app.command("rm")
def secret_rm(
    name: Annotated[str, typer.Argument(help="Secret name, as `secret ls` shows.")],
    org: Annotated[
        str | None,
        typer.Option("--org", help="Organization id; yours without it."),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", "-f", help="Delete without asking.")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Delete a secret; sandboxes that use it, running ones too, lose it."""
    with _errors():
        if not force and not _is_tty():
            raise _push.PushRefused(
                "cannot confirm without a terminal; pass --force to delete "
                "(running sandboxes that use the secret lose it)"
            )
        organization = _organization(org)
        login = _push.load_login()
        with _push.client() as http:
            preview = _preview(organization, login=login, client=http)
            owner = (
                f"org_member:{organization}"
                if organization
                else f"user:{_push.whoami(login, http)}"
            )
            entry = _entry_to_delete(preview, name, owner, organization)
            whose = "the organization's" if organization else "your"
            question = (
                f"Delete {whose} secret {_cell(entry['name'])}? "
                "Sandboxes that use it, running ones too, lose it."
            )
            if not force and not _confirm(question):
                raise typer.Exit(1)
            _delete_secret(entry, organization, login=login, client=http)
    if as_json:
        done = {"name": entry["name"], "action": "deleted"}
        typer.echo(json.dumps({**done, "organization_id": organization}))
    else:
        typer.echo(f"deleted {_cell(entry['name'])}")


@setup_app.command("ssh")
def setup_ssh() -> None:
    """Make `ssh NAME.sandbox` work, by adding an Include to ~/.ssh/config."""
    # Review note: in-app docs and llms.txt entries for sandbox SSH ship in a
    # separate documentation change; this module only wires the CLI commands.
    with _errors():
        path, changed = _sandbox_ssh.include(_sandbox_ssh.write_config())
    typer.echo(f"{'Added an Include to' if changed else 'Already included in'} {path}")
    typer.echo("Connect with: ssh NAME.sandbox")
