"""`se sandbox template`: list, show and delete saved sandbox setups."""

from __future__ import annotations

import json
from typing import Annotated, Any

import typer

from ge_cli import COMMAND, _push, _sandbox

app = typer.Typer(help="Manage sandbox templates (saved setups).", no_args_is_help=True)
_TargetArgument = Annotated[
    str, typer.Argument(metavar="NAME|ID", help="Template name or id.")
]
_OrgOption = Annotated[
    str | None, typer.Option("--org", help="Organization id; only its templates.")
]
_JsonOption = Annotated[bool, typer.Option("--json", help="Emit JSON.")]


def _owner(row: dict[str, Any]) -> str:
    """Whose template it is: `you`, or the organization with its id."""
    organization = row["organization_id"]
    return "you" if organization is None else f"organization {organization}"


def _pick(
    target: str, rows: list[dict[str, Any]], missing: str = "no template"
) -> dict[str, Any]:
    """The one row with this id, else this name, ignoring case."""
    # Review (stored name compared as sent), invalid: the server saves only names
    # that pass `SandboxSection.name`, which allows no capital letter.
    wanted = target.lower()
    # Review (a name shaped like an id is out of reach), invalid: such a word is only
    # an id, so `rm -f` of a template already gone deletes no other one carrying it as
    # its name. That other one is reached by its own id, which `template ls` prints.
    by_id = _sandbox._uuid_str(wanted) is not None
    matches = [row for row in rows if row["setup_id" if by_id else "name"] == wanted]
    if not matches:
        how = "with id" if by_id else "named"
        raise _push.PushRefused(f"{missing} {how} {_sandbox._cell(wanted)}")
    if len(matches) > 1:
        ids = " ".join(f"{row['setup_id']} ({_owner(row)})" for row in matches)
        raise _push.PushRefused(
            f"several templates are named {_sandbox._cell(wanted)}; use an id: "
            f"{_sandbox._cell(ids)}"
        )
    return matches[0]


@app.command("ls")
def template_ls(
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Print names only.")
    ] = False,
    org: _OrgOption = None,
    as_json: _JsonOption = False,
) -> None:
    """List the templates you can use, newest first."""
    with _sandbox._errors():
        organization = _sandbox._organization(org)
        rows = _sandbox.request("GET", "/sandbox-setups")
    if organization:
        rows = [row for row in rows if row["organization_id"] == organization]
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
    elif quiet:
        for row in rows:
            typer.echo(_sandbox._cell(row["name"]))
    elif not rows:
        where = f" for organization {organization}" if organization else ""
        typer.echo(f"No templates{where}. Save one with `{COMMAND} sandbox build`.")
    else:
        # Review (bare row reads), invalid: the list route has sent every field read
        # here since it was added. OWNER names no id, as STA-1190-6 asks;
        # `--json` carries `organization_id`.
        cells: list[tuple[str, ...]] = [
            (
                _sandbox._cell(row["name"]),
                "you" if row["organization_id"] is None else "organization",
                _sandbox._cell(row["revision"]["number"]),
                _sandbox._format_timestamp(row["created_at"]),
                _sandbox._cell(row["setup_id"]),
            )
            for row in rows
        ]
        _sandbox._print_table(("NAME", "OWNER", "REVISION", "CREATED", "ID"), cells)


@app.command("inspect")
def template_inspect(target: _TargetArgument, as_json: _JsonOption = False) -> None:
    """Show one template, its latest build and whether it is ready to launch."""
    with _sandbox._errors():
        login = _push.load_login()
        with _push.client() as http:
            setup_id = _sandbox._uuid_str(target.lower())
            if setup_id is None:
                rows = _sandbox.request(
                    "GET", "/sandbox-setups", login=login, client=http
                )
                setup_id = _pick(target, rows)["setup_id"]
            setup = _sandbox.request(
                "GET", f"/sandbox-setups/{setup_id}", login=login, client=http
            )
    if as_json:
        typer.echo(json.dumps(setup, indent=2))
        return
    # Review (bare field reads), invalid: a stored manifest is a dumped
    # `SandboxSection` (no `on_timeout` if unset), and a build always sends `error`.
    revision = setup["revision"]
    manifest = revision["manifest"]
    access = manifest["access"]
    # A server from before setup builds sends neither build field: say so.
    with _sandbox._errors():
        ready = _sandbox._field(setup, "ready_for_current_revision")
    image = setup["latest_image"]
    network = access["network"]
    if network == "list":
        network = f"list ({', '.join(access['hosts']) or 'none'})"
    saved = _sandbox._format_timestamp(revision["created_at"])
    fields = [
        ("ID", setup["setup_id"]),
        ("Name", setup["name"]),
        ("Owner", _owner(setup)),
        ("Revision", f"{revision['number']}, saved {saved}"),
        ("Size", manifest["size"]),
        ("Disk", f"{manifest['disk_gb']} GB"),
        ("Dockerfile", manifest["dockerfile"]),
        ("Repo", _sandbox._repo_text(manifest)),
        ("Stops after", manifest["stop_after"]),
        *([("At expiry", manifest["on_timeout"])] if "on_timeout" in manifest else []),
        ("Privileged", "yes" if manifest["privileged"] else "no"),
        ("Network", network),
        ("Secrets", ", ".join(access["secrets"]) or "none"),
        ("MCP", ", ".join(access["mcp"]) or "none"),
        ("Build", image["state"] if image else "none"),
    ]
    if image and image["state"] == "failed" and image["error"]:
        fields.append(("Build error", image["error"]))
    fields.append(("Ready to launch", "yes" if ready else "no"))
    width = max(len(label) for label, _ in fields)
    for label, value in fields:
        typer.echo(f"{label.ljust(width)}  {_sandbox._cell(value)}")


@app.command("rm")
def template_rm(
    target: _TargetArgument,
    force: Annotated[
        bool, typer.Option("--force", "-f", help="Delete without asking.")
    ] = False,
    org: _OrgOption = None,
    as_json: _JsonOption = False,
) -> None:
    """Delete a template; running sandboxes stay."""
    with _sandbox._errors():
        if not force and not _sandbox._is_tty():
            raise _push.PushRefused(
                "cannot confirm without a terminal; pass --force to delete "
                "(running sandboxes stay)"
            )
        organization = _sandbox._organization(org)
        login = _push.load_login()
        with _push.client() as http:
            rows = _sandbox.request("GET", "/sandbox-setups", login=login, client=http)
            missing = "no template"
            if organization:
                rows = [r for r in rows if r["organization_id"] == organization]
                missing = "the organization has no template"
            row = _pick(target, rows, missing)
            whose = "your" if row["organization_id"] is None else "the organization's"
            name = _sandbox._cell(row["name"])
            question = (
                f"Delete {whose} template {name}? It leaves the list and its name can "
                "be used again. Running sandboxes stay. Webhook triggers that use it "
                "stay too, and do not move to a new template of this name."
            )
            if not force and not _sandbox._confirm(question):
                raise typer.Exit(1)
            listing = f"{COMMAND} sandbox template ls"
            if organization:
                listing += f" --org {organization}"
            path = f"/sandbox-setups/{row['setup_id']}"
            _sandbox._delete(path, name, listing, login=login, client=http)
    if as_json:
        done = {key: row[key] for key in ("setup_id", "name", "organization_id")}
        typer.echo(json.dumps({**done, "action": "deleted"}))
    else:
        typer.echo(f"deleted {whose} template {name}")
