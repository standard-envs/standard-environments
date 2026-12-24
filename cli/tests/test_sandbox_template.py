"""`se sandbox template ls`, `inspect` and `rm`."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from test_sandbox import _mock_http, sandbox_env  # noqa: F401
from typer.testing import CliRunner, Result

from ge_cli.main import app
from ge_cli_core.sandbox_manifest import SandboxSection

MINE = "11111111-1111-4111-8111-111111111111"
THEIRS = "22222222-2222-4222-8222-222222222222"
ORG = "99999999-9999-4999-8999-999999999999"
pytestmark = pytest.mark.usefixtures("sandbox_env")
QUESTION = (
    "Delete {whose} template build? It leaves the list and its name can be used "
    "again. Running sandboxes stay. Webhook triggers that use it stay too, and do "
    "not move to a new template of this name. [y/N]: "
)


def _row(
    setup_id: str = MINE,
    name: str = "build",
    org: str | None = None,
    *,
    number: int = 3,
    created: str = "2026-12-23T09:00:00Z",
    **manifest: Any,
) -> dict[str, Any]:
    """One `SetupRead` as the server sends it."""
    section = SandboxSection(name=name, size="large").model_dump()
    revision = {
        "setup_id": setup_id,
        "revision_id": "33333333-3333-4333-8333-333333333333",
        "number": number,
        "build_hash": "b" * 64,
        "source_digest": "d" * 64,
        "commit_sha": None,
        "manifest": {**section, **manifest},
        "created_by": "user-1",
        "created_at": "2026-12-24T11:00:00Z",
    }
    return {
        "setup_id": setup_id,
        "name": name,
        "user_id": "user-1",
        "organization_id": org,
        "manifest_path": "se.toml",
        "repo": None,
        "branch": None,
        "created_at": created,
        "revision": revision,
    }


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    *rows: dict[str, Any],
    image: dict[str, Any] | None = None,
    ready: bool = True,
    delete: tuple[int, bytes] | Exception = (204, b""),
) -> list[tuple[str, str, dict[str, str]]]:
    """Answer the setup routes with *rows*; return the calls made."""

    def handler(request: httpx.Request) -> httpx.Response:
        """The list, one setup's detail, or the delete as *delete* says."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandbox-setups":
            return httpx.Response(200, json=list(rows))
        if request.method == "DELETE":
            if isinstance(delete, Exception):
                raise delete
            return httpx.Response(delete[0], content=delete[1])
        found = [r for r in rows if path == f"/sandbox-setups/{r['setup_id']}"]
        if not found:
            return httpx.Response(404, json={"detail": "no such setup"})
        build = {"latest_image": image, "ready_for_current_revision": ready}
        return httpx.Response(200, json={**found[0], **build})

    return _mock_http(monkeypatch, handler)


def _template(*args: str, send: str | None = None) -> Result:
    """Run one `se sandbox template` command."""
    return CliRunner().invoke(app, ["sandbox", "template", *args], input=send)


def _cells(text: str) -> list[list[str]]:
    """Each printed line split at its column gaps."""
    return [re.split(r" {2,}", line) for line in text.splitlines()]


def test_ls_keeps_the_server_order_and_says_whose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One GET; owner, current revision, the setup's created time and its id."""
    newer = _row(THEIRS, "web", ORG, number=1, created="2026-12-24T08:00:00Z")
    seen = _serve(monkeypatch, newer, _row())
    res = _template("ls")
    assert res.exit_code == 0, res.output
    assert _cells(res.stdout) == [
        ["NAME", "OWNER", "REVISION", "CREATED", "ID"],
        ["web", "organization", "1", "2026-12-24 08:00 UTC", THEIRS],
        ["build", "you", "3", "2026-12-23 09:00 UTC", MINE],
    ]
    assert seen == [("GET", "/sandbox-setups", {})]


def test_ls_org_quiet_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--org` keeps that organization's rows; `--json` wins over `-q`."""
    theirs, mine = _row(THEIRS, "web", ORG), _row()
    _serve(monkeypatch, theirs, mine)
    assert _template("ls", "-q").stdout == "web\nbuild\n"
    assert _template("ls", "-q", "--org", ORG).stdout == "web\n"
    assert json.loads(_template("ls", "--org", ORG, "--json").stdout) == [theirs]
    assert json.loads(_template("ls", "-q", "--json").stdout) == [theirs, mine]


def test_ls_empty_says_how_to_save_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A person gets one line; `-q` and `--json` stay readable by a script."""
    _serve(monkeypatch)
    how = "Save one with `se sandbox build`.\n"
    assert _template("ls").stdout == f"No templates. {how}"
    assert _template("ls", "--org", ORG).stdout == (
        f"No templates for organization {ORG}. {how}"
    )
    assert _template("ls", "-q").stdout == ""
    assert json.loads(_template("ls", "--json").stdout) == []


def test_ls_org_takes_an_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name is refused before any call, not filtered to nothing."""
    seen = _serve(monkeypatch, _row())
    res = _template("ls", "--org", "acme")
    assert res.exit_code == 2
    assert "--org takes the organization's id" in res.stderr
    assert seen == []


def test_inspect_by_name_shows_why_the_build_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The name is found in the list, then the setup is read with its build."""
    image = {"id": THEIRS, "state": "failed", "error": "no space left", "lines": []}
    seen = _serve(monkeypatch, _row(), image=image, ready=False)
    res = _template("inspect", "Build")
    assert res.exit_code == 0, res.output
    assert dict(_cells(res.stdout)) == {
        "ID": MINE,
        "Name": "build",
        "Owner": "you",
        "Revision": "3, saved 2026-12-24 11:00 UTC",
        "Size": "large",
        "Disk": "100 GB",
        "Dockerfile": "Dockerfile",
        "Repo": "none",
        "Stops after": "1h",
        "Privileged": "yes",
        "Network": "open",
        "Secrets": "none",
        "MCP": "none",
        "Build": "failed",
        "Build error": "no space left",
        "Ready to launch": "no",
    }
    assert [call[1] for call in seen] == [
        "/sandbox-setups",
        f"/sandbox-setups/{MINE}",
    ]


def test_inspect_by_id_says_which_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id is found in the list too, and an organization's setup says which one."""
    access = {
        "secrets": ["GITHUB"],
        "mcp": ["linear"],
        "tailnet": None,
        "network": "list",
        "hosts": ["a.io", "b.io"],
    }
    row = _row(org=ORG, repo="o/r", branch="main", privileged=False, access=access)
    seen = _serve(monkeypatch, row, image=None, ready=False)
    res = _template("inspect", MINE)
    assert res.exit_code == 0, res.output
    shown = dict(_cells(res.stdout))
    assert shown["Owner"] == f"organization {ORG}"
    assert shown["Repo"] == "o/r, branch main"
    assert shown["Privileged"] == "no"
    assert shown["Network"] == "list (a.io, b.io)"
    assert (shown["Secrets"], shown["MCP"]) == ("GITHUB", "linear")
    assert shown["Build"] == "none" and "Build error" not in shown
    assert [call[1] for call in seen] == [
        "/sandbox-setups",
        f"/sandbox-setups/{MINE}",
    ]
    assert json.loads(_template("inspect", MINE, "--json").stdout) == {
        **row,
        "latest_image": None,
        "ready_for_current_revision": False,
    }


def test_inspect_names_the_build_field_a_server_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server from before setup builds answers the setup alone: no traceback."""

    def handler(request: httpx.Request) -> httpx.Response:
        """The list, then the setup with no build fields."""
        listed = request.url.path.endswith("/sandbox-setups")
        return httpx.Response(200, json=[_row()] if listed else _row())

    _mock_http(monkeypatch, handler)
    res = _template("inspect", MINE)
    assert res.exit_code == 2 and res.stdout == ""
    assert res.stderr == "error: server response missing 'ready_for_current_revision'\n"


def test_a_name_that_reads_as_an_id_is_found_and_an_id_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`inspect` and `rm` look for the id first, then for the name."""
    odd, its_id = "44444444-4444-4444-8444-444444444444", THEIRS
    shadow = "55555555-5555-4555-8555-555555555555"
    rows = [_row(shadow, MINE), _row(), _row(its_id, odd)]
    seen = _serve(monkeypatch, *rows)
    for target, found in ((odd, its_id), (MINE, MINE)):
        res = _template("inspect", target, "--json")
        assert res.exit_code == 0, res.output
        assert json.loads(res.stdout)["setup_id"] == found
        assert _template("rm", target, "-f").exit_code == 0
        assert seen[-1][:2] == ("DELETE", f"/sandbox-setups/{found}")


@pytest.mark.parametrize("command", ["inspect", "rm"])
def test_a_shared_name_asks_for_an_id(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Yours and the organization's: both ids are listed and nothing else is called."""
    seen = _serve(monkeypatch, _row(), _row(THEIRS, org=ORG))
    res = _template(command, "build", *(["-f"] if command == "rm" else []))
    assert res.exit_code == 2
    assert res.stderr == (
        "error: several templates are named build; use an id: "
        f"{MINE} (you) {THEIRS} (organization {ORG})\n"
    )
    assert [call[0] for call in seen] == ["GET"]


@pytest.mark.parametrize(
    ("target", "flags", "said"),
    [
        ("nope", [], "no template named nope"),
        (THEIRS, [], f"no template named {THEIRS}"),
        ("build", ["--org", ORG], "the organization has no template named build"),
    ],
)
def test_rm_deletes_nothing_it_cannot_find(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    flags: list[str],
    said: str,
) -> None:
    """A miss, and `--org` leaving yours out, send no DELETE."""
    seen = _serve(monkeypatch, _row())
    res = _template("rm", target, "-f", *flags)
    assert res.exit_code == 2
    assert res.stderr == f"error: {said}\n"
    assert [call[0] for call in seen] == ["GET"]


@pytest.mark.parametrize(
    ("org", "whose"), [(None, "your"), (ORG, "the organization's")]
)
def test_rm_asks_first_and_says_whose_it_deleted(
    monkeypatch: pytest.MonkeyPatch,
    org: str | None,
    whose: str,
) -> None:
    """Anything but yes keeps it; yes deletes it and names the owner again."""
    seen = _serve(monkeypatch, _row(org=org))
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    kept = _template("rm", "build", send="\n")
    assert kept.exit_code == 1 and kept.stdout == ""
    assert kept.stderr == QUESTION.format(whose=whose)
    assert [call[0] for call in seen] == ["GET"]
    res = _template("rm", "build", send="y\n")
    assert res.exit_code == 0, res.output
    assert res.stdout == f"deleted {whose} template build\n"
    assert seen[-1][:2] == ("DELETE", f"/sandbox-setups/{MINE}")


def test_rm_org_picks_the_organizations(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--org` leaves yours, and `--json` says which went."""
    seen = _serve(monkeypatch, _row(), _row(THEIRS, org=ORG))
    res = _template("rm", "build", "--org", ORG, "-f", "--json")
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == {
        "setup_id": THEIRS,
        "name": "build",
        "organization_id": ORG,
        "action": "deleted",
    }
    assert seen[-1][:2] == ("DELETE", f"/sandbox-setups/{THEIRS}")


def test_rm_without_a_terminal_needs_force(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nobody to ask it stops before any call."""
    seen = _serve(monkeypatch, _row())
    res = _template("rm", "build")
    assert res.exit_code == 2
    assert "pass --force to delete (running sandboxes stay)" in res.stderr
    assert seen == []


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        ((404, b'{"detail": "no such setup"}'), "build was already gone"),
        ((503, b""), "HTTP 503; build may be deleted"),
        (httpx.ReadError("dropped"), "The connection was lost; build may be deleted"),
    ],
)
def test_rm_never_says_deleted_without_a_204(
    monkeypatch: pytest.MonkeyPatch,
    answer: tuple[int, bytes] | Exception,
    said: str,
) -> None:
    """A lost or refused delete names the list to check."""
    _serve(monkeypatch, _row(), delete=answer)
    res = _template("rm", "build", "-f")
    assert res.exit_code == 2
    assert said in res.stderr and res.stdout == ""
    if "may be" in said:
        assert "check `se sandbox template ls`" in res.stderr
