"""`se sandbox files`: list and download what a sandbox saved."""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any
from uuid import uuid4

import httpx
import typer

from ge_cli import COMMAND, _push, _sandbox

#: Storage's answers to a link it no longer takes; the list is then asked for again.
_REFUSED_LINK = (400, 403)


class _NotWritten(Exception):
    """Why one file was not written, in words that never hold its address."""


class _DownloadRefused(_sandbox.Refused):
    """A 403 from the download itself, which stops the command."""


class _DownloadCredit(_sandbox.CreditRefused):
    """A 402 from the download itself, which stops the command."""


def _row(name: str, *, login: _push.Login, client: httpx.Client) -> dict[str, Any]:
    """The live sandbox with this id or name, else the ended one."""
    rows = _sandbox.request("GET", "/sandboxes", login=login, client=client)
    if not _sandbox._matches(name, rows):
        rows = _sandbox.request(
            "GET", "/sandboxes", login=login, client=client, params={"ended": "true"}
        )
    return _sandbox.find(name, rows=rows)


def _saved(
    row: dict[str, Any], name: str, *, login: _push.Login, client: httpx.Client
) -> dict[str, Any]:
    """The saved files, each with a fresh signed address, and the missing paths."""
    path = f"/sandboxes/{row['sandbox_id']}/files"
    try:
        return _sandbox.request("GET", path, login=login, client=client)
    except _sandbox.Refused as exc:
        if exc.status == 404 and str(exc) in ("Not Found", "HTTP 404"):
            raise _push.PushRefused(
                "This server is too old for this command."
            ) from None
        by_name = _sandbox._uuid_str(name.lower().removesuffix(".sandbox")) is None
        if exc.status == 409 and by_name:
            raise _push.PushRefused(
                f"{exc} For an ended sandbox of this name, use its id from "
                f"`{COMMAND} sandbox ls --ended`."
            ) from None
        raise


def _check_name(name: str) -> None:
    """Refuse a name that would leave DIR. Not the task archive's rule: that one
    also refuses `.git`, so one saved file inside it would block the download."""
    # Review (a NUL byte or lone surrogate in a name), invalid: the server refuses
    # both when it stores a saved name, so it never lists one.
    if (
        PurePosixPath(name).is_absolute()
        or ".." in name.split("/")
        or "\\" in name
        or PureWindowsPath(name).drive
    ):
        raise _push.PushRefused(
            f"the server listed an unsafe file name '{_sandbox._cell(name)}'; "
            "nothing was downloaded"
        )


def _api_url(login: _push.Login, url: str) -> str | None:
    """*url* joined to the API base when it stays on that origin, else None."""
    if not url.startswith("/") or url.startswith("//") or url.startswith("/\\"):
        return None
    # `URL.join` replaces a base path that has no trailing slash, which drops the
    # `/api/ge` bridge every other call keeps by concatenating.
    base = httpx.URL(login.url if login.url.endswith("/") else login.url + "/")
    joined = base.join(url.lstrip("/"))
    same = (joined.scheme, joined.host, joined.port) == (
        base.scheme,
        base.host,
        base.port,
    ) and joined.path.startswith(base.path)
    return str(joined) if same else None


def _fetch(
    client: httpx.Client, url: str, target: Path, size: int, *, login: _push.Login
) -> int:
    """Put the file at *url* in *target* when it answers 200; return its status.
    An API-relative address carries the login; its 402 and 403 raise instead."""
    resolved = _api_url(login, url)
    headers = {"Accept-Encoding": "identity"}
    if resolved is not None:
        headers.update(login.headers)
        url = resolved
    with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
        if resolved is not None and response.status_code in (402, 403):
            response.read()
            detail = _push._detail(response)
            if response.status_code == 402:
                raise _DownloadCredit(detail, 402)
            raise _DownloadRefused(detail, 403)
        if response.status_code == 200:
            part = target.with_name(f".se-download-{uuid4().hex}")
            try:
                with part.open("xb") as out:
                    written = sum(out.write(chunk) for chunk in response.iter_raw())
                if written != size:
                    raise _NotWritten(f"got {written} of {size} bytes")
                part.replace(target)
            finally:
                part.unlink(missing_ok=True)
        return response.status_code


def _download(
    folder: Path,
    row: dict[str, Any],
    name: str,
    files: list[dict[str, Any]],
    *,
    login: _push.Login,
    client: httpx.Client,
) -> tuple[list[str], list[dict[str, str]]]:
    """Fetch every listed file into *folder*; return those written and those not."""
    links = {item["name"]: item["url"] for item in files}
    root = os.path.realpath(folder)
    written: dict[tuple[int, int], str] = {}
    failed: list[dict[str, str]] = []
    for item in files:
        saved = item["name"]
        target = folder / saved
        try:
            # A folder already in DIR may be a link, and `mkdir` would follow one out.
            for part in reversed(Path(saved).parents):
                if not Path(os.path.realpath(folder / part)).is_relative_to(root):
                    raise _NotWritten(
                        f"{folder / part} is a link that leads out of {folder}; "
                        "not written"
                    )
            target.parent.mkdir(parents=True, exist_ok=True)
            with suppress(FileNotFoundError):
                found = target.lstat()
                # A disk that ignores case holds `A` and `a` as one file.
                if first := written.get((found.st_dev, found.st_ino)):
                    raise _NotWritten(
                        f"this disk holds it and {first} as one file; not written"
                    )
            for again in (True, False):
                if saved not in links:
                    raise _NotWritten("it is no longer saved")
                status = _fetch(client, links[saved], target, item["size"], login=login)
                if (
                    status not in _REFUSED_LINK
                    or not again
                    or _api_url(login, links[saved]) is not None
                ):
                    break
                # A link lasts 15 minutes, so a long download outlives the first ones.
                # Review (sizes from the new list), invalid: only a verified save is
                # listed, and it is not written again, so a listed file keeps its size.
                fresh = _saved(row, name, login=login, client=client)["files"]
                links = {other["name"]: other["url"] for other in fresh}
            if status != 200:
                raise _NotWritten(f"storage answered HTTP {status}")
            found = target.lstat()
        except (_DownloadCredit, _DownloadRefused):
            # A refusal from the link refresh is a PushRefused and stays below,
            # so it fails that one file and the download continues.
            raise
        except (_NotWritten, _push.PushRefused) as exc:
            why = str(exc)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # The exception's own text can hold the signed address.
            why = f"the connection failed ({type(exc).__name__})"
        except OSError as exc:
            why = f"cannot write {target}: {exc.strerror}"
        else:
            written[(found.st_dev, found.st_ino)] = saved
            typer.echo(f"downloaded {_sandbox._cell(saved)}", err=True)
            continue
        failed.append({"name": saved, "error": why})
        _sandbox._print_error(_sandbox._cell(f"{saved}: {why}"))
    return list(written.values()), failed


def _size(count: int) -> str:
    """Bytes as the sandbox page shows them."""
    # Review (`1024 KB` at the edge of MB), invalid: the web page's `formatBytes`
    # answers the same, and the CLI shows the size that page shows.
    if count < 1024:
        return f"{count} B"
    value, units = count / 1024, ["KB", "MB", "GB", "TB"]
    while value >= 1024 and len(units) > 1:
        value /= 1024
        units.pop(0)
    return f"{value:.{1 if value < 10 else 0}f} {units[0]}"


def _nothing(row: dict[str, Any]) -> str:
    """Why the list is empty, as far as the sandbox's row says."""
    if row.get("error"):
        return _sandbox._cell(row["error"])
    if row["state"] == "saving":
        return f"No saved files yet: {_sandbox._cell(row['name'])} is still saving."
    return "No saved files."


def _print_missing(missing: list[str]) -> None:
    """The save paths that were not there to save, when there are any."""
    if missing:
        typer.echo("Not found when saving:")
        for path in missing:
            typer.echo(f"  {_sandbox._cell(path)}")


def files(
    name: Annotated[str, typer.Argument(help="Sandbox name or id.")],
    download: Annotated[
        Path | None,
        typer.Option(
            "--download",
            metavar="DIR",
            help="Download every file into DIR, replacing what is there.",
        ),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit JSON; a listing's holds each file's short-lived download link.",
        ),
    ] = False,
) -> None:
    """List what a sandbox saved, or download it with --download."""
    with _sandbox._errors():
        login = _push.load_login()
        with _push.client() as client:
            row = _row(name, login=login, client=client)
            answer = _saved(row, name, login=login, client=client)
            listed, missing = answer["files"], answer["missing"]
            unfetched = not listed and (
                bool(row.get("error")) or row["state"] == "saving"
            )
            if download is not None:
                for item in listed:
                    _check_name(item["name"])
                download.mkdir(parents=True, exist_ok=True)
                done, failed = _download(
                    download, row, name, listed, login=login, client=client
                )
    if download is None:
        if as_json:
            # Review (signed links in `--json`), invalid: a script has no other way to
            # fetch one file; each link expires, opens one file, and `--help` says so.
            typer.echo(json.dumps(answer, indent=2))
            return
        if listed:
            cells: list[tuple[str, ...]] = [
                (_sandbox._cell(item["name"]), _size(item["size"])) for item in listed
            ]
            _sandbox._print_table(("NAME", "SIZE"), cells)
        else:
            typer.echo(_nothing(row))
        _print_missing(missing)
        return
    if as_json:
        report = {"dir": str(download), "downloaded": done, "failed": failed}
        typer.echo(json.dumps({**report, "missing": missing}, indent=2))
        if unfetched:
            typer.echo(_nothing(row), err=True)
    else:
        if listed:
            count = f"{len(done)} of {len(listed)}" if failed else str(len(listed))
            noun = "file" if len(listed) == 1 else "files"
            typer.echo(f"Downloaded {count} {noun} to {download}.")
        else:
            typer.echo(_nothing(row))
        _print_missing(missing)
    if failed or unfetched:
        raise typer.Exit(1)
